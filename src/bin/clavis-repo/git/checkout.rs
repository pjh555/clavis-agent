//! A kernel lock, not a PID, defines ownership. The watchdog and the next
//! process use the same reclamation path. Never prune the user's repository.
use super::{Job, Repo, git, revision};
use anyhow::{Context, Result, ensure};
use std::{
    fs::{self, File},
    os::unix::{fs::MetadataExt, process::CommandExt},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
};

const MARKER: &str = ".clavis-checkout-v1";

fn temporary(root: &Path) -> Option<&Path> {
    let dir = root.ancestors().nth(2)?;
    let suffix = dir.file_name()?.to_str()?.strip_prefix("clavis-repo-")?;
    (dir.parent()? == Path::new("/tmp")
        && suffix.len() == 6
        && suffix.bytes().all(|b| b.is_ascii_alphanumeric())
        && root.as_os_str() == dir.join("agent/files").as_os_str())
    .then_some(dir)
}

fn private(path: &Path) -> Result<(u64, u64)> {
    let m = path.symlink_metadata()?;
    ensure!(
        m.is_dir() && m.uid() == rustix::process::geteuid().as_raw() && m.mode() & 0o077 == 0,
        "expected private checkout directory"
    );
    Ok((m.dev(), m.ino()))
}

#[derive(serde::Serialize, serde::Deserialize, PartialEq)]
struct Receipt {
    head: String,
    source: PathBuf,
    root: PathBuf,
    source_id: (u64, u64),
    scratch: (u64, u64),
    agent: (u64, u64),
    tree: (u64, u64),
}

fn receipt(source: &Path, root: &Path, dir: &Path, head: &str) -> Result<Receipt> {
    let m = source.metadata()?;
    Ok(Receipt {
        head: head.into(),
        source: source.into(),
        root: root.into(),
        source_id: (m.dev(), m.ino()),
        scratch: private(dir)?,
        agent: private(&dir.join("agent"))?,
        tree: private(root)?,
    })
}

fn reclaim(source: &Path, root: &Path, wait: bool) -> Result<()> {
    let Some(dir) = temporary(root) else {
        return Ok(());
    };
    private(dir)?;
    let lock = File::open(dir)?;
    if wait {
        lock.lock()?;
    } else if lock.try_lock().is_err() {
        return Ok(());
    }
    let marker = dir.join(MARKER);
    if !marker.try_exists()? {
        return Ok(());
    }
    let meta = marker.symlink_metadata()?;
    ensure!(
        meta.is_file() && meta.nlink() == 1 && meta.len() < 32768,
        "invalid checkout marker"
    );
    let saved: Receipt = serde_json::from_slice(&fs::read(marker)?)?;
    // Check the path and owner before running any command in this checkout.
    ensure!(
        receipt(source, root, dir, &saved.head)? == saved,
        "checkout identity changed"
    );
    let common = ["rev-parse", "--path-format=absolute", "--git-common-dir"];
    ensure!(
        git(source, &common)? == git(root, &common)?
            && git(root, &["rev-parse", "--abbrev-ref", "HEAD"])? == b"HEAD\n"
            && revision(root)? == saved.head,
        "checkout no longer matches its lease"
    );
    git(
        source,
        &[
            "worktree",
            "remove",
            "--force",
            root.to_str().context("bad path")?,
        ],
    )?;
    fs::remove_dir_all(dir)?;
    Ok(())
}

pub fn watch(source: &Path, root: &Path) -> Result<()> {
    reclaim(source, root, true)
}

pub struct Checkout<'a> {
    source: &'a Path,
    path: &'a str,
    lock: File,
    marker: PathBuf,
    watcher: Option<Child>,
    attached: bool,
}

impl<'a> Checkout<'a> {
    pub fn create(job: &'a Job, repo: &Repo, root: &'a Path) -> Result<Self> {
        let path = root.to_str().context("non UTF-8 checkout")?;
        ensure!(
            job.cargo() && !root.starts_with(&job.root) && root.read_dir()?.next().is_none(),
            "expected empty private Cargo checkout"
        );
        let listed = git(&job.root, &["worktree", "list", "--porcelain", "-z"])?;
        for line in listed.split(|b| *b == 0) {
            if let Some(p) = line
                .strip_prefix(b"worktree ")
                .and_then(|b| std::str::from_utf8(b).ok())
            {
                // Leave unverifiable, locked and unrelated entries untouched.
                let _ = reclaim(&job.root, Path::new(p), false);
            }
        }
        let dir = temporary(root).context("expected Clavis scratch directory")?;
        let lock = File::open(dir)?;
        lock.try_lock()?;
        let marker = dir.join(MARKER);
        let f = File::create_new(&marker)?;
        serde_json::to_writer(&f, &receipt(&job.root, root, dir, &repo.head)?)?;
        f.sync_all()?;
        git(
            &job.root,
            &[
                "worktree",
                "add",
                "--no-checkout",
                "--detach",
                path,
                &repo.head,
            ],
        )?;
        let mut checkout = Self {
            source: &job.root,
            path,
            lock,
            marker,
            watcher: None,
            attached: true,
        };
        checkout.watcher = Some(
            Command::new(std::env::current_exe()?)
                .arg("--watch-checkout")
                .arg(&job.root)
                .arg(root)
                .process_group(0)
                .env_clear()
                .env("TOKIO_WORKER_THREADS", "1")
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .spawn()?,
        );
        git(root, &["read-tree", &repo.head])?;
        ensure!(revision(root)? == repo.head, "unexpected checkout revision");
        Ok(checkout)
    }
    pub fn remove(&mut self) -> Result<()> {
        if self.attached {
            git(self.source, &["worktree", "remove", "--force", self.path])?;
            self.attached = false;
            fs::remove_file(&self.marker)?;
            self.lock.unlock()?;
            if let Some(mut watcher) = self.watcher.take() {
                watcher.wait()?;
            }
        }
        Ok(())
    }
}
impl Drop for Checkout<'_> {
    fn drop(&mut self) {
        if self.remove().is_err() {
            eprintln!("failed to unregister private checkout {}", self.path);
        }
    }
}
