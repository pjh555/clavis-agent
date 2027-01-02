//! Transport-independent SDK. The host can plug in an inference backend and
//! trusted Rust tools without starting a listener or shelling out to a CLI.
use crate::{
    Runtime,
    domain::{plan, text},
    protocol::{Feed, Progress},
    runtime::App,
    threads::{Submission, Turn},
    tools::NativeTool,
};
use anyhow::{Context, Result, ensure};
use futures_util::future::BoxFuture;
use serde_json::{Value, json};
use std::{
    fs,
    os::unix::fs::{DirBuilderExt, PermissionsExt},
    path::Path,
    sync::Arc,
};
use tokio::sync::mpsc;

pub struct ModelRequest {
    pub messages: Vec<Value>,
    pub functions: Vec<Value>,
    pub deltas: mpsc::Sender<String>,
}
/// Return the assistant message, including any OpenAI-style tool_calls.
/// The future is dropped on interruption. Do not detach external side effects.
pub trait Model: Send + Sync {
    fn complete(&self, request: ModelRequest) -> BoxFuture<'_, Result<Value>>;
}
impl<F, Fut> Model for F
where
    F: Fn(ModelRequest) -> Fut + Send + Sync,
    Fut: Future<Output = Result<Value>> + Send + 'static,
{
    fn complete(&self, request: ModelRequest) -> BoxFuture<'_, Result<Value>> {
        Box::pin(self(request))
    }
}

impl Runtime {
    /// Stream only to a bounded drain. A proposal has no session, tool
    /// dispatcher, or authority until the caller validates the complete reply.
    pub(crate) async fn proposal(
        &self,
        prompt: &str,
        input: &Value,
        functions: Vec<Value>,
        max_bytes: usize,
    ) -> Result<Value> {
        self.propose_as(prompt, input, functions, max_bytes, false)
            .await
    }
    pub(crate) async fn propose_as(
        &self,
        prompt: &str,
        input: &Value,
        functions: Vec<Value>,
        max_bytes: usize,
        review: bool,
    ) -> Result<Value> {
        let work = crate::domain::Work {
            messages: vec![
                json!({"role":"system","content":prompt}),
                json!({"role":"user","content":input.to_string()}),
            ],
            ..Default::default()
        };
        let messages = crate::context::for_request(&work, &self.config, &functions)?;
        let (deltas, mut rx) = mpsc::channel(16);
        let future = self.complete_as(
            review,
            ModelRequest {
                messages,
                functions,
                deltas,
            },
        );
        tokio::pin!(future);
        let mut bytes = 0;
        loop {
            tokio::select! {
                biased;
                answer=&mut future=>return answer,
                Some(delta)=rx.recv()=>{
                    bytes+=delta.len();
                    ensure!(bytes<=max_bytes,"oversized proposal stream");
                }
            }
        }
    }

    /// A single inference boundary for turns, voice previews and team plans.
    pub(crate) async fn complete(&self, request: ModelRequest) -> Result<Value> {
        self.complete_as(false, request).await
    }
    pub(crate) async fn complete_as(&self, review: bool, request: ModelRequest) -> Result<Value> {
        if review && let Some(reviewer) = &self.reviewer {
            return reviewer
                .complete(request.messages, request.functions, request.deltas)
                .await;
        }
        if let Some(model) = &self.model_override {
            model.complete(request).await
        } else {
            self.models
                .complete(request.messages, request.functions, request.deltas)
                .await
        }
    }
}

#[derive(Clone)]
pub struct Harness(App);

/// A reservation is held until execution finishes or the host drops the run.
pub struct Run<'a> {
    rt: &'a Runtime,
    turn: Turn<'a>,
}
impl Run<'_> {
    pub fn task_id(&self) -> &str {
        &self.turn.work.task
    }
    pub fn session_id(&self) -> &str {
        &self.turn.work.session
    }
    pub async fn execute(self, events: Option<mpsc::Sender<Progress>>) -> Result<Value> {
        self.rt.drive(self.turn, events).await
    }
}

