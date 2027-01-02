//! Persistable workflow state. It contains no handles to devices, clients or executors.
use anyhow::{Context, Result, bail, ensure};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::{HashSet, VecDeque};
pub fn id() -> String {
    uuid::Uuid::new_v4().simple().to_string()
}
pub fn text<'a>(v: &'a Value, k: &str) -> &'a str {
    v.get(k).and_then(Value::as_str).unwrap_or_default().trim()
}
pub fn now() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs() as i64
}
pub fn short(s: &str, n: usize) -> String {
    s.chars().take(n).collect()
}
pub fn valid_key(s: &str) -> bool {
    !s.is_empty() && s.len() <= 128 && !s.chars().any(char::is_control)
}
pub const MAX_STEPS: usize = 24;
pub const MAX_GOAL_STEPS: usize = 256;

#[derive(Serialize, Deserialize, Debug, Clone, Default)]
pub struct Action {
    pub name: String,
    pub args: Value,
    pub call_id: String,
    #[serde(default)]
    pub step_id: String,
    #[serde(default)]
    pub depends_on: Vec<String>,
    #[serde(default)]
    pub expect: std::collections::BTreeMap<String, Value>,
}
impl Action {
    pub fn parse(step: &Value) -> Result<Self> {
        let name = ["name", "tool", "capability"]
            .iter()
            .map(|k| text(step, k))
            .find(|n| valid_key(n))
            .context("missing tool name")?
            .to_owned();
        let args = step
            .get("arguments")
            .or_else(|| step.get("args"))
            .or_else(|| step.get("params"))
            .cloned()
            .unwrap_or(json!({}));
        ensure!(args.is_object(), "arguments must be an object");
        Ok(Self {
            name,
            args,
            ..Default::default()
        })
    }
    pub(crate) fn proposal(reply: &Value, max_bytes: usize) -> Result<Self> {
        ensure!(
            reply["role"] == "assistant"
                && reply.get("__clavis_history").is_none()
                && reply["function_call"].is_null()
                && reply.to_string().len() <= max_bytes,
            "invalid proposal response"
        );
        let calls = reply["tool_calls"]
            .as_array()
            .filter(|v| v.len() == 1)
            .context("expected a single proposal")?;
        Self::from_model(&calls[0])
    }
    pub fn from_model(v: &Value) -> Result<Self> {
        let f = &v["function"];
        let name = text(f, "name");
        let call_id = text(v, "id");
        ensure!(
            valid_key(name)
                && valid_key(call_id)
                && v["id"] == call_id
                && f["name"] == name
                && v.get("type").is_none_or(|t| t == "function"),
            "invalid tool call"
        );
        let args = match &f["arguments"] {
            Value::String(s) => serde_json::from_str(s).context("invalid tool JSON")?,
            v => v.clone(),
        };
        ensure!(args.is_object(), "invalid tool arguments");
        Ok(Self {
            name: name.to_string(),
            args,
            call_id: call_id.to_string(),
            ..Default::default()
        })
    }
    pub fn preview(&self) -> Value {
        let mut args = json!({});
        for (k, v) in self.args.as_object().into_iter().flatten() {
            args[k] = if matches!(
                k.as_str(),
                "path" | "filename" | "format" | "key" | "overwrite" | "server" | "name" | "url"
            ) {
                if k == "url" {
                    json!(
                        text(&self.args, "url")
                            .split(['?', '#'])
                            .next()
                            .unwrap_or("")
                    )
                } else {
                    v.clone()
                }
            } else {
                json!({"redacted":true,"bytes":v.to_string().len()})
            };
        }
        if self.name == "apply_patch_set"
            && let Some(edits) = self.args["edits"].as_array()
        {
            args["paths"] = json!(
                edits
                    .iter()
                    .filter_map(|e| e["path"].as_str())
                    .collect::<Vec<_>>()
            );
        }
        json!({"tool":self.name,"arguments":args})
    }
}
/// Stable topological order. No side effects during planning.
pub fn plan(value: &Value) -> Result<VecDeque<Action>> {
    bounded_plan(value, MAX_STEPS)
}

