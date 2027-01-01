//! Cancellation boundary for blocking workspace operations.
use anyhow::{Context, Result};
use std::sync::Arc;
use tokio::task::spawn_blocking;

// Only this invocation owns a strong reference while work is queued. The
// caller may independently retain another copy of the host's resource guard.
pub(crate) struct CallLease(Arc<dyn Send + Sync>);

impl CallLease {
    pub(crate) fn new(guard: impl Send + Sync + 'static) -> Self {
        Self(Arc::new(guard))
    }

    pub(crate) async fn run<T: Send + 'static>(
        &self,
        work: impl FnOnce() -> Result<T> + Send + 'static,
    ) -> Result<T> {
        let queued = Arc::downgrade(&self.0);
        spawn_blocking(move || {
            // Cancelling an await does not stop spawn_blocking. Acquire the
            // guard here, so queued work either observes cancellation or
            // keeps its permits until its last filesystem access.
            let _running = queued.upgrade().context("local operation cancelled")?;
            work()
        })
        .await?
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::Local;
    use serde_json::json;
    use std::{fs, path::Path, sync::mpsc, time::Duration};
    use tokio::sync::{Semaphore, oneshot};

    #[tokio::test]
    async fn running_write_keeps_workspace_until_io_finishes() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let local = Local::new(dir.path().to_owned(), &json!({}))?;
        let gate = Arc::new(Semaphore::new(1));
        let permit = gate.clone().acquire_owned().await?;
        let (entered, running) = oneshot::channel();
        let (resume, paused) = mpsc::channel();
        let scope = local.scope.clone();
        let write = async move {
            let lease = CallLease::new(permit);
            lease
                .run(move || {
                    entered.send(()).unwrap();
                    paused.recv()?;
                    scope.write(Path::new("result"), b"first", true)
                })
                .await
        };
        tokio::select! {
            _ = running => (),
            result = write => panic!("expected a blocked worker, got {result:?}"),
        }
        // The caller is gone. The worker still owns the entire lease.
        assert!(gate.try_acquire().is_err());
        resume.send(())?;
        let next = tokio::time::timeout(Duration::from_secs(5), gate.acquire_owned()).await??;
        assert_eq!(fs::read(dir.path().join("result"))?, b"first");
        local
            .call_with_guard(
                "s",
                "write_file",
                json!({"path":"result","content":"second","overwrite":true}),
                next,
            )
            .await?;
        assert_eq!(fs::read(dir.path().join("result"))?, b"second");
        Ok(())
    }

    #[test]
    fn queued_writes_do_not_start_after_cancellation() -> Result<()> {
        let rt = tokio::runtime::Builder::new_current_thread()
            .max_blocking_threads(1)
            .enable_all()
            .build()?;
        rt.block_on(async {
            let dir = tempfile::tempdir()?;
            let local = Local::new(dir.path().to_owned(), &json!({}))?;
            let gate = Arc::new(Semaphore::new(1));
            // Occupy the only worker and drive each call until it queues.
            let (resume, paused) = mpsc::channel();
            let worker = spawn_blocking(move || paused.recv());
            for (name, args) in [
                ("write_file", json!({"path":"file","content":"first"})),
                (
                    "create_document",
                    json!({"format":"html","filename":"doc","content":"first"}),
                ),
            ] {
                let permit = gate.clone().try_acquire_owned()?;
                tokio::select! {
                    biased;
                    result = local.call_with_guard("s",name,args,permit) =>
                        panic!("expected queued work, got {result:?}"),
                    _ = std::future::ready(()) => (),
                }
                assert_eq!(gate.available_permits(), 1);
                assert_eq!(local.slots.available_permits(), 4);
            }
            resume.send(())?;
            worker.await??;
            spawn_blocking(|| ()).await?;
            assert_eq!(fs::read_dir(dir.path())?.count(), 0);
            Ok(())
        })
    }
}
