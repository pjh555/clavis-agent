//! Embedded extensions are supplied by the Rust host, never by the model.
use super::{Risk, ToolSpec, schema, valid_name};
use anyhow::{Result, ensure};
use futures_util::{FutureExt, future::BoxFuture};
use serde_json::Value;
use std::panic::AssertUnwindSafe;

/// Minimal input for a single dispatch. The operation ID identifies the
/// actual journal entry. The model's call ID can be empty for a direct call.
pub struct Invocation {
    pub session_id: String,
    pub task_id: String,
    pub operation_id: String,
    pub call_id: String,
    pub arguments: Value,
}

type Callback = dyn Fn(Invocation) -> BoxFuture<'static, Result<Value>> + Send + Sync;

/// A host-owned, in-process tool. The host must accurately declare read vs
/// write risk and avoid detached side effects. The future is dropped on stop.
pub struct NativeTool {
    pub(super) spec: ToolSpec,
    pub(super) handler: Handler,
}

pub(super) struct Handler(Box<Callback>);

impl NativeTool {
    /// Supply an object schema and an asynchronous Rust callback. The
    /// registry also checks for collisions with built-in tools at startup.
    pub fn new<F, Fut>(
        name: impl Into<String>,
        description: impl Into<String>,
        risk: Risk,
        mut schema: Value,
        callback: F,
    ) -> Result<Self>
    where
        F: Fn(Invocation) -> Fut + Send + Sync + 'static,
        Fut: Future<Output = Result<Value>> + Send + 'static,
    {
        let name = name.into();
        let description = description.into();
        ensure!(
            valid_name(&name)
                && !name.starts_with("mcp_")
                && !matches!(
                    name.as_str(),
                    "run_command"
                        | "apply_patch"
                        | "apply_patch_set"
                        | "web_search"
                        | "read_url"
                        | "ocr_image"
                )
                && !description.trim().is_empty()
                && description.len() <= 4096,
            "invalid native tool name or description"
        );
        schema::check(&mut schema, false)?;
        let spec = ToolSpec {
            name,
            description,
            risk,
            parameters: schema,
            permission: "native".into(),
            permissions: vec![],
        };
        let handler = Handler(Box::new(move |input| Box::pin(callback(input))));
        Ok(Self { spec, handler })
    }
}

impl Handler {
    pub(super) async fn call(&self, input: Invocation) -> Result<Value> {
        // Keep extension panics and rich error messages out of untrusted
        // clients. No task is spawned, so cancellation drops this future.
        let result = AssertUnwindSafe(async { (self.0)(input).await })
            .catch_unwind()
            .await
            .map_err(|_| anyhow::anyhow!("native tool panicked"))?
            .map_err(|_| anyhow::anyhow!("native tool failed"))?;
        ensure!(
            serde_json::to_vec(&result)?.len() <= 512 * 1024,
            "native tool response too large"
        );
        Ok(result)
    }
}
