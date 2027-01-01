//! Local readers share workspace slots. Mutations and opaque MCP jobs take
//! all four. Native tools get the same exclusion as local handlers.
use super::{Backend, RegisteredTool, Risk};
use std::sync::Arc;
use tokio::sync::{OwnedSemaphorePermit, Semaphore};

const READERS: u32 = 4;

// Blocking I/O can finish after cancellation. Each worker keeps a reference
// to this permit until its last access to the workspace.
pub(super) type ResourceGuard = Option<Arc<OwnedSemaphorePermit>>;

pub(super) struct Resources(Arc<Semaphore>);

impl Default for Resources {
    fn default() -> Self {
        Self(Arc::new(Semaphore::new(READERS as usize)))
    }
}

impl Resources {
    pub(super) async fn acquire(&self, tool: &RegisteredTool) -> ResourceGuard {
        if matches!(tool.backend, Backend::Memory | Backend::Web) {
            return None;
        }
        let count = if tool.spec.risk == Risk::Read {
            1
        } else {
            READERS
        };
        Some(Arc::new(
            self.0
                .clone()
                .acquire_many_owned(count)
                .await
                .expect("private semaphore"),
        ))
    }
}
