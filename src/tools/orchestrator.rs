//! Reserve output capacity before taking resource locks. Recheck live policy
//! after both waits and journal the operation before the first side effect.
use super::{Backend, RegisteredTool, Risk, approvals::Review, parallel::ResourceGuard};
use crate::{
    domain::{Action, Work, text},
    protocol::{Feed, Progress, ToolItem, emit},
    runtime::Runtime,
};
use anyhow::{Context, Result, bail, ensure};
use serde_json::Value;
use std::time::Duration;
use tokio::time::timeout;

pub(crate) fn unverified(value: &Value) -> bool {
    match value.get("verified") {
        None | Some(Value::Bool(true)) => false,
        Some(_) => true,
    }
}

impl Runtime {
    pub(crate) async fn suspend_action(&self, w: &mut Work, a: &Action) -> Result<String> {
        let _lock = self.tools.policy_guard();
        let (tool, _) = self.tools.route(self, w, a)?;
        w.approval_revision = Some(tool.revision(self)?);
        self.db.suspend(w)
    }

    /// None suspends this exact action; the caller owns the checkpoint and
    /// must consume a user approval at most once.
    pub(crate) async fn dispatch_tool(
        &self,
        w: &Work,
        a: &Action,
        approved: bool,
        feed: &Feed,
    ) -> Result<Option<Value>> {
        // A one-shot approval may have to wait for a busy resource. A
        // later revoke invalidates it even if the mode is still ask_first_time.

        let (tool, initial) = self.tools.route(self, w, a)?;
        if !approved && initial != Review::Allow {
            return Ok(None);
        }
        // Expose a cancellable ID before either wait. Only admitted calls
        // belong in the operation journal and the start/result stream.
        let op = crate::domain::id();
        let item = ToolItem::new(&w.task, &op, a);
        let running = self.threads.register_tool(w, &item);
        let (start, resources) = tokio::select! {
            biased;
            _ = running.stop.cancelled() => bail!("tool cancelled"),
            ready = async {
                let start = match feed {
                    Some(tx) => Some(tx.reserve().await.context("client disconnected")?),
                    None => None,
                };
                Ok::<_, anyhow::Error>((start, self.tools.resources.acquire(tool).await))
            } => ready?,
        };
        let skills = {
            let _lock = self.tools.policy_guard();
            ensure!(
                !feed.as_ref().is_some_and(|tx| tx.is_closed()),
                "client disconnected"
            );
            let review = tool.review(self, w, a)?;
            // A resumed action must still match its original target even if
            // another grant has made newly submitted actions automatic.
            if approved {
                if w.approval_revision.as_ref() != Some(&tool.revision(self)?) {
                    return Ok(None);
                }
            } else if review != Review::Allow {
                return Ok(None);
            }
            ensure!(!running.stop.is_cancelled(), "tool cancelled");
            self.db.dispatch(&w.task, &a.name, &op)?;
            if approved && initial == Review::AskFirst && review == Review::AskFirst {
                tool.remember_approval(self)?;
            }
            // Pin the exact package generation authorized at admission. A
            // concurrent refresh may publish before the file read begins.
            (tool.spec.permission == "skills").then(|| self.skills.snapshot())
        };
        if let Some(permit) = start {
            permit.send(Progress::ToolStarted(item.clone()));
        }
        // Give the validated command profile time to terminate and reap its children.
        let timeout_secs = if self.is_check(a) {
            self.config["execution"]["commands"][text(&a.args, "name")]["timeout_secs"]
                .as_u64()
                .unwrap_or(0)
                .max(40)
                + 5
        } else {
            45
        };
        let outcome = tokio::select! {
            biased;
            _ = running.stop.cancelled()=>None,
            r=timeout(Duration::from_secs(timeout_secs),
                tool.invoke(self,w,a,&op,resources.clone(),skills.as_deref()))=>Some(r)
        };
        drop(running);
        let cancelled = outcome.is_none();
        let mut result = outcome
            .context("tool cancelled")
            .and_then(|r| r.context("tool timeout, check current state before retrying"))
            .and_then(|v| v);
        let state = match &result {
            Ok(v) if a.name == "apply_patch_set" && v["status"] == "uncertain" => "unknown",
            Ok(v) if v["ok"] != false => {
                if unverified(v) || !crate::workflow::passed(a, v) {
                    "unverified"
                } else {
                    "succeeded"
                }
            }
            _ if tool.spec.risk == Risk::Write => "unknown",
            _ if cancelled => "cancelled",
            _ => "failed",
        };
        // Versions are internal evidence. Keep the public tool output stable.
        let evidence = match &mut result {
            Ok(v)
                if a.name == "preview_patch_set"
                    && state == "succeeded"
                    && w.scope.allowed_write_paths.is_some() =>
            {
                Some(serde_json::json!({"base":v["base"]}))
            }
            Ok(v) if a.name == "apply_patch_set" && v["versions"].is_object() => {
                ensure!(approved, "an editor must have a fresh approval");
                let versions = v.as_object_mut().unwrap().remove("versions").unwrap();
                Some(
                    serde_json::json!({"files":v["files"],"versions":versions,"edits":a.args["edits"]}),
                )
            }
            Ok(v)
                if a.name == "read_file"
                    && v["truncated"] == false
                    && state == "succeeded"
                    && w.scope.allowed_write_paths.is_some() =>
            {
                Some(serde_json::json!({"read":v["path"]}))
            }
            _ => None,
        };
        if let Some(body) = evidence {
            self.db.record_team_tool(&op, state, &body)?;
        } else {
            self.db.record(&op, state)?;
        }
        drop(resources);
        emit(feed, Progress::ToolFinished(item, state)).await?;
        let value = result?;
        ensure!(
            matches!(state, "succeeded" | "unverified"),
            "tool reported failure"
        );
        Ok(Some(value))
    }
}

