//! One private recognizer per daemon. Only this task owns the pipes. A caller
//! dropping a request can never leave a partial frame for the next caller.
use super::asr_wire::{MAX_TEXT, READY};
use anyhow::{Context, Result, ensure};
use std::{path::PathBuf, process::Stdio, sync::OnceLock, time::Duration};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    process::{Child, ChildStdin, ChildStdout, Command},
    sync::{mpsc, oneshot},
    task::JoinHandle,
    time::timeout,
};
use tokio_util::sync::CancellationToken;

const DEADLINE: Duration = Duration::from_secs(45);

pub(super) struct Config {
    pub program: PathBuf,
    pub dir: PathBuf,
    pub library: PathBuf,
    pub idle: Duration,
}

// The daemon's configuration is immutable for the lifetime of this pool.
#[derive(Default)]
pub(crate) struct ResidentPool(OnceLock<Owner>);
struct Owner {
    tx: mpsc::Sender<Request>,
    task: JoinHandle<()>,
}
impl Drop for Owner {
    fn drop(&mut self) {
        self.task.abort();
    }
}
#[derive(Clone)]
pub(super) struct Client(mpsc::Sender<Request>);
enum Request {
    Warm,
    Decode(Vec<u8>, oneshot::Sender<Result<String>>),
}

impl ResidentPool {
    pub(super) fn connect(&self, config: Config, shutdown: &CancellationToken) -> Client {
        let owner = self.0.get_or_init(|| {
            let (tx, rx) = mpsc::channel(2);
            let shutdown = shutdown.clone();
            let task = tokio::spawn(async move {
                tokio::select! {
                    biased;
                    _ = shutdown.cancelled() => (),
                    _ = serve(config, rx) => (),
                }
            });
            Owner { tx, task }
        });
        // Do not stall the WebSocket writer on model loading.
        let _ = owner.tx.try_send(Request::Warm);
        Client(owner.tx.clone())
    }
}
impl Client {
    pub(super) async fn recognize(&self, pcm: &[u8]) -> Result<String> {
        timeout(DEADLINE, async {
            let permit = self.0.reserve().await.context("ASR worker stopped")?;
            let (tx, rx) = oneshot::channel();
            permit.send(Request::Decode(pcm.to_owned(), tx));
            rx.await.context("ASR worker stopped")?
        })
        .await
        .context("resident recognition timeout")?
    }
}

async fn bounded<T>(request: impl Future<Output = Result<T>>) -> Result<T> {
    timeout(DEADLINE, request)
        .await
        .context("resident ASR timeout")?
}

async fn serve(cfg: Config, mut rx: mpsc::Receiver<Request>) {
    let mut worker: Option<Worker> = None;
    let mut sequence = 0u32;
    loop {
        let msg = if worker.is_some() {
            match timeout(cfg.idle, rx.recv()).await {
                Ok(msg) => msg,
                Err(_) => {
                    worker = None;
                    continue;
                }
            }
        } else {
            rx.recv().await
        };
        let Some(msg) = msg else { return };
        if matches!(&msg, Request::Decode(_, tx) if tx.is_closed()) {
            continue;
        }
        if worker
            .as_mut()
            .is_some_and(|w| !matches!(w.child.try_wait(), Ok(None)))
        {
            worker = None;
        }
        if worker.is_none() {
            match bounded(Worker::start(&cfg)).await {
                Ok(w) => worker = Some(w),
                Err(e) => {
                    if let Request::Decode(_, tx) = msg {
                        let _ = tx.send(Err(e));
                    }
                    continue;
                }
            }
        }
        let Request::Decode(pcm, mut tx) = msg else {
            continue;
        };
        if tx.is_closed() {
            continue;
        }
        sequence = sequence.wrapping_add(1).max(1);
        let w = worker.as_mut().expect("worker started");
        let result = {
            let decode = bounded(w.decode(sequence, &pcm));
            tokio::pin!(decode);
            tokio::select! {
                reply = &mut decode => reply,
                // Usually a progressive snapshot superseded by final audio.
                // Drain its tagged response briefly to preserve a warm model.
                // A stuck child must not block the next utterance.
                _ = tx.closed() => timeout(Duration::from_millis(500), &mut decode).await
                    .unwrap_or_else(|_|Err(anyhow::anyhow!("ASR cancelled"))),
            }
        };
        if result.is_err() {
            worker = None;
        }
        let _ = tx.send(result);
    }
}

