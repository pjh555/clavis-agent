//! The registry owns hard requirements. Reusable grants only affect the
//! discretionary policy and cannot rescue a disabled, denied or hidden tool.
use super::{Backend, RegisteredTool, Risk};
use crate::{
    domain::{Action, Scope, Work, id, text},
    runtime::Runtime,
};
use anyhow::{Context, Result, bail, ensure};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

#[derive(Clone, Copy, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Mode {
    AlwaysAllow,
    AskFirstTime,
    AskEveryTime,
    Deny,
}

#[derive(Serialize, Deserialize)]
struct Permission {
    tool: String,
    mode: Mode,
    #[serde(default)]
    granted: bool,
    #[serde(default)]
    revision: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    workspace: Option<(u64, u64)>,
}

impl Permission {
    fn public(mut self) -> Result<Value> {
        self.workspace = None;
        Ok(serde_json::to_value(self)?)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum Review {
    Allow,
    AskFirst,
    AskEvery,
}

impl RegisteredTool {
    fn workspace(&self, rt: &Runtime) -> Option<(u64, u64)> {
        (self.backend == Backend::Local && self.spec.permission != "mcp")
            .then_some(rt.tools.workspace)
    }

    fn enabled(&self, config: &Value) -> bool {
        let flag = |key: &str| match (self.backend, key) {
            (Backend::Memory, "catalog") => config["permissions"]["catalog"] != false,
            (Backend::Memory, "skills") => {
                config["skills"]["enabled"] != false && config["permissions"]["skills"] != false
            }
            (Backend::Memory, _) => {
                config["memory"]["enabled"] != false && config["permissions"]["memory"] != false
            }
            (Backend::Local, "mcp") => config["mcp"]["enabled"] == true,
            _ => config["permissions"][key] == true,
        };
        flag(&self.spec.permission) && self.spec.permissions.iter().all(|key| flag(key))
    }

    fn permission(&self, rt: &Runtime) -> Result<Permission> {
        let name = &self.spec.name;
        let mode = match rt.db.get("permission", name)? {
            Some(raw) => match serde_json::from_value::<Permission>(raw) {
                Ok(mut p) if &p.tool == name => {
                    // Legacy grants lack a workspace binding and need fresh consent.
                    p.granted &= p.workspace == self.workspace(rt);
                    if self.spec.permission == "skills" {
                        p.granted &= p
                            .revision
                            .starts_with(&format!("{}:", rt.skills.generation()));
                    }
                    return Ok(p);
                }
                _ => Mode::Deny,
            },
            None if self.spec.risk == Risk::Read => Mode::AlwaysAllow,
            None => Mode::AskEveryTime,
        };
        Ok(Permission {
            tool: name.clone(),
            mode,
            granted: false,
            revision: String::new(),
            workspace: None,
        })
    }

    fn fresh_revision(&self, rt: &Runtime) -> String {
        if self.spec.permission == "skills" {
            format!("{}:{}", rt.skills.generation(), id())
        } else {
            id()
        }
    }

    pub(super) fn revision(&self, rt: &Runtime) -> Result<String> {
        let stamp = self.permission(rt)?.revision;
        // Earlier approval checkpoints had no memory owner or namespace binding.
        if self.backend == Backend::Memory && self.spec.permission == "memory" {
            return Ok(format!("scoped-memory:{stamp}"));
        }
        if self.spec.permission == "skills" {
            return Ok(format!(
                "{}:{}:{stamp}",
                rt.tools.generation,
                rt.skills.generation()
            ));
        }
        if self.spec.permission == "commands" {
            return Ok(format!("{}:{stamp}", rt.tools.generation));
        }
        if let Some((dev, ino)) = self.workspace(rt) {
            return Ok(format!("workspace:{dev}:{ino}:{stamp}"));
        }
        // Replacing an executable, gateway or native handler invalidates outstanding grants.
        if matches!(self.backend, Backend::Native(_) | Backend::Web)
            || self.spec.permission == "mcp"
        {
            return Ok(format!("{}:{stamp}", rt.tools.generation));
        }
        Ok(stamp)
    }

    fn access(&self, rt: &Runtime, scope: &Scope) -> Result<Option<Permission>> {
        if !self.enabled(&rt.config) || !scope.permits(&self.spec.name) {
            return Ok(None);
        }
        if let Some(paths) = &scope.allowed_write_paths {
            // A named write capability is intentionally narrower than the
            // unrestricted write tool set, even for a previously granted tool.
            match self.spec.name.as_str() {
                "apply_patch_set" | "preview_patch_set" if paths.is_empty() => return Ok(None),
                "apply_patch_set" | "preview_patch_set" => (),
                "run_command" => return Ok(None),
                _ if self.spec.risk == Risk::Write => return Ok(None),
                _ => (),
            }
        }
        let p = self.permission(rt)?;
        Ok((p.mode != Mode::Deny).then_some(p))
    }

    pub(super) fn visible(&self, rt: &Runtime, scope: &Scope) -> Result<bool> {
        Ok(self.access(rt, scope)?.is_some())
    }

    pub(super) fn review(&self, rt: &Runtime, w: &Work, a: &Action) -> Result<Review> {
        let scope = rt.scope(w)?;
        if self.backend == Backend::Memory && self.spec.permission == "memory" {
            crate::memory::tool_namespace(&scope, &a.args)?;
        }
        if matches!(
            self.spec.name.as_str(),
            "preview_patch_set" | "apply_patch_set"
        ) && let Some(paths) = &scope.allowed_write_paths
        {
            let edits = a.args["edits"].as_array().context("patch edits required")?;
            ensure!(
                !edits.is_empty()
                    && edits
                        .iter()
                        .all(|edit| paths.iter().any(|p| edit["path"] == *p)),
                "patch target outside scope"
            );
        }
        if self.spec.name == "run_command"
            && let Some(names) = &scope.allowed_commands
        {
            ensure!(
                names.iter().any(|name| a.args["name"] == *name),
                "command profile outside scope"
            );
        }
        let p = self
            .access(rt, &scope)?
            .with_context(|| format!("tool disabled or outside scope: {}", a.name))?;
        // Listing MCP tools also starts a configured process.
        if matches!(
            self.spec.name.as_str(),
            "apply_patch" | "apply_patch_set" | "run_command"
        ) || self.backend == Backend::Web
            || self.spec.permission == "mcp"
            || (w.use_model && self.backend == Backend::Memory && self.spec.risk == Risk::Write)
            || (matches!(self.backend, Backend::Native(_)) && self.spec.risk == Risk::Write)
        {
            return Ok(Review::AskEvery);
        }
        match p.mode {
            Mode::AlwaysAllow => Ok(Review::Allow),
            Mode::AskFirstTime if p.granted => Ok(Review::Allow),
            Mode::AskFirstTime => Ok(Review::AskFirst),
            Mode::AskEveryTime => Ok(Review::AskEvery),
            Mode::Deny => bail!("tool denied"),
        }
    }

    /// Called only from final admission under the same lock as set_permission.
    pub(super) fn remember_approval(&self, rt: &Runtime) -> Result<()> {
        let permission = Permission {
            tool: self.spec.name.clone(),
            mode: Mode::AskFirstTime,
            granted: true,
            revision: self.fresh_revision(rt),
            workspace: self.workspace(rt),
        };
        rt.db.put(
            "permission",
            &self.spec.name,
            &serde_json::to_value(permission)?,
        )
    }
}

impl Runtime {
    pub(crate) fn set_permission(&self, b: &Value) -> Result<Value> {
        let name = text(b, "tool");
        let _lock = self.tools.policy_guard();
        let tool = self.tools.lookup(name)?;
        let mut p = tool.permission(self)?;
        match text(b, "action") {
            "grant" => p.granted = true,
            "revoke" => p.granted = false,
            "" | "set" => {
                p.mode = serde_json::from_value(json!(text(b, "mode"))).context("unknown mode")?;
                p.granted = false;
            }
            _ => bail!("unknown permission action"),
        }
        p.revision = tool.fresh_revision(self);
        p.workspace = if p.granted {
            tool.workspace(self)
        } else {
            None
        };
        self.db
            .put("permission", name, &serde_json::to_value(&p)?)?;
        Ok(json!({"ok":true, "permission":p.public()?}))
    }

    pub(crate) fn permissions(&self) -> Result<Vec<Value>> {
        self.tools
            .entries
            .iter()
            .map(|t| {
                let mut p = t.permission(self)?.public()?;
                p["enabled"] = json!(t.enabled(&self.config));
                Ok(p)
            })
            .collect()
    }

    pub(crate) fn scope(&self, w: &Work) -> Result<Scope> {
        let mut scope = w.scope.clone();
        if !scope.parent_agent.is_empty() {
            let parent = self
                .db
                .get("agent", &scope.parent_agent)?
                .context("parent agent not found")?;
            ensure!(parent["enabled"] != false, "parent agent disabled");
            scope.restrict(&parent)?;
        }
        if !scope.agent.is_empty() {
            let def = self
                .db
                .get("agent", &scope.agent)?
                .context("agent not found")?;
            ensure!(def["enabled"] != false, "agent disabled");
            scope.restrict(&def)?;
        }
        Ok(scope)
    }

    pub(crate) fn request_scope(&self, b: &Value) -> Result<Scope> {
        let mut w = Work::default();
        w.scope.restrict(b)?;
        w.scope.restrict(&b["options"])?;
        w.scope.recall_requested = w.scope.memory_namespace.is_some();
        w.scope.agent = text(b, "agent_id").to_owned();
        let mut scope = self.scope(&w)?;
        // Bind even an implicit default before storing any approval checkpoint.
        // A later agent policy can revoke access but cannot redirect the call.
        if scope.permits("remember") || scope.permits("recall_memory") {
            scope
                .memory_namespace
                .get_or_insert_with(|| "knowledge".to_owned());
        }
        Ok(scope)
    }
}