pub(crate) fn bounded_plan(value: &Value, limit: usize) -> Result<VecDeque<Action>> {
    let steps = value["steps"].as_array().context("expected plan.steps")?;
    ensure!((1..=limit).contains(&steps.len()), "invalid step count");
    let mut ids = HashSet::new();
    let mut remaining = Vec::new();
    for (n, step) in steps.iter().enumerate() {
        let fields = step.as_object().context("plan step must be an object")?;
        ensure!(
            fields.keys().all(|k| matches!(
                k.as_str(),
                "name"
                    | "tool"
                    | "capability"
                    | "id"
                    | "step_id"
                    | "args"
                    | "arguments"
                    | "params"
                    | "expect"
                    | "depends_on"
            )),
            "unknown step field"
        );
        for aliases in [
            &["id", "step_id"][..],
            &["name", "tool", "capability"],
            &["args", "arguments", "params"],
        ] {
            ensure!(
                aliases.iter().filter(|k| fields.contains_key(**k)).count() <= 1,
                "ambiguous step fields"
            );
        }
        let key = match step.get("id").or_else(|| step.get("step_id")) {
            Some(id) => id.as_str().context("step id must be text")?.to_owned(),
            None => format!("step-{n}"),
        };
        ensure!(
            valid_key(&key) && !key.chars().any(char::is_whitespace) && ids.insert(key.clone()),
            "invalid or duplicate step id"
        );
        let deps: Vec<String> =
            serde_json::from_value(step.get("depends_on").cloned().unwrap_or(json!([])))?;
        ensure!(
            deps.len() <= MAX_STEPS && deps.iter().collect::<HashSet<_>>().len() == deps.len(),
            "invalid dependencies"
        );
        let mut action = Action::parse(step)?;
        action.step_id = key.clone();
        action.depends_on = deps.clone();
        if let Some(expect) = step.get("expect") {
            action.expect = serde_json::from_value(expect.clone())
                .context("expect must map JSON pointers to expected values")?;
            ensure!(
                action.expect.len() <= 16
                    && action.expect.keys().all(|s| s.is_empty()
                        || (s.starts_with('/')
                            && s.split('~')
                                .skip(1)
                                .all(|tail| tail.starts_with(['0', '1'])))),
                "invalid result check"
            );
        }
        remaining.push((key, deps, action));
    }
    for (_, deps, _) in &remaining {
        ensure!(deps.iter().all(|k| ids.contains(k)), "unknown dependency");
    }
    let mut ordered = VecDeque::new();
    while !remaining.is_empty() {
        let Some(i) = remaining
            .iter()
            .position(|(_, deps, _)| deps.iter().all(|k| !ids.contains(k)))
        else {
            bail!("cyclic plan")
        };
        let (key, _, action) = remaining.remove(i);
        ids.remove(&key);
        ordered.push_back(action);
    }
    Ok(ordered)
}

#[derive(Default, Serialize, Deserialize, Clone, Debug)]
pub struct Scope {
    pub allowed: Option<Vec<String>>,
    pub denied: Vec<String>,
    #[serde(default)]
    pub allowed_commands: Option<Vec<String>>,
    // Some(empty) is a closed intersection, never an unrestricted grant.
    #[serde(default)]
    pub allowed_write_paths: Option<Vec<String>>,
    pub agent: String,
    #[serde(default)]
    pub parent_agent: String,
    #[serde(default)]
    pub memory_namespace: Option<String>,
    #[serde(default)]
    pub recall_requested: bool,
}
impl Scope {
    pub fn restrict(&mut self, v: &Value) -> Result<()> {
        if let Some(value) = v.get("memory_namespace") {
            let ns = value
                .as_str()
                .filter(|s| valid_key(s) && s.trim() == *s)
                .context("invalid memory namespace")?;
            ensure!(
                self.memory_namespace.as_deref().is_none_or(|s| s == ns),
                "memory namespace outside scope"
            );
            self.memory_namespace = Some(ns.to_owned());
        }
        if let Some(input) = v.get("allowed_write_paths") {
            let mut paths: Vec<String> = serde_json::from_value(input.clone())
                .context("expected allowed_write_paths array")?;
            ensure!(
                (1..=64).contains(&paths.len())
                    && paths.iter().collect::<HashSet<_>>().len() == paths.len(),
                "expected 1-64 distinct allowed_write_paths"
            );
            for path in &paths {
                clavis_local::Local::preflight("read_file", &json!({"path":path}))?;
                ensure!(
                    !path.chars().any(char::is_control)
                        && path
                            .split('/')
                            .all(|component| !matches!(component, "" | "." | "..")),
                    "use normalized relative allowed_write_paths"
                );
            }
            if let Some(old) = &self.allowed_write_paths {
                paths.retain(|path| old.contains(path));
            }
            self.allowed_write_paths = Some(paths);
        }
        if let Some(input) = v.get("allowed_commands") {
            let mut names: Vec<String> = serde_json::from_value(input.clone())?;
            ensure!(
                names.len() <= 64 && names.iter().all(|name| valid_key(name)),
                "invalid allowed_commands"
            );
            if let Some(old) = &self.allowed_commands {
                names.retain(|name| old.contains(name));
            }
            self.allowed_commands = Some(names);
        }
        for a in ["allowed_tools", "tool_allowlist"]
            .iter()
            .filter_map(|k| v.get(k))
        {
            let mut names: Vec<String> = serde_json::from_value(a.clone())?;
            if let Some(old) = &self.allowed {
                names.retain(|n| old.contains(n));
            }
            self.allowed = Some(names);
        }
        for d in ["disabled_tools", "denied_tools"]
            .iter()
            .filter_map(|k| v.get(k))
        {
            self.denied.extend(
                serde_json::from_value::<Vec<String>>(d.clone())?
                    .iter()
                    .map(|s| s.trim().to_owned()),
            );
        }
        if v["discussion_only"] == true {
            self.allowed = Some(vec![]);
        }
        Ok(())
    }
    pub fn permits(&self, tool: &str) -> bool {
        !self.denied.iter().any(|v| v == tool)
            && self
                .allowed
                .as_ref()
                .is_none_or(|a| a.iter().any(|v| v == tool))
    }
}
/// A bounded, text-only model result for a specific projected conversation.
/// This value can come only from the server, never a request or checkpoint.
pub(crate) struct PreparedReply {
    pub messages: Vec<Value>,
    pub content: String,
    pub expires: tokio::time::Instant,
}

