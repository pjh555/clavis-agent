//! Durable plan state. Only the dispatcher advances step status. The model
//! proposes concrete steps and can neither mark them done nor grant access.
use crate::{
    domain::*,
    protocol::{Feed, Progress, emit},
    runtime::Runtime,
};
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::VecDeque;

#[derive(Serialize, Deserialize, Clone, Copy)]
#[serde(default, deny_unknown_fields)]
pub(crate) struct Limits {
    pub update_plan: bool,
    pub max_rounds: u8,
    pub max_steps: usize,
    pub parallel_reads: usize,
    pub max_replans: u8,
    pub timeout_secs: u64,
}
impl Default for Limits {
    fn default() -> Self {
        Self {
            update_plan: false,
            max_rounds: 12,
            max_steps: MAX_STEPS,
            parallel_reads: 4,
            max_replans: 2,
            timeout_secs: 180,
        }
    }
}
impl Limits {
    pub fn from_config(config: &Value) -> Result<Self> {
        let v: Self =
            serde_json::from_value(config.get("harness").cloned().unwrap_or_else(|| json!({})))
                .context("invalid harness limits")?;
        ensure!(
            (1..=128).contains(&v.max_rounds)
                && (1..=MAX_GOAL_STEPS).contains(&v.max_steps)
                && (1..=8).contains(&v.parallel_reads)
                && v.max_replans <= 16
                && (1..=3600).contains(&v.timeout_secs),
            "harness budget outside supported range"
        );
        Ok(v)
    }
}