impl Harness {
    /// The SDK uses a dedicated private directory, with a files/ workspace.
    pub fn open(
        state: impl AsRef<Path>,
        config: Value,
        tools: Vec<NativeTool>,
        model: Option<Arc<dyn Model>>,
    ) -> Result<Self> {
        let state = state.as_ref();
        Self::open_with_workspace(state, &state.join("files"), config, tools, model)
    }

    /// Keep the operation journal across disposable private checkouts.
    /// The host owns both paths and must pin them for the life of this instance.
    pub fn open_with_workspace(
        state: &Path,
        root: &Path,
        config: Value,
        tools: Vec<NativeTool>,
        model: Option<Arc<dyn Model>>,
    ) -> Result<Self> {
        for dir in [state, root] {
            fs::DirBuilder::new()
                .recursive(true)
                .mode(0o700)
                .create(&dir)?;
            let metadata = fs::symlink_metadata(&dir)?;
            ensure!(
                metadata.is_dir() && metadata.permissions().mode() & 0o077 == 0,
                "private state and workspace directories required (0700)"
            );
        }
        ensure!(
            text(&config, "workspace").is_empty(),
            "embedded workspace is selected by the host"
        );
        ensure!(
            !state.canonicalize()?.starts_with(root.canonicalize()?),
            "state inside workspace"
        );
        Ok(Self(Runtime::with_tools(
            config, state, root, tools, model,
        )?))
    }
    /// Accept a chat message, an explicit plan, or a named tool invocation.
    pub fn submit(&self, request: Value) -> Result<Run<'_>> {
        let turn = self.0.request_turn(&request)?;
        Ok(Run { rt: &self.0, turn })
    }
    pub async fn run(&self, request: Value) -> Result<Value> {
        self.submit(request)?.execute(None).await
    }
    /// Execute a bounded, scoped graph of discussion or read-only jobs.
    pub async fn subagents(&self, request: Value) -> Result<Value> {
        crate::agent::subagents(&self.0, &request).await
    }
    /// Sensitive, opt-in review of the exact pending patch. Does not consume approval.
    pub fn patch_review(&self, task: &str, ticket: &str) -> Result<Value> {
        self.0.patch_review(task, ticket)
    }
    /// Opt-in, bounded reranking. Returns only current records, never model prose.
    pub async fn semantic_memory(&self, request: Value) -> Result<Value> {
        crate::memory::semantic_memory(&self.0, &request).await
    }
    /// Index a bounded batch or query an existing scoped vector index.
    pub async fn vector_memory(&self, action: &str, request: Value) -> Result<Value> {
        crate::memory::vector_memory(&self.0, action, &request).await
    }
    /// Start, inspect or review a scoped background consolidation job.
    pub async fn memory_job(&self, action: &str, request: Value) -> Result<Value> {
        crate::memory::consolidate(&self.0, action, &request).await
    }
    /// Host-managed memory. Callers of the SDK are trusted, as with approval.
    pub fn memory(&self, action: &str, request: Value) -> Result<Value> {
        self.0.memory_request(action, &request)
    }
    /// Ask for a validated proposal without spawning any children.
    pub async fn plan_team(&self, request: Value) -> Result<Value> {
        crate::agent::plan_team(&self.0, &request).await
    }
    pub async fn plan_mission(&self, input: Value) -> Result<Value> {
        self.0.mission(&input, true).await
    }
    pub async fn submit_mission(&self, input: Value) -> Result<Value> {
        self.0.mission(&input, false).await
    }
    pub fn mission_status(&self, id: &str) -> Result<Value> {
        self.0.db.mission_status(id)
    }
    pub fn control_mission(&self, id: &str, op: &str, input: Value) -> Result<Value> {
        self.0.control_mission(id, op, &input)
    }
    /// Embedded hosts call periodically. Advances all eligible scheduled work.
    pub async fn tick_scheduler(&self) -> Result<usize> {
        let limit = crate::store::schedule::capacity(&self.0.config)?;
        ensure!(limit > 0, "scheduler disabled");
        let jobs = self.0.db.ready_jobs(limit)?;
        self.0.admit_jobs(&jobs).await
    }
    /// Decompose the goal and launch only a fully validated, durable graph.
    pub async fn auto_team(&self, request: Value) -> Result<Value> {
        crate::agent::auto_team(&self.0, &request).await
    }
    /// Submit a durable graph. Optional `subagents[].review` gates a local
    /// read, a scoped edit or a discussion. It may authorize one alternate session.
    pub async fn submit_team(&self, request: Value) -> Result<Value> {
        crate::agent::submit_team(&self.0, &request).await
    }
    /// Includes candidate replies and verdicts for reviewed nodes. Treat
    /// these as sensitive even if the reviewer rejected the answer.
    pub fn team_status(&self, id: &str) -> Result<Value> {
        crate::agent::team_status(&self.0, id)
    }
    /// Archive or promote the selected outcome with explicit host authorization.
    pub fn team_memory(&self, id: &str, request: Value) -> Result<Value> {
        crate::agent::remember(&self.0, id, &request)
    }
    pub fn revise_team(&self, id: &str, request: Value) -> Result<Value> {
        crate::agent::revise_team(&self.0, id, &request)
    }
    /// Stop new work and let already admitted children and approvals settle.
    pub fn pause_team(&self, id: &str) -> Result<Value> {
        crate::agent::pause_team(&self.0, id)
    }
    pub async fn resume_team(&self, id: &str) -> Result<Value> {
        crate::agent::resume_team(&self.0, id).await
    }
    pub fn cancel_team(&self, id: &str) -> Result<Value> {
        crate::agent::cancel_team(&self.0, id)
    }
    /// Admit an autonomous task and acknowledge only after its recovery point exists.
    pub async fn submit_goal(&self, mut request: Value) -> Result<Value> {
        ensure!(request.is_object(), "goal must be an object");
        request["durable"] = json!(true);
        enqueue(self.0.clone(), request).await
    }
    pub fn goals(&self) -> Result<Vec<Value>> {
        self.0.db.goals("", true)
    }
    pub async fn continue_goal(&self, session: &str, task: &str) -> Result<Value> {
        continue_goal(self.0.clone(), session, task).await
    }
    /// Consume one ticket and detach the rest of the turn from the caller.
    pub async fn approve_background(&self, task: &str, ticket: &str) -> Result<Value> {
        approve_background(self.0.clone(), task, ticket).await
    }
    pub fn teams(&self) -> Result<Value> {
        crate::agent::list_teams(&self.0)
    }
    pub fn mcp_sessions(&self) -> Value {
        self.0.local.mcp_sessions()
    }
    pub fn mcp_disconnect(&self, request: Value) -> Result<Value> {
        self.0.local.mcp_disconnect(&request)
    }
    pub async fn refresh_skills(&self) -> Result<Value> {
        self.0.refresh_skills().await
    }
    pub fn skills(&self) -> Result<Vec<Value>> {
        self.0.skill_catalog(1000)
    }
    pub fn tools(&self) -> Result<Vec<Value>> {
        self.0.available_tools()
    }
    pub fn cancel(&self, task: &str) -> Result<bool> {
        self.0.cancel(task)
    }
    /// Request cancellation of a waiting or started operation. In-flight writes may have taken effect.
    pub fn cancel_tool(&self, session: &str, task: &str, item: &str) -> bool {
        self.0.threads.cancel_tool(session, task, item)
    }

    pub fn steer(&self, session: &str, task: &str, input: &str) -> Result<()> {
        self.0
            .threads
            .steer(&self.0.db, session, task, input.to_owned())
    }
    pub fn pause(&self, session: &str, task: &str) -> Result<()> {
        self.0.threads.request_pause(session, task)
    }
    pub async fn resume(&self, session: &str, task: &str, events: Feed) -> Result<Value> {
        self.0.resume_paused(session, task, events).await
    }
    pub fn pending(&self) -> Result<Vec<Value>> {
        self.0.threads.pending(&self.0.db, None)
    }
    pub async fn decide(
        &self,
        task: &str,
        ticket: &str,
        accept: bool,
        events: Feed,
    ) -> Result<Value> {
        if accept {
            self.0
                .drive(self.0.submit(Submission::Approve { task, ticket })?, events)
                .await
        } else {
            self.0.approve(task, ticket, false).await
        }
    }
    pub fn task(&self, task: &str) -> Result<Value> {
        self.0.task_report(task)
    }
    pub fn thread(&self, sid: &str) -> Result<Value> {
        self.0.db.thread(sid)
    }
    pub fn timeline(&self, sid: &str, task: &str, after: i64) -> Result<Vec<Value>> {
        self.0.db.timeline(sid, task, after)
    }
    pub fn recall_history(
        &self,
        sid: &str,
        agent: &str,
        query: &str,
        limit: i64,
    ) -> Result<Vec<Value>> {
        self.0.db.recall_history(sid, agent, query, limit)
    }
    /// Activate previously scheduled teams on an embedded Tokio runtime.
    /// Newly submitted automatic teams start the same scheduler on demand.
    pub fn start_team_scheduler(&self) -> Result<()> {
        tokio::runtime::Handle::try_current().context("team scheduler requires Tokio")?;
        ensure!(!self.0.shutdown.is_cancelled(), "team scheduler stopping");
        crate::agent::start_scheduler(&self.0);
        Ok(())
    }
    pub fn shutdown(&self) {
        self.0.shutdown.cancel();
    }
}

