//! Authenticated, local subset of the thread/turn/item protocol. A connection
//! owns its running futures. Dropping it cancels execution, while checkpoints
//! already committed for approval can be reattached with thread/resume.
mod projection;
use crate::{
    domain::*,
    runtime::{App, Runtime},
    threads::Submission,
};
use anyhow::{Context, Result, bail, ensure};
use axum::{
    extract::{
        State,
        ws::{Message, WebSocket, WebSocketUpgrade},
    },
    response::Response,
};
use futures_util::{StreamExt, future::BoxFuture, stream::FuturesUnordered};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{collections::HashSet, time::Duration};
use tokio::{sync::mpsc, time::timeout};

pub async fn upgrade(State(app): State<App>, ws: WebSocketUpgrade) -> Response {
    ws.max_message_size(128 * 1024)
        .max_frame_size(128 * 1024)
        .on_upgrade(move |socket| async move {
            let _ = serve(socket, &app).await;
        })
}

#[derive(Deserialize)]
#[serde(tag = "method", content = "params")]
enum Request {
    #[serde(rename = "initialize")]
    Initialize {
        #[serde(rename = "clientInfo")]
        client_info: Value,
    },
    #[serde(rename = "thread/start")]
    Start(Empty),
    #[serde(rename = "thread/resume")]
    Resume(ThreadId),
    #[serde(rename = "thread/read")]
    Read(ThreadId),
    #[serde(rename = "turn/start")]
    Turn(Box<Input>),
    #[serde(rename = "turn/steer")]
    Steer(Steer),
    #[serde(rename = "turn/interrupt")]
    Interrupt(Interrupt),
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Empty {}
#[derive(Deserialize)]
#[serde(deny_unknown_fields, rename_all = "camelCase")]
struct ThreadId {
    thread_id: String,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields, rename_all = "camelCase")]
struct Input {
    thread_id: String,
    input: Vec<Part>,
    #[serde(default)]
    allowed_tools: Option<Vec<String>>,
    #[serde(default)]
    memory_namespace: Option<String>,
    #[serde(default)]
    discussion_only: bool,
    #[serde(default)]
    planning: bool,
    #[serde(default)]
    required_checks: Option<Value>,
    #[serde(default)]
    required_commands: Option<Value>,
    #[serde(default)]
    required_changes: Option<Value>,
    #[serde(default)]
    allowed_commands: Option<Value>,
    #[serde(default)]
    allowed_write_paths: Option<Value>,
    #[serde(default)]
    context: Option<Value>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields, rename_all = "camelCase")]
struct Steer {
    thread_id: String,
    expected_turn_id: String,
    input: Vec<Part>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields, rename_all = "camelCase")]
struct Interrupt {
    thread_id: String,
    turn_id: String,
}
#[derive(Deserialize)]
#[serde(tag = "type", rename_all = "camelCase", deny_unknown_fields)]
enum Part {
    Text { text: String },
}
fn message(input: Vec<Part>) -> Result<String> {
    ensure!((1..=16).contains(&input.len()), "expected text input");
    let s = input
        .into_iter()
        .map(|Part::Text { text }| text)
        .collect::<Vec<_>>()
        .join("\n");
    ensure!(
        !s.trim().is_empty() && s.len() <= 65536,
        "invalid input length"
    );
    Ok(s)
}

