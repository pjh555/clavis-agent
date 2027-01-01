#![doc = include_str!("../docs/tools.md")]
mod approvals;
mod native;
mod orchestrator;
mod schema;
mod search;
pub use native::{Invocation, NativeTool};
mod parallel;

pub(crate) use orchestrator::unverified;

use crate::{
    domain::{Action, Scope, Work, plan, valid_key},
    runtime::Runtime,
};
use anyhow::{Context, Result, ensure};
use approvals::Review;
use clavis_local::Local;
use clavis_model::Web;
use parallel::Resources;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    collections::HashMap,
    sync::{Mutex, MutexGuard},
};

#[derive(Clone, Copy, PartialEq, Eq)]
enum Backend {
    Local,
    Native(usize),
    Memory,
    Web,
}

#[derive(Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Risk {
    Read,
    Write,
}

// Only the per-tool argument schema is open-ended. Bad metadata fails at
// registration, before a tool can be advertised or acquire a default policy.
#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct ToolSpec {
    name: String,
    description: String,
    permission: String,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    permissions: Vec<String>,
    risk: Risk,
    parameters: Value,
}

struct RegisteredTool {
    backend: Backend,
    spec: ToolSpec,
}

#[derive(Default)]
pub(crate) struct ToolRouter {
    // Preserve registration order in model requests and the public catalog.
    entries: Vec<RegisteredTool>,
    by_name: HashMap<String, usize>,
    resources: Resources,
    native: Vec<native::Handler>,
    generation: String,
    workspace: (u64, u64),
    policy: Mutex<()>,
}

fn valid_name(name: &str) -> bool {
    name != "submit_plan"
        && (1..=64).contains(&name.len())
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_'))
}
impl ToolRouter {
    pub(crate) fn new(local: &Local, web: &Web, native: Vec<NativeTool>) -> Result<Self> {
        let mut router = Self {
            generation: crate::domain::id(),
            workspace: local.workspace_id()?,
            ..Default::default()
        };
        for (backend, specs) in [
            (Backend::Local, local.tools()),
            (Backend::Memory, memory_tools()),
            (Backend::Web, web.tools()),
        ] {
            for spec in specs {
                router.register(backend, spec)?;
            }
        }
        router.register(Backend::Memory, search::spec())?;
        for extension in native {
            let index = router.native.len();
            router.insert(Backend::Native(index), extension.spec)?;
            router.native.push(extension.handler);
        }
        Ok(router)
    }

    fn register(&mut self, backend: Backend, spec: Value) -> Result<()> {
        let spec: ToolSpec = serde_json::from_value(spec).context("invalid tool specification")?;
        self.insert(backend, spec)
    }
    fn insert(&mut self, backend: Backend, mut spec: ToolSpec) -> Result<()> {
        let name = &spec.name;
        let open =
            backend == Backend::Local && spec.permission == "mcp" && name.starts_with("mcp__");
        schema::check(&mut spec.parameters, open)
            .with_context(|| format!("invalid parameters for {name}"))?;
        ensure!(
            valid_name(name)
                && !spec.description.trim().is_empty()
                && self.entries.len() < 512
                && !self.by_name.contains_key(name)
                && valid_key(&spec.permission)
                && spec.permissions.iter().all(|p| valid_key(p))
                && spec.parameters["type"] == "object"
                && spec.parameters["properties"].is_object(),
            "invalid tool registry entry: {name}"
        );
        self.by_name.insert(name.clone(), self.entries.len());
        self.entries.push(RegisteredTool { backend, spec });
        Ok(())
    }

    fn lookup(&self, name: &str) -> Result<&RegisteredTool> {
        let index = self.by_name.get(name).context("unknown tool")?;
        Ok(&self.entries[*index])
    }

    fn route(&self, rt: &Runtime, w: &Work, a: &Action) -> Result<(&RegisteredTool, Review)> {
        let tool = self.lookup(&a.name)?;
        let review = tool.review(rt, w, a)?;
        schema::validate(&tool.spec.parameters, &a.args)?;
        if tool.backend == Backend::Local {
            Local::preflight(&a.name, &a.args)?;
            rt.local.validate_mcp_call(&a.name, &a.args)?;
        }
        Ok((tool, review))
    }

    // Policy edits and the final dispatch decision are linearized. Never
    // hold this lock across an await, user approval or an adapter call.
    pub(crate) fn policy_guard(&self) -> MutexGuard<'_, ()> {
        self.policy.lock().expect("tool policy lock poisoned")
    }
}

