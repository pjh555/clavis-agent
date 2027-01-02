//! One authenticated socket owns one entry in the existing scheduler.
//! Only control messages cross it, never paths, commands or model settings.
use crate::{domain::id, runtime::App, store::schedule};
use anyhow::Result;
use axum::{
    extract::{
        State,
        ws::{Message, WebSocket, WebSocketUpgrade},
    },
    response::Response,
};
use serde_json::json;

pub(super) async fn upgrade(State(app): State<App>, ws: WebSocketUpgrade) -> Response {
    if schedule::capacity(&app.config).unwrap_or(0) == 0 {
        return super::fail(403, "scheduler disabled");
    }
    ws.max_frame_size(256)
        .max_message_size(256)
        .on_upgrade(move |socket| async move {
            let _ = serve(app, socket).await;
        })
}

struct Lease(App, String);
impl Drop for Lease {
    fn drop(&mut self) {
        let _ = self.0.db.disconnect_repo(&self.1);
    }
}

async fn serve(app: App, mut socket: WebSocket) -> Result<()> {
    let task = id();
    let sid = id();
    let mut changes = app.db.changes.subscribe();
    app.db.queue_repo(&task, &sid)?;
    let _lease = Lease(app.clone(), task.clone());
    let mut last = String::new();
    loop {
        let state = app.db.repo_status(&task)?;
        if last != state {
            let status = if state == "paused" { "queued" } else { &state };
            socket
                .send(Message::Text(
                    json!({"task_id":task,"session_id":sid,"status":status})
                        .to_string()
                        .into(),
                ))
                .await?;
            if state == "cancelling" {
                // The cleanup acknowledgement is optional on disconnect. A
                // wedged client cannot permanently block the rest of the queue.
                if let Ok(Some(Ok(Message::Text(reply)))) =
                    tokio::time::timeout(std::time::Duration::from_secs(15), socket.recv()).await
                    && reply == "cancelled"
                {
                    app.db.finish_repo(&task, "cancelled")?;
                    continue;
                }
                return Ok(());
            }
            if !matches!(state.as_str(), "running" | "paused") {
                return Ok(());
            }
            last = state;
        }
        tokio::select! {
            _=app.shutdown.cancelled()=>return Ok(()),
            changed=changes.changed()=>changed?,
            frame=socket.recv()=>match frame {
                Some(Ok(Message::Text(status))) if last=="running" => {
                    app.db.finish_repo(&task, status.as_str())?;
                }
                Some(Ok(Message::Ping(_) | Message::Pong(_)))=>continue,
                _=>return Ok(())
            }
        }
    }
}