#[derive(Default, PartialEq)]
enum Phase {
    #[default]
    New,
    Negotiating,
    Ready,
}
struct Connection<'a> {
    rt: &'a Runtime,
    phase: Phase,
    attached: HashSet<String>,
    jobs: FuturesUnordered<BoxFuture<'a, Result<()>>>,
    out: mpsc::Sender<Value>,
}
async fn serve(mut socket: WebSocket, rt: &Runtime) -> Result<()> {
    let (tx, mut rx) = mpsc::channel(64);
    let mut connection = Connection {
        rt,
        phase: Phase::New,
        attached: HashSet::new(),
        jobs: FuturesUnordered::new(),
        out: tx,
    };
    loop {
        let frames = tokio::select! {
            _=rt.shutdown.cancelled()=>break,
            Some(job)=connection.jobs.next(),if !connection.jobs.is_empty()=>{job?;continue},
            Some(event)=rx.recv()=>vec![event],
            packet=socket.recv()=>match packet {
                Some(Ok(Message::Text(s)))=>connection.receive(&s),
                Some(Ok(Message::Ping(_)|Message::Pong(_)))=>continue,
                _=>break,
            }
        };
        for frame in frames {
            timeout(
                Duration::from_secs(5),
                socket.send(Message::Text(frame.to_string().into())),
            )
            .await??;
        }
    }
    Ok(())
}
fn failure(id: &Value, code: i32, message: &str) -> Value {
    json!({"id":id,"error":{"code":code,"message":message}})
}
fn approval(sid: &str, task: &str, ticket: &str, preview: &Value) -> Value {
    json!({"id":format!("approval:{task}:{ticket}"),"method":"item/tool/requestApproval","params":{
        "threadId":sid,"turnId":task,"tool":preview["tool"],"arguments":preview["arguments"]}})
}
impl Connection<'_> {
    fn receive(&mut self, s: &str) -> Vec<Value> {
        let Ok(frame) = serde_json::from_str::<Value>(s) else {
            return vec![failure(&Value::Null, -32700, "invalid JSON")];
        };
        let id = &frame["id"];
        if frame["method"] == "initialized" && id.is_null() && self.phase == Phase::Negotiating {
            self.phase = Phase::Ready;
            return vec![];
        }
        if !(id.is_i64() || id.as_str().is_some_and(valid_key)) {
            return vec![failure(&Value::Null, -32600, "request id required")];
        }
        let r = if frame.get("method").is_none() && self.phase == Phase::Ready {
            self.answer(&frame)
        } else {
            match serde_json::from_value::<Request>(frame.clone()) {
                Ok(req) => self.handle(id, req),
                Err(_) => return vec![failure(id, -32602, "unsupported method or parameters")],
            }
        };
        r.unwrap_or_else(|e| vec![failure(id, -32000, &e.to_string())])
    }
    fn check(&self, sid: &str) -> Result<()> {
        ensure!(self.attached.contains(sid), "thread is not attached");
        Ok(())
    }
    fn handle(&mut self, id: &Value, request: Request) -> Result<Vec<Value>> {
        let response = |result: Value| json!({"id":id,"result":result});
        if let Request::Initialize { client_info } = request {
            ensure!(self.phase == Phase::New, "already initialized");
            ensure!(
                valid_key(text(&client_info, "name")),
                "clientInfo.name required"
            );
            self.phase = Phase::Negotiating;
            return Ok(vec![response(
                json!({"userAgent":concat!("clavis-agent/",env!("CARGO_PKG_VERSION")),"protocol":"clavis/2"}),
            )]);
        }
        ensure!(
            self.phase == Phase::Ready,
            "initialize and send initialized first"
        );
        match request {
            Request::Initialize { .. } => unreachable!(),
            Request::Read(t) => {
                self.check(&t.thread_id)?;
                Ok(vec![response(
                    json!({"thread":projection::thread(self.rt.db.thread(&t.thread_id)?)}),
                )])
            }
            Request::Start(_) | Request::Resume(_) => {
                let fresh = matches!(request, Request::Start(_));
                ensure!(self.attached.len() < 64, "thread limit");
                let sid = match request {
                    Request::Resume(t) => t.thread_id,
                    _ => self.rt.db.create_thread()?,
                };
                ensure!(valid_key(&sid), "invalid thread id");
                let thread = projection::thread(self.rt.db.thread(&sid)?);
                self.attached.insert(sid.clone());
                let mut frames = vec![response(json!({"thread":thread}))];
                if fresh {
                    frames.push(json!({"method":"thread/started","params":{"thread":thread}}));
                } else {
                    for p in self.rt.threads.pending(&self.rt.db, Some(&sid))? {
                        frames.push(approval(
                            &sid,
                            text(&p, "task_id"),
                            text(&p, "approval_id"),
                            &p,
                        ));
                    }
                }
                Ok(frames)
            }
            Request::Turn(t) => {
                self.check(&t.thread_id)?;
                let mut b = json!({"message":message(t.input)?,"session_id":t.thread_id,"discussion_only":t.discussion_only,"planning":t.planning,"context":t.context});
                if let Some(ns) = t.memory_namespace {
                    b["memory_namespace"] = json!(ns);
                }
                if let Some(paths) = t.allowed_write_paths {
                    b["allowed_write_paths"] = paths;
                }
                if let Some(names) = t.allowed_commands {
                    b["allowed_commands"] = names;
                }
                if let Some(paths) = t.required_changes {
                    b["required_changes"] = paths;
                }
                if let Some(commands) = t.required_commands {
                    b["required_commands"] = commands;
                }
                if let Some(checks) = t.required_checks {
                    b["required_checks"] = checks;
                }
                if let Some(names) = t.allowed_tools {
                    b["allowed_tools"] = json!(names);
                }
                let w = self.rt.prepare(&b, Default::default())?;
                let turn = self.rt.submit(Submission::Start(Box::new(w)))?;
                let info = json!({"id":turn.work.task,"status":"inProgress","items":[]});
                self.jobs
                    .push(Box::pin(projection::run(self.rt, turn, self.out.clone())));
                Ok(vec![
                    response(json!({"turn":info})),
                    json!({"method":"turn/started","params":{"threadId":t.thread_id,"turn":info}}),
                ])
            }
            Request::Steer(t) => {
                self.check(&t.thread_id)?;
                self.rt.threads.steer(
                    &self.rt.db,
                    &t.thread_id,
                    &t.expected_turn_id,
                    message(t.input)?,
                )?;
                Ok(vec![response(json!({"turnId":t.expected_turn_id}))])
            }
            Request::Interrupt(t) => {
                self.check(&t.thread_id)?;
                let outcome =
                    self.rt
                        .threads
                        .interrupt(&self.rt.db, Some(&t.thread_id), &t.turn_id)?;
                ensure!(
                    !matches!(outcome, crate::threads::Interrupt::Inactive),
                    "inactive turn"
                );
                let mut frames = vec![response(json!({}))];
                if matches!(outcome, crate::threads::Interrupt::Pending) {
                    frames.push(projection::completed(
                        &t.thread_id,
                        &t.turn_id,
                        "cancelled",
                        Value::Null,
                    ));
                }
                Ok(frames)
            }
        }
    }
    fn answer(&mut self, frame: &Value) -> Result<Vec<Value>> {
        let (task, ticket) = text(frame, "id")
            .strip_prefix("approval:")
            .and_then(|s| s.split_once(':'))
            .context("invalid approval id")?;
        let thread = self.rt.db.pending_session(task, ticket)?;
        let sid = &thread;
        self.check(sid)?;
        match text(&frame["result"], "decision") {
            "accept" => {
                let turn = self.rt.submit(Submission::Approve { task, ticket })?;
                self.jobs
                    .push(Box::pin(projection::run(self.rt, turn, self.out.clone())));
                Ok(vec![])
            }
            "decline" => {
                self.rt.db.resolve(task, ticket, false)?;
                Ok(vec![projection::completed(
                    sid,
                    task,
                    "rejected",
                    Value::Null,
                )])
            }
            _ => bail!("expected accept or decline"),
        }
    }
}