#[derive(Default, Serialize, Deserialize)]
pub struct Work {
    #[serde(skip)]
    pub prepared_reply: Option<PreparedReply>,
    #[serde(skip)]
    pub(crate) memory_query: Option<(String, Vec<f32>)>,
    pub task: String,
    pub session: String,
    pub prompt: String,
    pub messages: Vec<Value>,
    pub actions: VecDeque<Action>,
    pub scope: Scope,
    pub use_model: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) durable: Option<crate::store::goals::Durable>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) summary: Option<crate::context::Summary>,
    pub rounds: u8,
    pub executed: usize,
    pub outputs: Vec<Value>,
    #[serde(default)]
    pub discovered: Vec<String>,
    /// Only the suspended front action can use these values. Old checkpoints
    /// have no stamp and will be presented for fresh approval.
    #[serde(default)]
    pub approval_revision: Option<String>,
    #[serde(default)]
    pub workflow: Option<crate::workflow::Workflow>,
}
impl Work {
    pub fn push_tool_calls(&mut self, msg: Value) -> Result<()> {
        let calls = msg["tool_calls"].as_array().context("invalid calls")?;
        ensure!(
            calls.len() + self.executed <= MAX_STEPS,
            "tool budget exceeded"
        );
        let mut seen: HashSet<String> = self
            .messages
            .iter()
            .filter_map(|m| m["tool_call_id"].as_str().map(str::to_owned))
            .collect();
        let mut proposed = VecDeque::new();
        for v in calls {
            let a = Action::from_model(v)?;
            ensure!(seen.insert(a.call_id.clone()), "duplicate call id");
            proposed.push_back(a);
        }
        self.actions.extend(proposed);
        self.messages.push(msg);
        Ok(())
    }
    pub fn result(&self, status: &str, reply: &str) -> Value {
        let mut v = json!({"ok":matches!(status,"succeeded"|"waiting_approval"|"paused"),"session_id":self.session,"task_id":self.task,"task_status":status,"status":status,"reply":reply});
        if let Some(flow) = &self.workflow {
            v["plan"] = flow.snapshot(&self.task);
        }
        if let Some(summary) = &self.summary {
            v["context_summary"] = summary.metrics();
        }
        if !self.outputs.is_empty() {
            v["output"] = self.outputs.last().cloned().unwrap_or_default();
        }
        if self.outputs.len() > 1 {
            v["outputs"] = json!(self.outputs);
        }
        if !self.scope.agent.is_empty() {
            v["agent_id"] = json!(self.scope.agent);
        }
        v
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn dag() {
        let mut p = json!({"steps":[{"id":"b","tool":"read","depends_on":["a"]},{"id":"a","tool":"write"}]});
        assert_eq!(plan(&p).unwrap()[0].name, "write");
        p["steps"][1]["depends_on"] = json!(["b"]);
        assert!(plan(&p).is_err());
        p["steps"][1]["depends_on"] = json!(["c"]);
        assert!(plan(&p).is_err());
    }
    #[test]
    fn invalid_plan_fields_and_ambiguous_aliases_fail_closed() {
        for bad in [
            json!({"tool":"a","expectd":{}}),
            json!({"tool":"a","name":"b"}),
            json!({"tool":"a","expect":{"/~bad":1}}),
            json!({"tool":"a","id":false}),
            json!({"tool":"a","id":" "}),
            json!({"tool":"a","params":{},"args":{}}),
        ] {
            assert!(plan(&json!({"steps":[bad]})).is_err());
        }
    }
    #[test]
    fn reject_replayed_proposals_before_any_step() {
        let action = json!({"name":"list_files","arguments":{}});
        let mut w = Work::default();
        w.messages
            .push(json!({"role":"tool","tool_call_id":"reused"}));
        let msg = json!({"tool_calls":[{"id":"new","function":action},{"id":"reused","function":{"name":"list_files","arguments":{}}}]});
        assert!(w.push_tool_calls(msg).is_err());
        assert!(w.actions.is_empty());
    }
    #[test]
    fn narrow() {
        let mut s = Scope::default();
        s.restrict(&json!({"allowed_tools":["x","y"]})).unwrap();
        s.restrict(&json!({"allowed_tools":["x","z"]})).unwrap();
        assert!(s.permits("x"));
        assert!(!s.permits("y") && !s.permits("z"));
    }
}