struct Worker {
    child: Child,
    stdin: ChildStdin,
    stdout: ChildStdout,
}
impl Worker {
    async fn start(cfg: &Config) -> Result<Self> {
        let mut child = Command::new(&cfg.program)
            .arg(&cfg.library)
            .env_clear()
            .current_dir(&cfg.dir)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .kill_on_drop(true)
            .spawn()
            .context("cannot launch clavis-asr")?;
        let stdin = child.stdin.take().context("missing ASR input")?;
        let mut stdout = child.stdout.take().context("missing ASR output")?;
        let mut banner = [0; 8];
        stdout
            .read_exact(&mut banner)
            .await
            .context("clavis-asr startup failed, check library ABI and model")?;
        ensure!(&banner == READY, "incompatible ASR protocol");
        Ok(Self {
            child,
            stdin,
            stdout,
        })
    }
    async fn decode(&mut self, id: u32, pcm: &[u8]) -> Result<String> {
        self.stdin.write_u32_le(id).await?;
        self.stdin.write_u32_le(pcm.len().try_into()?).await?;
        self.stdin.write_all(pcm).await?;
        self.stdin.flush().await?;
        ensure!(
            self.stdout.read_u32_le().await? == id,
            "mismatched ASR sequence"
        );
        let len = self.stdout.read_u32_le().await? as usize;
        ensure!(len <= MAX_TEXT, "oversized ASR transcript");
        let mut bytes = vec![0; len];
        self.stdout.read_exact(&mut bytes).await?;
        ensure!(!bytes.contains(&0), "invalid ASR text");
        Ok(String::from_utf8(bytes)?.trim().to_owned())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{fs, os::unix::fs::PermissionsExt};
    use tokio::time::sleep;

    // This deterministic pipe peer only accepts two-byte test payloads.
    // It deliberately fails in ways a native library or child process can.
    fn peer(dir: &std::path::Path) -> Config {
        let program = dir.join("clavis-asr");
        fs::write(
            &program,
            r#"#!/bin/sh
echo $$ >> pids
printf 'CLV-ASR1'
while true; do
    /usr/bin/dd bs=1 count=4 of=id status=none
    /usr/bin/dd bs=1 count=4 of=/dev/null status=none
    code=$(/usr/bin/dd bs=1 count=2 status=none)
    case "$code" in
        '') exit 0 ;;
        XX) exit 3 ;;
        ID) printf '\377\377\377\377'; exit 1 ;;
        LL) /usr/bin/cat id; printf '\377\377\377\377'; exit 1 ;;
        ZZ) echo waiting > busy; exec /bin/sleep 30 ;;
        AA) echo waiting > busy; /bin/sleep 0.1 ;;
    esac
    /usr/bin/cat id
    printf '\002\000\000\000%s' "$code"
done
"#,
        )
        .unwrap();
        fs::set_permissions(&program, fs::Permissions::from_mode(0o700)).unwrap();
        Config {
            program,
            library: dir.join("libsherpa-onnx-c-api.so"),
            dir: dir.to_owned(),
            idle: Duration::from_secs(300),
        }
    }

    #[tokio::test]
    async fn cancelled_reply_is_drained_or_child_is_discarded() {
        for code in [b"AA", b"ZZ"] {
            let dir = tempfile::tempdir().unwrap();
            let pool = ResidentPool::default();
            let shutdown = CancellationToken::new();
            let client = pool.connect(peer(dir.path()), &shutdown);
            let pending = client.clone();
            let task = tokio::spawn(async move { pending.recognize(code).await });
            timeout(Duration::from_secs(4), async {
                while !dir.path().join("busy").exists() {
                    sleep(Duration::from_millis(5)).await;
                }
            })
            .await
            .unwrap();
            task.abort();
            let _ = task.await;
            let words = timeout(Duration::from_secs(4), client.recognize(b"BB"))
                .await
                .unwrap()
                .unwrap();
            assert_eq!(words, "BB");
            let pids = fs::read_to_string(dir.path().join("pids")).unwrap();
            assert_eq!(pids.lines().count(), if code == b"AA" { 1 } else { 2 });
            shutdown.cancel();
            timeout(Duration::from_secs(2), client.0.closed())
                .await
                .unwrap();
            assert!(client.recognize(b"CC").await.is_err());
        }
    }

    #[tokio::test]
    async fn child_crash_wrong_sequence_and_oversized_reply_are_isolated() {
        let dir = tempfile::tempdir().unwrap();
        let pool = ResidentPool::default();
        let client = pool.connect(peer(dir.path()), &CancellationToken::new());
        for code in [b"XX", b"ID", b"LL"] {
            assert!(client.recognize(code).await.is_err());
            assert_eq!(client.recognize(b"OK").await.unwrap(), "OK");
        }
        assert_eq!(
            fs::read_to_string(dir.path().join("pids"))
                .unwrap()
                .lines()
                .count(),
            4
        );
    }

    #[tokio::test]
    async fn idle_timeout_releases_model_and_reopens_on_demand() {
        let dir = tempfile::tempdir().unwrap();
        let pool = ResidentPool::default();
        let mut config = peer(dir.path());
        config.idle = Duration::from_millis(100);
        let client = pool.connect(config, &CancellationToken::new());
        assert_eq!(client.recognize(b"OK").await.unwrap(), "OK");
        sleep(Duration::from_millis(250)).await;
        assert_eq!(client.recognize(b"HI").await.unwrap(), "HI");
        assert_eq!(
            fs::read_to_string(dir.path().join("pids"))
                .unwrap()
                .lines()
                .count(),
            2
        );
    }
}