impl Runtime {
    pub(crate) fn patch_review(&self, task: &str, ticket: &str) -> Result<Value> {
        let w = self.db.review_work(task, ticket)?;
        let a = w.actions.front().context("empty checkpoint")?;
        ensure!(
            matches!(a.name.as_str(), "apply_patch_set" | "apply_patch"),
            "no pending patch"
        );
        self.checked(&w, a)?;
        Ok(json!({"task_id":task,"tool":a.name,"arguments":a.args}))
    }
    pub(crate) async fn resume_paused(
        &self,
        session: &str,
        task: &str,
        events: Feed,
    ) -> Result<Value> {
        ensure!(
            crate::domain::valid_key(session) && crate::domain::valid_key(task),
            "session and task required"
        );
        let turn = self.submit(Submission::Resume {
            session,
            task,
            workspace: self.local.workspace_id()?,
            expected: None,
        })?;
        self.drive(turn, events).await
    }
    pub(crate) fn request_turn(&self, b: &Value) -> Result<Turn<'_>> {
        let shapes = ["plan", "message", "name"]
            .iter()
            .filter(|key| b.get(**key).is_some())
            .count();
        ensure!(shapes == 1, "provide exactly one of message, plan, or name");
        let actions = if let Some(graph) = b.get("plan") {
            plan(graph)?
        } else if b.get("name").is_some() {
            [crate::domain::Action::parse(b)?].into()
        } else {
            Default::default()
        };
        self.submit(Submission::Start(Box::new(self.prepare(b, actions)?)))
    }
    pub(crate) fn task_report(&self, task: &str) -> Result<Value> {
        ensure!(crate::domain::valid_key(task), "task id required");
        let state = self.db.tasks("", task)?.pop().context("task not found")?;
        let mut report = json!({"ok":true,"task":state,"plan":self.db.plan_reports(task,1)?.pop(),"operations":self.db.ops(task)?, "active_tools": self.threads.active_tools(task)});
        if let Some(goal) = self.db.goals(task, false)?.pop() {
            report["recovery"] = goal;
        }
        Ok(report)
    }
}

