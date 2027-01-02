//! One CLI process owns one output stream. The journal directory lock spans
//! the recording, including cleanup and the final result. Replay is read-only.
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use std::{
    fs::{File, OpenOptions},
    io::{BufRead, BufReader, Read, Write},
    os::unix::fs::{MetadataExt, OpenOptionsExt},
    path::Path,
    sync::Mutex,
};

// A patch is at most 4 MiB before JSON escaping.
const LINE_LIMIT: u64 = 32 * 1024 * 1024;

#[derive(Default)]
struct Cursor {
    seq: u64,
    attempt: u64,
    active: bool,
}
impl Cursor {
    fn advance(&mut self, event: &Value) -> Result<()> {
        let kind = event["type"].as_str().context("missing event type")?;
        ensure!(
            (kind == "session") != self.active,
            "invalid session boundary"
        );
        self.seq += 1;
        self.attempt += u64::from(kind == "session");
        self.active = !matches!(
            kind,
            "rolled_back" | "result" | "session.error" | "session.interrupted"
        );
        Ok(())
    }

    fn row(&mut self, event: &Value) -> Result<Value> {
        self.advance(event)?;
        Ok(json!({"seq":self.seq,"attempt":self.attempt,"event":event}))
    }
}

fn open(dir: &Path, write: bool) -> Result<File> {
    let file = OpenOptions::new()
        .read(true)
        .append(write)
        .create(write)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(dir.join("events.jsonl"))?;
    let meta = file.metadata()?;
    ensure!(
        meta.is_file() && meta.nlink() == 1 && meta.mode() & 0o077 == 0,
        "expected private regular event log"
    );
    Ok(file)
}

// Only an unterminated tail may be discarded. A malformed committed row or
// sequence gap must never be hidden by starting a new attempt.
fn scan(file: &File, mut visit: impl FnMut(Value) -> Result<()>) -> Result<(Cursor, u64)> {
    let mut reader = BufReader::new(file);
    let mut cursor = Cursor::default();
    let mut line = Vec::new();
    let mut end = 0;
    loop {
        line.clear();
        let n = reader
            .by_ref()
            .take(LINE_LIMIT + 1)
            .read_until(b'\n', &mut line)? as u64;
        ensure!(n <= LINE_LIMIT, "oversized event");
        if line.last() != Some(&b'\n') {
            break;
        }
        let row: Value = serde_json::from_slice(&line)?;
        cursor.advance(&row["event"])?;
        ensure!(
            row["seq"] == cursor.seq && row["attempt"] == cursor.attempt,
            "invalid event sequence at {}",
            cursor.seq
        );
        visit(row)?;
        end += n;
    }
    Ok((cursor, end))
}

struct Log {
    file: File,
    cursor: Cursor,
    failed: bool,
}
impl Log {
    fn append(&mut self, event: &Value) -> Result<()> {
        ensure!(!self.failed, "previous event write failed");
        self.failed = true;
        let mut data = serde_json::to_vec(&self.cursor.row(event)?)?;
        data.push(b'\n');
        ensure!(data.len() as u64 <= LINE_LIMIT, "oversized event");
        self.file.write_all(&data)?;
        self.file.sync_data()?;
        self.failed = false;
        Ok(())
    }
}

static LOG: Mutex<Option<Log>> = Mutex::new(None);
pub(crate) struct Recording(());
pub(crate) fn start(dir: &Path, lock: &File) -> Result<Recording> {
    let mut slot = LOG.lock().unwrap();
    ensure!(slot.is_none(), "already recording a session");
    let file = open(dir, true)?;
    lock.sync_all()?;
    let (cursor, end) = scan(&file, |_| Ok(()))?;
    if file.metadata()?.len() != end {
        file.set_len(end)?;
    }
    let mut log = Log {
        file,
        cursor,
        failed: false,
    };
    if log.cursor.active {
        log.append(&json!({"type":"session.interrupted"}))?;
    }
    *slot = Some(log);
    Ok(Recording(()))
}
pub(super) fn record(event: &Value) -> Result<()> {
    if let Some(log) = LOG.lock().unwrap().as_mut() {
        log.append(event)?;
    }
    Ok(())
}

impl Drop for Recording {
    fn drop(&mut self) {
        if let Some(mut log) = LOG.lock().unwrap().take()
            && log.cursor.active
        {
            // Early return before a rollback or result. Never log stderr or provider settings.
            let _ = log.append(&json!({"type":"session.error"}));
        }
    }
}

pub fn replay(args: &[String]) -> Result<()> {
    ensure!(
        (1..=2).contains(&args.len()),
        "usage: clavis-repo --replay DIR [AFTER_SEQ]"
    );
    let after = args
        .get(1)
        .map(|s| s.parse::<u64>())
        .transpose()?
        .unwrap_or(0);
    let dir = Path::new(&args[0]);
    let meta = dir.symlink_metadata()?;
    ensure!(
        meta.is_dir() && meta.mode() & 0o077 == 0,
        "expected private session directory"
    );
    let lock = File::open(dir)?;
    lock.try_lock_shared().context("session in use")?;
    let publish = |row: Value| {
        if row["seq"].as_u64().unwrap() > after {
            super::emit(row)?;
        }
        Ok(())
    };
    let (mut cursor, _) = scan(&open(dir, false)?, publish)?;
    if cursor.active {
        // Under the read lock no writer is alive. Project the exact boundary
        // the next writer will persist, so a client can safely retain its ID.
        publish(cursor.row(&json!({"type":"session.interrupted"}))?)?;
    }
    Ok(())
}