impl Runtime {
    pub(crate) fn skill_catalog(&self, limit: i64) -> Result<Vec<Value>> {
        if self.config["skills"]["enabled"] == false
            || self.config["permissions"]["skills"] == false
        {
            return Ok(vec![]);
        }
        let mut all = self.skills.list();
        if self.config["memory"]["enabled"] != false {
            for mut template in self.db.list("skill", limit)? {
                if template["enabled"] != true
                    || self.config["skills"]["disabled_names"]
                        .as_array()
                        .is_some_and(|v| v.contains(&template["name"]))
                    || all.iter().any(|entry| entry["name"] == template["name"])
                {
                    continue;
                }
                template["source"] = json!("database");
                all.push(template);
            }
        }
        all.truncate(limit.clamp(1, 1000) as usize);
        Ok(all)
    }
    pub(crate) fn skill_prompt(&self, w: &Work) -> Result<String> {
        let request = Action {
            name: "load_skill".into(),
            args: json!({"name":"catalog"}),
            ..Default::default()
        };
        let index = {
            let _policy = self.tools.policy_guard();
            if !matches!(self.tools.route(self, w, &request), Ok((_, Review::Allow))) {
                return Ok(String::new());
            }
            self.skills.snapshot()
        };
        index.prompt(&w.prompt)
    }
    pub(crate) fn catalog(&self, scope: &Scope) -> Result<Vec<Value>> {
        let mut entries = Vec::new();
        for tool in &self.tools.entries {
            if tool.visible(self, scope)? {
                let mut entry = serde_json::to_value(&tool.spec)?;
                if matches!(
                    tool.spec.name.as_str(),
                    "preview_patch_set" | "apply_patch_set"
                ) && let Some(paths) = &scope.allowed_write_paths
                {
                    entry["parameters"]["properties"]["edits"]["items"]["properties"]["path"]["enum"] =
                        json!(paths);
                }
                if tool.spec.name == "run_command"
                    && let Some(names) = &scope.allowed_commands
                {
                    let profiles = entry["parameters"]["properties"]["name"]["enum"]
                        .as_array_mut()
                        .context("missing command profiles")?;
                    profiles.retain(|profile| names.iter().any(|name| profile == name));
                    if profiles.is_empty() {
                        continue;
                    }
                }
                entries.push(entry);
            }
        }
        Ok(entries)
    }

    // A named check remains a serial, approval-required command. Only a
    // trusted host can declare it repeatable after an unsuccessful exit.
    pub(crate) fn is_check(&self, a: &Action) -> bool {
        a.name == "run_command" && self.local.check_only(crate::domain::text(&a.args, "name"))
    }
    pub(crate) fn is_write(&self, a: &Action) -> Result<bool> {
        Ok(self.tools.lookup(&a.name)?.spec.risk == Risk::Write)
    }

    pub(crate) fn can_run_now(&self, w: &Work, a: &Action) -> Result<bool> {
        Ok(self.tools.route(self, w, a)?.1 == Review::Allow)
    }
    pub(crate) fn parallel_safe(&self, w: &Work, a: &Action) -> Result<bool> {
        let (tool, review) = self.tools.route(self, w, a)?;
        Ok(review == Review::Allow
            && tool.spec.risk == Risk::Read
            && matches!(
                tool.backend,
                Backend::Local | Backend::Memory | Backend::Native(_)
            ))
    }

    pub(crate) fn checked(&self, w: &Work, a: &Action) -> Result<()> {
        self.tools.route(self, w, a).map(|_| ())
    }

    pub(crate) fn simulate(&self, b: &Value) -> Result<Value> {
        let w = Work {
            scope: self.request_scope(b)?,
            ..Default::default()
        };
        let mut order = vec![];
        for a in plan(&b["plan"])? {
            let (tool, review) = self.tools.route(self, &w, &a)?;
            order.push(json!({"name":a.name,"risk":tool.spec.risk,"approval_required":review != Review::Allow}));
        }
        Ok(json!({"ok":true,"steps":order}))
    }
}

fn memory_tools() -> Vec<Value> {
    vec![
        json!({"name":"recall_memory","permission":"memory","risk":"read","description":"Rank stored facts for the current agent and namespace. Use short keywords. Omit namespace to use the active scope.","parameters":{"type":"object","properties":{"query":{"type":"string"},"namespace":{"type":"string","maxLength":128}},"required":["query"]}}),
        json!({"name":"remember","permission":"memory","risk":"write","description":"Remember a non-sensitive fact only on explicit user request. Omit namespace to use the active scope.","parameters":{"type":"object","properties":{"key":{"type":"string","minLength":1,"maxLength":128},"value":{"type":"string","minLength":1,"maxLength":32768},"namespace":{"type":"string","maxLength":128},"ttl_days":{"type":"number","minimum":0,"maximum":36500}},"required":["key","value"]}}),
        json!({"name":"search_skills","permission":"skills","risk":"read","description":"Search enabled implicit file skills by name or description beyond the prompt catalog. Use load_skill with the returned generation. Use next_after as after to paginate.",
        "parameters":{"type":"object","additionalProperties":false,"properties":{"query":{"type":"string","minLength":1,"maxLength":128},"after":{"type":"string"},"expected_generation":{"type":"string"}},"required":["query"]}}),
        json!({"name":"list_skill_resources","permission":"skills","risk":"read",
            "description":"List one enabled skill directory without reading contents. Directory defaults to references. Also accepts assets, scripts and subdirectories. Pass next_after as after for the next page.",
            "parameters":{"type":"object","properties":{
                "expected_generation":{"type":"string"},"name":{"type":"string"},
                "directory":{"type":"string","maxLength":1024},"after":{"type":"string","maxLength":255},
                "limit":{"type":"integer","minimum":1,"maximum":32}},"required":["name"]}}),
        json!({"name":"read_skill_resource","permission":"skills","risk":"read","description":"Read a text resource relative to an enabled skill directory. Never executes code.","parameters":{"type":"object","properties":{"expected_generation":{"type":"string"},"name":{"type":"string"},"path":{"type":"string"}},"required":["name","path"]}}),
        json!({"name":"load_skill","permission":"skills","risk":"read","description":"Load enabled instructions by name","parameters":{"type":"object","properties":{"expected_generation":{"type":"string"},"name":{"type":"string"}},"required":["name"]}}),
    ]
}

#[cfg(test)]
mod tests;