impl RegisteredTool {
    async fn invoke(
        &self,
        rt: &Runtime,
        w: &Work,
        a: &Action,
        op: &str,
        guard: ResourceGuard,
        skills: Option<&crate::skills::Snapshot>,
    ) -> Result<Value> {
        let name = self.spec.name.as_str();
        let args = &a.args;
        if let Some(snapshot) = skills
            && let Some(expected) = args.get("expected_generation")
        {
            snapshot.check_generation(expected)?;
        }
        match self.backend {
            Backend::Local => {
                if matches!(name, "preview_patch_set" | "apply_patch_set")
                    && let Some(trail) = rt.db.team_edits(&w.task)?
                {
                    trail.permit(args)?;
                    return rt
                        .local
                        .reviewed_patch(args, name == "apply_patch_set", trail.versions, guard)
                        .await;
                }
                rt.local
                    .call_with_guard(&w.session, name, args.clone(), guard)
                    .await
            }
            Backend::Native(index) => {
                let invocation = super::Invocation {
                    session_id: w.session.clone(),
                    task_id: w.task.clone(),
                    call_id: a.call_id.clone(),
                    operation_id: op.to_owned(),
                    arguments: args.clone(),
                };
                rt.tools.native[index].call(invocation).await
            }
            Backend::Web => rt.web.call(name, args).await,
            Backend::Memory => match name {
                "search_tools" => rt.search_tools(w, args),
                "remember" | "recall_memory" => rt.memory_tool(w, a),
                "load_skill" => {
                    let key = text(args, "name");
                    if let Some(loaded) = skills.context("missing skill snapshot")?.load(key)? {
                        return Ok(loaded);
                    }
                    ensure!(
                        args.get("expected_generation").is_none()
                            && rt.config["memory"]["enabled"] != false,
                        "skill missing or disabled"
                    );
                    rt.db
                        .get("skill", key)?
                        .filter(|v| v["enabled"] == true)
                        .context("skill missing or disabled")
                }
                "search_skills" => skills.context("missing skill snapshot")?.search(args),
                "list_skill_resources" => skills.context("missing skill snapshot")?.resources(args),
                "read_skill_resource" => skills
                    .context("missing skill snapshot")?
                    .resource(text(args, "name"), text(args, "path")),
                _ => bail!("unknown tool"),
            },
        }
    }
}
