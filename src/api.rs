use crate::{domain::*, planner::direct_action, realtime, runtime::App, surfaces};
use anyhow::{Context, Result, ensure};
use axum::{
    Json, Router,
    body::Bytes,
    extract::{DefaultBodyLimit, Query, Request, State},
    http::{HeaderMap, Method, StatusCode, Uri},
    middleware::{self, Next},
    response::{
        IntoResponse, Response, Sse,
        sse::{Event, KeepAlive},
    },
    routing::{get, post},
};
use serde_json::{Value, json};
use std::{convert::Infallible, sync::Arc, time::Duration};
use subtle::ConstantTimeEq;
use tokio::sync::mpsc;

mod repo;

pub fn router(rt: App, auth: String, ws_only: bool) -> Router {
    let mut api = Router::new().route("/v1/realtime", get(realtime::upgrade));
    if !ws_only {
        api = api
            .route(
                "/health",
                get(|| async { Json(json!({"ok":true,"status":"ok"})) }),
            )
            .route("/v1/harness/worktree", get(repo::upgrade))
            .route("/v1/app-server", get(crate::app_server::upgrade))
            .route("/v1/chat/stream", post(stream))
            .route("/v1/interaction/stream", get(events))
            .route("/v1/interaction/wait", get(wait))
            .fallback(dispatch);
    }
    api.layer(DefaultBodyLimit::max(1024 * 1024))
        .layer(middleware::from_fn_with_state(Arc::new(auth), authorize))
        .with_state(rt)
}
async fn authorize(State(auth): State<Arc<String>>, req: Request, next: Next) -> Response {
    let h = req.headers();
    if h.contains_key("origin") {
        return fail(403, "browser origins disabled");
    }
    if req.uri().path() != "/health" {
        let key = h
            .get("x-clavis-token")
            .and_then(|x| x.to_str().ok())
            .or_else(|| {
                h.get("authorization")
                    .and_then(|x| x.to_str().ok())?
                    .strip_prefix("Bearer ")
            })
            .unwrap_or("");
        if !bool::from(auth.as_bytes().ct_eq(key.as_bytes())) {
            return fail(401, "token required");
        }
    }
    let mut response = next.run(req).await;
    let headers = response.headers_mut();
    headers.insert("cache-control", "no-store".parse().unwrap());
    headers.insert("x-request-id", id().parse().unwrap());
    headers.insert("x-clavis-api-version", "1".parse().unwrap());
    response
}
fn fail(code: u16, msg: &str) -> Response {
    (
        StatusCode::from_u16(code).unwrap(),
        Json(json!({"ok":false,"error":msg,"status":"invalid_request","acted":false})),
    )
        .into_response()
}
fn event(kind: &str, v: &Value) -> Result<Event, Infallible> {
    Ok(Event::default().event(kind).data(v.to_string()))
}
async fn stream(State(app): State<App>, Json(b): Json<Value>) -> Response {
    let w = match app.prepare(&b, Default::default()) {
        Ok(w) => w,
        Err(e) => return fail(400, &e.to_string()),
    };
    let stream = async_stream::stream! {
        let (tx,mut rx)=mpsc::channel(32);
        let runner=app.start(w,Some(tx));
        tokio::pin!(runner);
        let result=loop{
            tokio::select!{
                Some(progress)=rx.recv()=>{
                    let mut v=progress.legacy();
                    if v["type"]=="response.delta"{v["type"]=json!("delta");}
                    yield event(text(&v,"type"),&v);
                },
                r=&mut runner=>break r,
            }
        };
        while let Ok(progress)=rx.try_recv(){
            let mut v=progress.legacy();
            if v["type"]=="response.delta"{v["type"]=json!("delta");}
            yield event(text(&v,"type"),&v);
        }
        match result{
            Ok(v) if v["ok"]==true=>yield event("done",&json!({"type":"done","result":v})),
            Ok(v)=>yield event("error",&json!({"type":"error","error":v["error"],"task_id":v["task_id"]})),
            Err(e)=>yield event("error",&json!({"type":"error","error":e.to_string()}))
        }
    };
    Sse::new(stream)
        .keep_alive(KeepAlive::default())
        .into_response()
}
async fn events(State(app): State<App>, Query(q): Query<Value>, headers: HeaderMap) -> Response {
    let raw = headers
        .get("last-event-id")
        .and_then(|v| v.to_str().ok())
        .unwrap_or_else(|| text(&q, "cursor"));
    let mut cursor = raw.parse::<i64>().unwrap_or(-1);
    let mut reset = !raw.is_empty();
    let stream = async_stream::stream! {
        let mut updates=app.db.changes.subscribe();
        loop{
            let end=*updates.borrow_and_update();
            if cursor<0||cursor>end||cursor<end-1024{
                let Ok(data)=app.db.snapshot()else{break};
                cursor=data["cursor"].as_i64().unwrap_or_default();
                let snap=json!({"version":1,"type":"snapshot","data":data,"cursor":cursor,"reset":reset});
                yield Ok::<_,Infallible>(Event::default().id(cursor.to_string()).data(snap.to_string()));
                reset=true;
            }
            let Ok(batch)=app.db.after(cursor)else{break};
            if !batch.is_empty(){
                for mut item in batch{
                    let seq=item["seq"].as_i64().unwrap();
                    if seq!=cursor+1{cursor = -1;reset=true;break;}
                    item["version"]=json!(1);
                    cursor=seq;
                    yield Ok(Event::default().id(cursor.to_string()).data(item.to_string()));
                }
                continue;
            }
            tokio::select!{_=app.shutdown.cancelled()=>break,_=updates.changed()=>()}
        }
    };
    Sse::new(stream)
        .keep_alive(KeepAlive::default())
        .into_response()
}
async fn wait(State(rt): State<App>, Query(q): Query<Value>) -> Response {
    let mut updates = rt.db.changes.subscribe();
    let since = text(&q, "cursor")
        .parse()
        .or_else(|_| text(&q, "since").parse())
        .unwrap_or(0i64);
    if *updates.borrow_and_update() == since {
        tokio::select! {_=rt.shutdown.cancelled()=>return fail(503,"stopping"),_=tokio::time::timeout(Duration::from_secs(15),updates.changed())=>()}
    }
    match rt.db.snapshot() {
        Ok(v) => Json(v).into_response(),
        Err(_) => fail(500, "snapshot unavailable"),
    }
}
async fn dispatch(
    State(rt): State<App>,
    method: Method,
    uri: Uri,
    Query(q): Query<Value>,
    raw: Bytes,
) -> Response {
    let b = if raw.is_empty() {
        json!({})
    } else {
        match serde_json::from_slice::<Value>(&raw) {
            Ok(v) if v.is_object() => v,
            _ => return fail(400, "JSON object required"),
        }
    };
    match request(&rt, method.as_str(), uri.path(), &q, &b).await {
        Ok(v) => {
            let status = match text(&v, "status") {
                "context_changed" | "needs_verification" => 409,
                "failed" => 502,
                "accepted" => 202,
                _ => 200,
            };
            (StatusCode::from_u16(status).unwrap(), Json(v)).into_response()
        }
        Err(e) => {
            let msg = e.to_string();
            let code = if msg.ends_with("not found") {
                404
            } else if msg.contains("disabled") || msg.contains("outside scope") {
                403
            } else if msg.contains("busy") || msg.contains("approval not available") {
                409
            } else {
                400
            };
            fail(code, &msg)
        }
    }
}
pub fn limit(q: &Value) -> i64 {
    text(q, "limit").parse::<i64>().unwrap_or(50).clamp(1, 1000)
}
pub async fn call(rt: &App, b: &Value, action: &Value) -> Result<Value> {
    let w = rt.prepare(b, [Action::parse(action)?].into())?;
    rt.start(w, None).await
}
pub async fn chat(rt: &App, b: &Value) -> Result<Value> {
    let w = rt.prepare(b, Default::default())?;
    rt.start(w, None).await
}
async fn request(rt: &App, m: &str, path: &str, q: &Value, b: &Value) -> Result<Value> {
    let db = &rt.db;
    match (m, path) {
        ("GET", "/v1/health") | ("GET", "/v1/aif/status") => Ok(
            json!({"ok":true,"version":env!("CARGO_PKG_VERSION"),"models":rt.models.status(),"voice":rt.voice.state(),"realtime":rt.config["realtime"]["enabled"]==true}),
        ),
        ("GET", "/v1/config") => Ok(
            json!({"ok":true,"models":rt.models.status(),"permissions":rt.permissions()?,"voice":rt.voice.state()["state"],"realtime":{"enabled":rt.config["realtime"]["enabled"]==true}}),
        ),
        ("POST", "/v1/deepseek/search") => {
            let limit = b["limit"]
                .as_u64()
                .or_else(|| b["count"].as_u64())
                .unwrap_or(5);
            call(
                rt,
                b,
                &json!({"name":"web_search","arguments":{"query":b["query"],"limit":limit}}),
            )
            .await
        }
        ("POST", "/v1/deepseek/fetch") => {
            call(
                rt,
                b,
                &json!({"name":"read_url","arguments":{"url":b["url"]}}),
            )
            .await
        }
        ("POST", "/v1/chat") => chat(rt, b).await,
        ("POST", "/v1/intent/act") => {
            let msg = text(b, "message");
            ensure!(!msg.is_empty(), "empty message");
            let Some(a) = direct_action(msg) else {
                return Ok(json!({"ok":true,"acted":false}));
            };
            let mut v = call(rt, b, &a).await?;
            v["acted"] = json!(v["status"] == "succeeded");
            Ok(v)
        }
        ("GET", "/v1/aif/capabilities") => {
            let specs = rt.catalog(&Scope::default())?;
            Ok(
                json!({"ok":true,"names":specs.iter().map(|s|text(s,"name")).collect::<Vec<_>>(),"tools":specs}),
            )
        }
        ("GET", "/v1/aif/tool-permissions") => {
            Ok(json!({"ok":true,"permissions":rt.permissions()?}))
        }
        ("POST", "/v1/aif/tool-permissions") => rt.set_permission(b),
        ("POST", "/v1/tools/call") => call(rt, b, b).await,
        ("POST", "/v1/memory/index") => crate::memory::vector_memory(rt, "index", b).await,
        ("POST", "/v1/memory/vector") => crate::memory::vector_memory(rt, "vector", b).await,
        ("POST", "/v1/memory/unindex") => rt.memory_request("unindex", b),
        ("POST", "/v1/memory/semantic") => crate::memory::semantic_memory(rt, b).await,
        ("POST", "/v1/skills/refresh") => {
            ensure!(
                b.as_object().is_some_and(|fields| fields.is_empty()),
                "no skill root overrides"
            );
            rt.refresh_skills().await
        }
        ("GET", "/v1/mcp/sessions") => Ok(rt.local.mcp_sessions()),
        ("POST", "/v1/mcp/disconnect") => rt.local.mcp_disconnect(b),
        ("GET", "/v1/mcp") => Ok(json!({"ok":true,"servers":rt.local.mcp_status()})),
        ("GET" | "POST", "/v1/mcp/tools") => Ok(
            json!({"ok":true,"tools":rt.catalog(&Scope::default())?.into_iter().filter(|s|s["permission"]=="mcp").collect::<Vec<_>>()}),
        ),
        ("POST", "/v1/mcp/call") => {
            ensure!(text(b, "name").starts_with("mcp_"), "MCP tool required");
            call(rt, b, b).await
        }
        ("GET", "/v1/aif/tasks") => {
            Ok(json!({"ok":true,"tasks":db.tasks(text(q,"session_id"),"")?}))
        }
        ("GET", "/v1/aif/execution-runs") => {
            Ok(json!({"ok":true,"runs":db.tasks("",text(q,"task_id"))?}))
        }
        ("GET", "/v1/aif/operations") | ("GET", "/v1/aif/logs") => {
            Ok(json!({"ok":true,"operations":db.ops(text(q,"task_id"))?}))
        }
        ("GET", "/v1/aif/metrics") => Ok(
            json!({"ok":true,"tasks":db.query("SELECT json_object('status',status,'count',count(*)) FROM tasks GROUP BY status",[])?,"operations":db.query("SELECT json_object('state',state,'count',count(*)) FROM ops GROUP BY state",[])?}),
        ),
        ("GET", "/v1/aif/approvals") => {
            Ok(json!({"ok":true,"approvals":rt.threads.pending(db,None)?}))
        }
        ("POST", "/v1/harness/teams/plan") => crate::agent::plan_team(rt, b).await,
        ("POST", "/v1/harness/teams/auto") => crate::agent::auto_team(rt, b).await,
        ("GET", "/v1/harness/teams") => crate::agent::list_teams(rt),
        ("GET", "/v1/harness/goals") => Ok(json!({"ok":true,"goals":rt.db.goals("",true)?})),
        ("POST", "/v1/harness/teams") => crate::agent::submit_team(rt, b).await,
        ("GET", "/v1/harness/missions") => db.missions(),
        ("POST", "/v1/harness/missions/plan") => rt.mission(b, true).await,
        ("POST", "/v1/harness/missions") => rt.mission(b, false).await,
        ("GET", "/v1/harness/schedule") => Ok(json!({"ok":true,"jobs":db.scheduled()?})),
        ("POST", "/v1/harness/schedule") => rt.schedule(b),
        ("POST", "/v1/harness/tasks") if b.get("schedule").is_some() => rt.schedule(b),
        ("POST", "/v1/harness/tasks") => crate::harness::enqueue(rt.clone(), b.clone()).await,
        ("GET", "/v1/harness/timeline") => Ok(
            json!({"ok":true,"events":db.timeline(text(q,"session_id"),text(q,"task_id"),text(q,"after").parse().unwrap_or(0))?}),
        ),
        ("GET", "/v1/harness/history") => Ok(
            json!({"ok":true,"matches":db.recall_history(text(q,"session_id"),text(q,"agent_id"),text(q,"q"),limit(q))?}),
        ),
        ("POST", "/v1/aif/plan/simulate") => rt.simulate(b),
        ("POST", "/v1/aif/plan/execute") => {
            rt.simulate(b)?;
            let w = rt.prepare(b, plan(&b["plan"])?)?;

            rt.start(w, None).await
        }
        ("GET", "/v1/aif/plans") => Ok(json!({"ok":true,"plans":db.plan_reports("",limit(q))?})),
        ("GET", "/v1/wake/state")
        | ("GET", "/v1/captions/state")
        | ("POST", "/v1/wake/start")
        | ("POST", "/v1/wake/stop")
        | ("POST", "/v1/wake/ack")
        | ("POST", "/v1/captions/start")
        | ("POST", "/v1/captions/stop")
        | ("POST", "/v1/captions/clear") => rt.monitor.request(rt, path, b).await,
        ("GET", "/v1/voice/state") | ("GET", "/v1/voice/playback") => Ok(rt.voice.state()),
        ("POST", "/v1/voice/speak") | ("POST", "/v1/voice/tts") => {
            rt.voice.speak(text(b, "text")).await
        }
        ("POST", "/v1/voice/listen") => rt.voice.once().await,
        ("POST", "/v1/voice/stop") | ("POST", "/v1/voice/playback/stop") => {
            Ok(json!({"ok":true,"stopped":rt.voice.stop(path=="/v1/voice/stop")}))
        }
        _ => {
            let parts: Vec<_> = path.trim_start_matches('/').split('/').collect();
            match (m, parts.as_slice()) {
                ("POST", ["v1", "aif", "approvals", ticket, "patch"]) => {
                    rt.patch_review(text(b, "task_id"), ticket)
                }
                (
                    "POST",
                    [
                        "v1",
                        "memory",
                        "jobs",
                        action @ ("start" | "status" | "list" | "accept" | "reject" | "cancel"),
                    ],
                ) => crate::memory::consolidate(rt, action, b).await,
                ("GET", ["v1", "harness", "missions", id]) => db.mission_status(id),
                ("POST", ["v1", "harness", "missions", id, op]) => rt.control_mission(id, op, b),
                ("GET", ["v1", "harness", "teams", id]) => crate::agent::team_status(rt, id),
                ("POST", ["v1", "harness", "teams", id, "pause"]) => {
                    crate::agent::pause_team(rt, id)
                }
                ("POST", ["v1", "harness", "teams", id, "memory"]) => {
                    crate::agent::remember(rt, id, b)
                }
                ("POST", ["v1", "harness", "teams", id, "revise"]) => {
                    crate::agent::revise_team(rt, id, b)
                }
                ("POST", ["v1", "harness", "teams", id, "resume"]) => {
                    crate::agent::resume_team(rt, id).await
                }
                ("POST", ["v1", "harness", "teams", id, "cancel"]) => {
                    crate::agent::cancel_team(rt, id)
                }
                ("GET", ["v1", "harness", "tasks", task]) => rt.task_report(task),
                ("POST", ["v1", "harness", "tasks", task, "pause"]) => {
                    rt.threads.request_pause(text(b, "session_id"), task)?;
                    Ok(json!({"ok":true,"status":"pause_requested","task_id":task}))
                }
                ("POST", ["v1", "harness", "tasks", task, "resume"]) => {
                    if b["background"] == true {
                        crate::harness::continue_goal(rt.clone(), text(b, "session_id"), task).await
                    } else {
                        rt.resume_paused(text(b, "session_id"), task, None).await
                    }
                }
                ("POST", ["v1", "harness", "tasks", task, "steer"]) => {
                    rt.threads.steer(
                        &rt.db,
                        text(b, "session_id"),
                        task,
                        text(b, "text").to_owned(),
                    )?;
                    Ok(json!({"ok":true,"task_id":task}))
                }
                ("POST", ["v1", "harness", "tasks", task, "tools", item, "cancel"]) => {
                    let sid = text(b, "session_id");
                    ensure!(valid_key(sid), "session_id required");
                    Ok(json!({"ok":rt.threads.cancel_tool(sid,task,item)}))
                }
                ("POST", ["v1", "harness", "tasks", task, "interrupt"]) => {
                    let sid = text(b, "session_id");
                    ensure!(valid_key(sid), "session_id required");
                    let result = rt.threads.interrupt(db, Some(sid), task)?;
                    Ok(json!({"ok":!matches!(result,crate::threads::Interrupt::Inactive)}))
                }
                (
                    "POST",
                    [
                        "v1",
                        "aif",
                        "approvals",
                        ticket,
                        action @ ("approve" | "reject"),
                    ],
                ) => {
                    let task = text(b, "task_id");
                    ensure!(!task.is_empty(), "task_id required");
                    if *action == "approve" && b["background"] == true {
                        crate::harness::approve_background(rt.clone(), task, ticket).await
                    } else {
                        rt.approve(task, ticket, *action == "approve").await
                    }
                }
                ("POST", ["v1", "aif", "tasks", task, "cancel"]) => {
                    Ok(json!({"ok":rt.cancel(task)?}))
                }
                ("POST", ["v1", "aif", "tasks", task, "resume"]) => {
                    rt.approve(task, text(b, "approval_id"), true).await
                }
                ("DELETE", ["v1", "aif", "tasks", task]) => Ok(
                    json!({"ok":true,"deleted":db.exec("DELETE FROM tasks WHERE id=? AND status NOT IN ('waiting_approval','running','paused')",[*task])?>0}),
                ),
                ("DELETE", ["v1", "aif", "plans", key]) => Ok(
                    json!({"ok":true,"deleted":db.exec("DELETE FROM objects WHERE kind='plan' AND key=?",[*key])?>0}),
                ),
                ("GET", ["v1", "aif", "traces", task]) => {
                    Ok(json!({"ok":true,"trace_id":task,"spans":db.ops(task)?}))
                }
                ("GET", ["v1", "aif", "execution-runs", task])
                | ("GET", ["v1", "aif", "execution-runs", task, "replay"]) => {
                    let run = db.tasks("", task)?.pop().context("run not found")?;
                    Ok(json!({"ok":true,"run":run,"operations":db.ops(task)?}))
                }
                _ => surfaces::request(rt, m, path, q, b).await,
            }
        }
    }
}