#[derive(Clone, Serialize, Deserialize, Debug, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum StepState {
    Pending,
    Running,
    WaitingApproval,
    Completed,
    Failed,
    Unverified,
    Skipped,
    Interrupted,
}
#[derive(Serialize, Deserialize)]
struct Step {
    revision: u8,
    id: String,
    name: String,
    depends_on: Vec<String>,
    checks: usize,
    state: StepState,
}
#[derive(Serialize, Deserialize, Default)]
pub struct Workflow {
    pub autonomous: bool,
    #[serde(default)]
    pub checklist: Option<Value>,
    #[serde(default)]
    pub audit: crate::verification::Audit,
    #[serde(default)]
    command_checks: std::collections::BTreeMap<String, bool>,
    pub revision: u8,
    pub replans: u8,
    steps: Vec<Step>,
    // The following are private checkpoint data, never part of public progress.
    pub call: Option<String>,
    pub results: Vec<Value>,
    pub committed: Vec<(String, Value)>,
    pub needs_replan: bool,
    #[serde(default)]
    required: Vec<(Action, bool)>,
}
impl Workflow {
    pub fn autonomous() -> Self {
        Self {
            autonomous: true,
            ..Default::default()
        }
    }
    pub fn require_commands(&mut self, rt: &Runtime, w: &Work, checks: &Value) -> Result<()> {
        let names = checks
            .as_array()
            .context("required_commands must be an array")?;
        ensure!(
            (1..=8).contains(&names.len()),
            "expected 1-8 required commands"
        );
        for name in names {
            let action = Action::parse(&json!({"name":"run_command","arguments":{"name":name}}))?;
            rt.checked(w, &action)?;
            ensure!(
                rt.is_check(&action),
                "required commands must use check_only profiles"
            );
            let key = name.as_str().context("expected profile name")?.to_owned();
            ensure!(
                self.command_checks.insert(key, false).is_none(),
                "duplicate required command"
            );
        }
        Ok(())
    }
    pub fn require(&mut self, rt: &Runtime, w: &Work, checks: &Value) -> Result<()> {
        let list = checks
            .as_array()
            .context("required_checks must be an array")?;
        ensure!(
            (1..=8).contains(&list.len()) && checks.to_string().len() <= 16384,
            "invalid required_checks size"
        );
        for check in list {
            ensure!(
                check.as_object().is_some_and(|obj| obj.len() == 3)
                    && check["tool"].is_string()
                    && check["arguments"].is_object()
                    && check["expect"].is_object(),
                "each check requires tool, arguments and expect"
            );
        }
        for a in plan(&json!({"steps":checks}))? {
            rt.checked(w, &a)?;
            ensure!(
                !rt.is_write(&a)? && !a.expect.is_empty(),
                "goal checks require a read and non-empty expect"
            );
            self.required.push((a, false));
        }
        Ok(())
    }
    pub fn observe(&mut self, action: &Action, value: &Value, successful: bool, write: bool) {
        for (check, met) in &mut self.required {
            if write {
                *met = false;
            } else if action.name == check.name && action.args == check.args {
                *met = successful && passed(check, value);
            }
        }
    }
    pub fn outstanding(&self) -> Vec<Value> {
        self.required
            .iter()
            .filter(|(_, met)| !*met)
            .map(|(a, _)| json!({"tool":a.name,"arguments":a.args,"expect":a.expect}))
            .collect()
    }
    pub fn fixed(actions: &VecDeque<Action>) -> Self {
        let mut flow = Self::default();
        flow.append(actions);
        flow
    }
    pub fn append(&mut self, actions: &VecDeque<Action>) {
        self.revision += 1;
        self.needs_replan = false;
        self.steps.extend(actions.iter().map(|a| Step {
            revision: self.revision,
            id: a.step_id.clone(),
            name: a.name.clone(),
            depends_on: a.depends_on.clone(),
            checks: a.expect.len(),
            state: StepState::Pending,
        }));
    }
    pub fn mark(&mut self, a: &Action, state: StepState) {
        if let Some(step) = self
            .steps
            .iter_mut()
            .rev()
            .find(|s| s.revision == self.revision && s.id == a.step_id)
        {
            step.state = state;
        }
    }
    pub fn halt(&mut self) {
        for s in &mut self.steps {
            s.state = match s.state {
                StepState::Running | StepState::WaitingApproval => StepState::Interrupted,
                StepState::Pending => StepState::Skipped,
                _ => continue,
            };
        }
    }
    pub fn snapshot(&self, id: &str) -> Value {
        json!({"checklist":self.checklist,"plan_id":id,"mode":if self.autonomous{"autonomous"}else{"explicit"},"revision":self.revision,"replans":self.replans,"steps":self.steps,"verification":self.audit.view(),"pending_changes":self.audit.pending_targets().len(),"pending_command_checks":self.outstanding_commands().len(),"checks":{"total":self.required.len(),"passed":self.required.iter().filter(|(_,met)|*met).count()}})
    }
    pub fn track_command(&mut self, a: &Action, passed: bool) {
        self.command_checks
            .insert(text(&a.args, "name").to_owned(), passed);
    }
    pub fn invalidate_command_checks(&mut self) {
        for met in self.command_checks.values_mut() {
            *met = false;
        }
    }
    pub(crate) fn recheck_on_resume(&mut self) {
        // Another actor could have changed the workspace while it was idle.
        self.invalidate_command_checks();
        for (_, met) in &mut self.required {
            *met = false;
        }
    }
    pub fn outstanding_commands(&self) -> Vec<&str> {
        self.command_checks
            .iter()
            .filter_map(|(key, met)| (!met).then_some(key.as_str()))
            .collect()
    }
    pub fn host_checks(&self) -> bool {
        !self.required.is_empty()
    }
    pub fn can_finish(&self) -> bool {
        self.revision > 0
            && !self.needs_replan
            && self.audit.pending_targets().is_empty()
            && self.command_checks.values().all(|done| *done)
            && self.required.iter().all(|(_, met)| *met)
            && self
                .steps
                .iter()
                .filter(|s| s.revision == self.revision)
                .all(|s| s.state == StepState::Completed)
    }
    pub fn retry(&mut self, limits: Limits) -> Result<()> {
        ensure!(
            self.replans < limits.max_replans,
            "replanning budget exhausted"
        );
        self.replans += 1;
        self.needs_replan = true;
        self.halt();
        Ok(())
    }
}
impl Runtime {
    pub(crate) async fn progress(&self, w: &Work, feed: &Feed) -> Result<()> {
        if let Some(state) = &w.workflow {
            let snapshot = state.snapshot(&w.task);
            self.db.put("plan", &w.task, &snapshot)?;
            emit(feed, Progress::Plan(snapshot)).await?;
        }
        Ok(())
    }
}