/// Admission precedes acknowledgement. Ordinary background tasks outlive
/// the submitting HTTP connection. Durable goals also have recovery points.
pub(crate) async fn enqueue(app: App, mut request: Value) -> Result<Value> {
    ensure!(
        request["message"].is_string(),
        "background tasks require a message"
    );
    if request.get("planning").is_none() {
        request["planning"] = json!(true);
    }
    background(app, Background::New(request)).await
}

pub(crate) async fn continue_goal(app: App, session: &str, task: &str) -> Result<Value> {
    ensure!(
        crate::domain::valid_key(session) && crate::domain::valid_key(task),
        "session and task required"
    );
    background(app, Background::Resume(session.into(), task.into(), None)).await
}
pub(crate) async fn approve_background(app: App, task: &str, ticket: &str) -> Result<Value> {
    ensure!(
        crate::domain::valid_key(task) && crate::domain::valid_key(ticket),
        "task and approval required"
    );
    background(app, Background::Approve(task.into(), ticket.into())).await
}

enum Background {
    New(Value),
    Resume(String, String, Option<u64>),
    Approve(String, String),
}
async fn background(app: App, op: Background) -> Result<Value> {
    let (tx, rx) = tokio::sync::oneshot::channel();
    tokio::spawn(async move {
        let admission = match op {
            Background::Approve(task, ticket) => app.submit(Submission::Approve {
                task: &task,
                ticket: &ticket,
            }),
            Background::New(request) => app.request_turn(&request),
            Background::Resume(sid, id, expected) => {
                app.local.workspace_id().and_then(|workspace| {
                    app.submit(Submission::Resume {
                        session: &sid,
                        task: &id,
                        workspace,
                        expected,
                    })
                })
            }
        };
        let turn = match admission {
            Ok(turn) => turn,
            Err(e) => {
                let _ = tx.send(Err(e));
                return;
            }
        };
        let ack = json!({"ok":true,"status":"accepted","task_id":turn.work.task,"session_id":turn.work.session});
        let detached = turn.work.durable.is_some() || turn.approved;
        if tx.send(Ok(ack)).is_ok() || detached {
            let _ = app.drive(turn, None).await;
        }
    });
    rx.await.context("background worker stopped")?
}

