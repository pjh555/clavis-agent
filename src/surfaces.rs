//! User-facing services. They submit actions to the same runtime as chat.
use crate::{
    api::{call, chat, limit},
    domain::*,
    runtime::App,
};
use anyhow::{Context, Result, bail, ensure};
use serde_json::{Value, json};

pub(crate) mod teams;
pub(crate) use teams::subagents;

pub async fn request(rt: &App, m: &str, path: &str, q: &Value, b: &Value) -> Result<Value> {
    let db = &rt.db;
    match (m, path) {
        ("POST", "/v1/actions/suggest")
        | ("POST", "/v1/intent/suggest")
        | ("GET", "/v1/activity/recommend") => crate::advice::recommend(rt, b),
        ("GET", "/v1/aif/utility") => Ok(json!({"ok":true,"weights":crate::advice::stats(rt)?})),
        ("GET", "/v1/aif/capability-semantics") => Ok(
            json!({"ok":true,"semantics":rt.catalog(&Scope::default())?,"learning":crate::advice::stats(rt)?}),
        ),
        ("GET", "/v1/aif/preferences") => {
            let r = rt.memory_request(
                "recall",
                &json!({"namespace":"preferences","limit":limit(q)}),
            )?;
            Ok(json!({"ok":true,"preferences":r["items"]}))
        }
        ("GET", "/v1/intent/verified-state") => {
            let task = text(q, "task_id");
            ensure!(valid_key(task), "task_id required");
            Ok(json!({"ok":true,"task_id":task,"operations":db.ops(task)?}))
        }
        ("POST", "/v1/document/annotate") => crate::advice::annotate(rt, b),
        ("POST", "/v1/document/annotations/clear") => {
            crate::advice::annotate(rt, &json!({"annotations":[]}))
        }
        ("GET", "/v1/document/annotations") => Ok(
            json!({"ok":true,"annotations":db.get("document","annotations")?.unwrap_or(json!([]))}),
        ),
        ("POST", "/v1/url/analyze") => {
            let (name, args) = ("read_url", json!({"url":b["url"]}));
            let mut req = b.clone();
            req["message"] = json!(format!(
                "Analyze the attached content. {}",
                text(b, "prompt")
            ));
            req.as_object_mut().unwrap().remove("attachments");
            narrow(&mut req, json!([name]))?;
            let mut w = rt.prepare(&req, Default::default())?;
            w.actions
                .push_back(Action::parse(&json!({"name":name,"arguments":args}))?);
            rt.start(w, None).await
        }
        ("GET", "/v1/interaction/snapshot")
        | ("GET", "/v1/loop/state")
        | ("GET", "/v1/companion/state") => db.snapshot(),
        ("GET", "/v1/interaction/replay") => {
            let turn = text(q, "turn_id").parse::<i64>().unwrap_or(0).max(0);
            let events = db.after(turn.saturating_sub(1))?;
            Ok(json!({"ok":true,"events":events,"turn_id":turn}))
        }
        ("GET", "/v1/aip/schema") => {
            Ok(json!({"ok":true,"version":2,"event":{"kind":"string","text":"string"}}))
        }
        ("POST", "/v1/aip/event")
        | ("POST", "/v1/interaction/event")
        | ("POST", "/v1/loop/event") => {
            let kind = text(b, "kind");
            ensure!(valid_key(kind), "event kind required");
            let seq = db.publish("host", &json!({"kind":kind,"data":b["payload"]}))?;
            Ok(json!({"ok":true,"generation":seq,"turn_id":seq}))
        }
        ("GET", "/v1/activity/summary")
        | ("GET", "/v1/companion/journal")
        | ("POST", "/v1/companion/sleep") => {
            let hours = text(q, "hours").parse::<i64>().unwrap_or(24).clamp(1, 8760);
            Ok(
                json!({"ok":true,"hours":hours,"summary":db.query("SELECT json_object('kind',kind,'count',count(*)) FROM events WHERE ts>=? GROUP BY kind",[now()-hours*3600])?}),
            )
        }
        ("GET", "/v1/activity/timeline") => Ok(
            json!({"ok":true,"events":db.query("SELECT json_object('kind',kind,'turn_id',seq,'ts',ts,'payload',json(body)) FROM events ORDER BY seq DESC LIMIT ?",[limit(q)])?}),
        ),
        ("POST", "/v1/activity/clear") => {
            let removed = db.exec("DELETE FROM events", [])?;
            db.publish("reset", &json!({}))?;
            Ok(json!({"ok":true,"removed":removed}))
        }
        ("POST", "/v1/knowledge/feedback")
        | ("POST", "/v1/companion/feedback")
        | ("POST", "/v1/proactive/feedback")
        | ("POST", "/v1/cognitive/feedback")
        | ("POST", "/v1/voice/playback/feedback") => {
            let seq = db.publish("feedback", &json!({"via":path,"data":b}))?;
            Ok(json!({"ok":true,"turn_id":seq}))
        }
        ("GET", "/v1/knowledge/search")
        | ("GET", "/v1/knowledge/profile")
        | ("GET", "/v1/aif/memory/recall") => rt.memory_request("recall", q),
        ("POST", "/v1/aif/memory/write") | ("POST", "/v1/knowledge/remember") => {
            rt.memory_request("write", b)
        }
        ("GET", "/v1/aif/memory/conflicts") => rt.memory_request("conflicts", q),
        ("GET", "/v1/aif/memory/export") => rt.memory_request("export", q),
        ("POST", "/v1/aif/memory/import") => rt.memory_request("import", b),
        ("POST", "/v1/aif/memory/expire") => rt.memory_request("expire", b),
        (
            "POST",
            "/v1/memory/recall"
            | "/v1/memory/write"
            | "/v1/memory/pin"
            | "/v1/memory/unpin"
            | "/v1/memory/forget"
            | "/v1/aif/memory/pin"
            | "/v1/aif/memory/unpin"
            | "/v1/aif/memory/forget",
        ) => rt.memory_request(path.rsplit('/').next().unwrap(), b),
        ("GET", "/v1/skills") | ("GET", "/v1/aif/skills") => {
            Ok(json!({"ok":true,"skills":rt.skill_catalog(limit(q))?}))
        }
        ("POST", "/v1/skills/create") | ("POST", "/v1/skills/set") => {
            let name = text(b, "name");
            let skill = if path.ends_with("/set") {
                let mut v = db.get("skill", name)?.context("skill not found")?;
                v["enabled"] = json!(b["enabled"] == true);
                v
            } else {
                ensure!(
                    !text(b, "content").is_empty() && text(b, "content").len() <= 32768,
                    "invalid skill"
                );
                json!({"name":name,"description":text(b,"description"),"content":text(b,"content"),"enabled":true})
            };
            db.put("skill", name, &skill)?;
            Ok(json!({"ok":true,"skills":rt.skill_catalog(100)?}))
        }
        ("GET", "/v1/agents") | ("GET", "/v1/agent-os/agents") => {
            let mut agents = db.list("agent", limit(q))?;
            agents.retain(|x| {
                text(x, "name")
                    .to_lowercase()
                    .contains(&text(q, "q").to_lowercase())
            });
            Ok(json!({"ok":true,"agents":agents}))
        }
        ("POST", "/v1/agent-os/agents") => {
            let key = id();
            mutate_agent(rt, &key, "create", b)
        }
        ("POST", "/v1/agent/subagents") => subagents(rt, b).await,
        ("POST", "/v1/translate")
        | ("POST", "/v1/text/analyze")
        | ("POST", "/v1/writing/assist")
        | ("POST", "/v1/files/analyze") => {
            let mut req = b.clone();
            let operation = match path {
                "/v1/translate" => format!(
                    "Translate into {}",
                    b["target"]
                        .as_str()
                        .or(b["target_language"].as_str())
                        .unwrap_or("Chinese")
                ),
                "/v1/writing/assist" => format!("Revise this text. {}", text(b, "instruction")),
                "/v1/files/analyze" => {
                    req["attachments"] = b["files"].clone();
                    format!("Analyze attachments. {}", text(b, "prompt"))
                }
                _ => format!("Analyze this text. {}", text(b, "prompt")),
            };
            req["message"] = json!(format!("{operation}\n{}", text(b, "text")));
            narrow(
                &mut req,
                if path == "/v1/files/analyze" {
                    json!(["read_attachment", "ocr_image"])
                } else {
                    json!([])
                },
            )?;
            let mut v = chat(rt, &req).await?;
            v["text"] = v["reply"].clone();
            Ok(v)
        }
        ("POST", "/v1/image/analyze") => {
            let mut req = b.clone();
            req["message"] = json!(format!(
                "Analyze the recognized text. {}",
                text(b, "prompt")
            ));
            narrow(&mut req, json!(["ocr_image"]))?;
            req["attachments"] = json!([b["path"]]);
            chat(rt, &req).await
        }
        ("GET", "/v1/office/status") => call(rt, b, &json!({"name":"office_get_status"})).await,
        ("POST", "/v1/nlsearch") => {
            call(
                rt,
                b,
                &json!({"name":"search_files","arguments":{"query":b["query"]}}),
            )
            .await
        }
        _ => agent_path(rt, m, path, b).await,
    }
}
/// Serialize from the initial read through the policy write. A concurrent
/// rename must never reinstate a tool that has just been revoked.
fn mutate_agent(rt: &App, key: &str, method: &str, b: &Value) -> Result<Value> {
    let _guard = rt.tools.policy_guard();
    let mut def = if method == "create" {
        b.clone()
    } else {
        let mut prior = rt.db.get("agent", key)?.context("agent not found")?;
        match method {
            "delete" => {
                return Ok(
                    json!({"ok":true,"deleted":rt.db.exec("DELETE FROM objects WHERE kind='agent' AND key=?",[key])?>0}),
                );
            }
            "patch" => {
                for (k, v) in b.as_object().context("agent object required")? {
                    prior[k] = v.clone();
                }
            }
            "enable" => prior["enabled"] = b["enabled"].clone(),
            _ => bail!("unsupported mutation"),
        }
        prior
    };
    ensure!(
        def.get("enabled").is_none_or(Value::is_boolean),
        "enabled must be boolean"
    );
    ensure!(
        !text(&def, "name").is_empty() && def.to_string().len() <= 32768,
        "invalid agent"
    );
    Scope::default().restrict(&def)?;
    def["id"] = json!(key);
    def["agent_id"] = json!(key);
    def["enabled"] = json!(def["enabled"] != false);
    rt.db.put("agent", key, &def)?;
    Ok(json!({"ok":true,"agent":def}))
}
async fn agent_path(rt: &App, m: &str, path: &str, b: &Value) -> Result<Value> {
    let path = path
        .strip_prefix("/v1/agent-os/agents/")
        .context("route not found")?;
    let (key, action) = path.split_once('/').unwrap_or((path, ""));
    match (m, action) {
        ("GET", "") => {
            Ok(json!({"ok":true,"agent":rt.db.get("agent", key)?.context("agent not found")?}))
        }
        ("PATCH", "") => mutate_agent(rt, key, "patch", b),
        ("DELETE", "") => mutate_agent(rt, key, "delete", b),
        ("POST", "enable") => mutate_agent(rt, key, "enable", b),
        ("POST", "chat") => {
            let mut req = b.clone();
            req["agent_id"] = json!(key);
            chat(rt, &req).await
        }
        _ => bail!("route not found"),
    }
}
fn narrow(req: &mut Value, tools: Value) -> Result<()> {
    let mut scope = Scope::default();
    scope.restrict(req)?;
    scope.restrict(&json!({"allowed_tools":tools}))?;
    req["allowed_tools"] = json!(scope.allowed);
    Ok(())
}
