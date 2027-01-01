//! Shared child lifetime, output cap, and stdio conventions for local helpers.
use anyhow::{Context, Result, ensure};
use rustix::process::{Pid, Signal, kill_process_group};
use std::{process::Stdio, time::Duration};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    process::{Child, Command},
    time::timeout,
};

pub(crate) const DEADLINE: Duration = Duration::from_secs(15);

pub(crate) fn command(path: &str) -> Command {
    let mut command = Command::new(path);
    command
        .env_clear()
        .env("PATH", "/usr/bin:/bin")
        .env("LANG", "C.UTF-8")
        .current_dir("/")
        .process_group(0)
        .kill_on_drop(true)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    command
}

/// Drop also cancels grandchildren in the same job, e.g. a document renderer.
pub(crate) struct Job(pub(crate) Child);
impl Drop for Job {
    fn drop(&mut self) {
        if let Some(pid) = self.0.id().and_then(|id| Pid::from_raw(id as i32)) {
            let _ = kill_process_group(pid, Signal::KILL);
        }
    }
}

pub(crate) async fn convert(exe: &str, args: &[&str], input: &[u8], cap: usize) -> Result<Vec<u8>> {
    let home = tempfile::tempdir()?;
    let mut job = Job(command(exe)
        .args(args)
        .env("HOME", home.path())
        .current_dir(home.path())
        .spawn()
        .with_context(|| format!("{exe} unavailable"))?);
    let mut sink = job.0.stdin.take().context("missing helper stdin")?;
    let mut source = job
        .0
        .stdout
        .take()
        .context("missing helper stdout")?
        .take(cap as u64 + 1);
    let run = async {
        let mut bytes = Vec::new();
        let feed = async move {
            sink.write_all(input).await?;
            sink.shutdown().await
        };
        tokio::try_join!(feed, source.read_to_end(&mut bytes))?;
        ensure!(bytes.len() <= cap, "converter output exceeds limit");
        ensure!(
            job.0.wait().await?.success() && !bytes.is_empty(),
            "{exe} conversion failed"
        );
        Ok(bytes)
    };
    timeout(DEADLINE, run)
        .await
        .context("document conversion timed out")?
}