impl Runtime {
    /// Daemon-only startup hook, after listeners have been bound.
    /// Team timers are authorized by individual persisted team policies.
    /// The global recovery flag controls independent single-goal restarts.
    pub async fn resume_recovered(self: &Arc<Self>) -> Result<usize> {
        crate::agent::start_scheduler(self);
        if self.config["recovery"]["auto_resume"] != true {
            return Ok(0);
        }
        let mut cursor = 0;
        let admitted = self.resume_batch(&mut cursor).await?;
        let weak = Arc::downgrade(self);
        let shutdown = self.shutdown.clone();
        tokio::spawn(async move {
            loop {
                tokio::select! {
                    _=shutdown.cancelled()=>break,
                    _=tokio::time::sleep(std::time::Duration::from_secs(1))=>{}
                }
                let Some(app) = weak.upgrade() else { break };
                if let Err(e) = app.resume_batch(&mut cursor).await {
                    eprintln!("goal recovery scan failed: {e}");
                }
            }
        });
        Ok(admitted)
    }
    async fn resume_batch(self: &Arc<Self>, cursor: &mut i64) -> Result<usize> {
        let mut goals = self.db.restart_candidates(*cursor)?;
        *cursor = if goals.len() < 16 {
            0
        } else {
            goals.last().unwrap()["cursor"]
                .as_i64()
                .context("missing cursor")?
        };
        let slots = crate::store::schedule::capacity(&self.config)?;
        if slots > 0 {
            goals.extend(self.db.ready_jobs(slots)?);
        }
        self.admit_jobs(&goals).await
    }
    async fn admit_jobs(self: &Arc<Self>, goals: &[Value]) -> Result<usize> {
        let mut admitted = 0;
        for goal in goals {
            if goal["route"] == "repo" {
                if matches!(
                    self.threads.admit_repo(&self.db, text(goal, "task_id")),
                    Ok(true)
                ) {
                    admitted += 1;
                }
                continue;
            }
            let generation = goal["generation"].as_u64().context("missing generation")?;
            if background(
                self.clone(),
                Background::Resume(
                    text(goal, "session_id").into(),
                    text(goal, "task_id").into(),
                    Some(generation),
                ),
            )
            .await
            .is_ok()
            {
                admitted += 1;
            }
        }

        Ok(admitted)
    }
}