pub fn tool_schema(catalog: &[Value]) -> Value {
    let names: Vec<_> = catalog.iter().map(|v| text(v, "name")).collect();
    json!({"type":"function","function":{
        "name":"submit_plan",
        "description":"Propose an acyclic batch of executable steps. Use dependencies for ordering, concrete inputs and optional exact JSON Pointer checks. Wait for results before planning steps that need prior output.",
        "parameters":{"type":"object","required":["steps"],"additionalProperties":false,"properties":{
            "steps":{"type":"array","minItems":1,"maxItems":MAX_STEPS,"items":{
                "type":"object","required":["id","tool","arguments"],"additionalProperties":false,
                "properties":{
                    "id":{"type":"string"},
                    "tool":{"type":"string","enum":names},
                    "arguments":{"type":"object"},
                    "depends_on":{"type":"array","items":{"type":"string"}},
                    "expect":{"type":"object","description":"JSON pointer to expected literal, e.g. { \"/bytes\": 42 }"}
                }
            }}
        }}
    }})
}

pub fn passed(a: &Action, result: &Value) -> bool {
    a.expect
        .iter()
        .all(|(pointer, expected)| result.pointer(pointer) == Some(expected))
}

impl crate::store::Store {
    /// Show the current state even after an external cancellation or process
    /// crash. Only project typed step metadata, never an old raw plan payload.
    pub(crate) fn plan_reports(&self, task: &str, limit: i64) -> Result<Vec<Value>> {
        if task.is_empty() {
            self.expire_tickets()?;
        }
        let rows = self.query(
            "SELECT json_object('plan_id',o.key,'status',t.status,'snapshot',json(o.body))
          FROM objects o JOIN tasks t ON o.key=t.id
          WHERE o.kind='plan' AND (?1='' OR o.key=?1)
          ORDER BY o.rowid DESC LIMIT ?2",
            rusqlite::params![task, limit.clamp(1, 1000)],
        )?;
        Ok(rows
            .into_iter()
            .filter_map(|row| {
                let snap = &row["snapshot"];
                let mut flow = Workflow {
                    autonomous: match text(snap, "mode") {
                        "autonomous" => true,
                        "explicit" => false,
                        _ => return None,
                    },
                    checklist: snap.get("checklist").filter(|v| !v.is_null()).cloned(),
                    revision: serde_json::from_value(snap["revision"].clone()).ok()?,
                    replans: serde_json::from_value(snap["replans"].clone()).ok()?,
                    steps: serde_json::from_value(snap["steps"].clone()).ok()?,
                    ..Default::default()
                };
                if !matches!(
                    text(&row, "status"),
                    "running" | "waiting_approval" | "paused"
                ) {
                    flow.halt();
                }
                let mut public = flow.snapshot(text(&row, "plan_id"));
                if let (Some(total), Some(passed)) = (
                    snap["checks"]["total"].as_u64(),
                    snap["checks"]["passed"].as_u64(),
                ) {
                    public["checks"] = json!({"total":total,"passed":passed});
                }
                if let Some(count) = snap["pending_changes"].as_u64() {
                    public["pending_changes"] = json!(count);
                }
                if let Some(count) = snap["pending_command_checks"].as_u64() {
                    public["pending_command_checks"] = json!(count);
                }
                if let Ok(view) = serde_json::from_value::<crate::verification::View>(
                    snap["verification"].clone(),
                ) {
                    public["verification"] = json!(view);
                }
                Some(public)
            })
            .collect())
    }
}
