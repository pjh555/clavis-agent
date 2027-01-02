//! Events cross the execution boundary as Rust types. Only transports choose
//! wire names. Tool payloads deliberately stay out of progress notifications.
use crate::domain::Action;
use anyhow::Result;
use serde::Serialize;
use serde_json::{Value, json};
use tokio::sync::mpsc;

pub type Feed = Option<mpsc::Sender<Progress>>;

#[derive(Clone, Serialize, Debug)]
pub struct ToolItem {
    pub task_id: String,
    pub item_id: String,
    pub name: String,
    pub call_id: String,
}
impl ToolItem {
    pub fn new(task: &str, op: &str, a: &Action) -> Self {
        Self {
            task_id: task.to_owned(),
            item_id: op.to_owned(),
            name: a.name.clone(),
            call_id: a.call_id.clone(),
        }
    }
}
#[derive(Debug)]
pub enum Progress {
    Started(String),
    Delta(String),
    Superseded,
    Plan(Value),
    ToolStarted(ToolItem),
    ToolFinished(ToolItem, &'static str),
}
impl Progress {
    pub fn legacy(&self) -> Value {
        match self {
            Self::Started(task_id) => json!({"type":"turn.started","task_id":task_id}),
            Self::Delta(s) => json!({"type":"response.delta","delta":s,"text":s}),
            Self::Plan(plan) => json!({"type":"plan.updated","plan":plan}),
            Self::Superseded => json!({"type":"response.interrupted"}),
            Self::ToolStarted(item) => {
                let mut v = json!(item);
                v["type"] = json!("tool.start");
                v
            }
            Self::ToolFinished(item, status) => {
                let mut v = json!(item);
                v["type"] = json!("tool.result");
                v["status"] = json!(status);
                v["ok"] = json!(*status == "succeeded");
                v
            }
        }
    }
}
pub async fn emit(feed: &Feed, v: Progress) -> Result<()> {
    if let Some(tx) = feed {
        tx.send(v)
            .await
            .map_err(|_| anyhow::anyhow!("client disconnected"))?;
    }
    Ok(())
}
