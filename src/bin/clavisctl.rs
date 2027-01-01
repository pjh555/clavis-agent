//! Local-only command line client for the daemon's HTTP and duplex protocols.
#![forbid(unsafe_code)]
#[path = "clavisctl/voice.rs"]
mod voice;
use anyhow::{Context, Result, anyhow, bail, ensure};
use futures_util::{SinkExt, StreamExt};
use reqwest::{Client, header::HeaderValue};
use serde_json::{Value, json};
use std::{
    env, fs,
    io::{self, BufRead, IsTerminal},
    os::unix::fs::PermissionsExt,
    path::PathBuf,
    time::Duration,
};
use tokio::{
    sync::mpsc,
    time::{Instant, sleep_until, timeout},
};
use tokio_tungstenite::{
    connect_async,
    tungstenite::{Message, client::IntoClientRequest},
};

const HELP: &str = r#"clavisctl status | tools | pending | skills | mcp
clavisctl chat 消息
clavisctl chat-memory 命名空间 消息
clavisctl plan 目标
clavisctl submit 目标
clavisctl execute 计划JSON
clavisctl team 协作JSON
clavisctl teams
clavisctl goal 目标
clavisctl jobs
clavisctl continue 会话ID 任务ID
clavisctl team-plan 规划JSON
clavisctl team-auto 目标
clavisctl team-auto-json 规划JSON
clavisctl memory write|recall|semantic|index|vector|unindex|pin|unpin|forget 记忆JSON
clavisctl memory-job start|status|list|accept|reject|cancel 任务JSON
clavisctl skills-refresh
clavisctl mcp-sessions
clavisctl mcp-disconnect 服务 会话ID 连接ID
clavisctl team-submit 协作JSON
  后台讨论、本地只读或受限编辑节点可设置 "review":{"criteria":"核对推理","alternate":{"task":"按意见修正"}}
  team-auto-json 可在角色上设置同一选项。不能与 adapt 同用
  team-submit 与 team-auto-json 的只读团队可设置 "auto_continue":{"delay_ms":60000,"max_resumes":8}
clavisctl team-status 团队ID
clavisctl team-memory 团队ID 记忆JSON
clavisctl team-revise 团队ID 变更JSON
clavisctl team-pause 团队ID
clavisctl team-resume 团队ID
clavisctl team-cancel 团队ID
clavisctl code 检查命令名 编程目标
clavisctl diff 任务ID 审批ID
clavisctl pause 会话ID 任务ID
clavisctl resume 会话ID 任务ID
clavisctl steer 会话ID 任务ID 新目标
clavisctl trace 会话ID 任务ID
clavisctl task 任务ID
clavisctl mission-plan|mission 目标JSON
clavisctl missions
clavisctl mission-status|mission-pause|mission-resume|mission-cancel ID
clavisctl mission-revise ID 修订JSON
clavisctl schedule 目标JSON
clavisctl queue
clavisctl call 工具名 [JSON对象]
clavisctl approve 任务ID 审批ID
clavisctl approve-background 任务ID 审批ID
clavisctl reject 任务ID 审批ID
clavisctl cancel 任务ID
clavisctl realtime
clavisctl voice-devices
clavisctl voice-live [--feedback | --schedule] [--aec] [SOURCE SINK]
clavisctl voice-live --native [--auto-route] [SOURCE SINK]
clavisctl voice-stream  # stdin 16 kHz PCM16LE → stdout 24 kHz PCM16LE
clavisctl app-server

HTTP 输出一条 JSON。设置 CLAVIS_SESSION_ID 可在 chat 和 call 间复用会话。
realtime 每次连接使用独立会话，按行输出事件。配置路径由 CLAVIS_AGENT_CONFIG
指定，令牌取自 CLAVIS_AGENT_STATE 下的 api-token。"#;
const INTERACTIVE: &str = r#"输入文字或一行 JSON，如 {"type":"ping"}。
/ping  /stop  /audio.start  /audio.stop   /quit
/delegate 目标  /tasks  /steer 任务ID 新要求
/help 显示本提示。"#;
const TOKEN: &str = "x-clavis-token";

struct ClientConfig {
    http: u16,
    ws: u16,
    token: HeaderValue,
}

impl ClientConfig {
    fn load() -> Result<Self> {
        let home = PathBuf::from(env::var_os("HOME").context("HOME required")?);
        let custom = env::var_os("CLAVIS_AGENT_CONFIG");
        let path = custom
            .as_ref()
            .map(PathBuf::from)
            .unwrap_or_else(|| home.join(".config/clavis/agent.json"));
        let cfg: Value = match fs::read(&path) {
            Ok(bytes) => serde_json::from_slice(&bytes).context("invalid agent config")?,
            Err(e) if custom.is_none() && e.kind() == io::ErrorKind::NotFound => json!({}),
            Err(e) => return Err(e).context("cannot read agent config"),
        };
        ensure!(cfg.is_object(), "invalid agent config");
        let dir = env::var_os("CLAVIS_AGENT_STATE")
            .map(PathBuf::from)
            .unwrap_or_else(|| home.join(".local/state/clavis-agent"));
        let file = dir.join("api-token");
        let meta =
            fs::symlink_metadata(&file).context("missing api-token, start clavis-agentd first")?;
        ensure!(
            meta.is_file() && meta.permissions().mode() & 0o077 == 0 && meta.len() <= 1024,
            "api-token must be a private regular file"
        );
        let raw = fs::read_to_string(file)?;
        let key = raw.trim();
        ensure!(
            key.len() >= 24 && key.bytes().all(|b| b.is_ascii_graphic()),
            "invalid api-token"
        );
        let mut token = HeaderValue::from_str(key)?;
        token.set_sensitive(true);
        Ok(Self {
            http: port(&cfg["port"], 8765)?,
            ws: port(&cfg["realtime"]["port"], 8766)?,
            token,
        })
    }
}

fn port(v: &Value, default: u16) -> Result<u16> {
    if v.is_null() {
        return Ok(default);
    }
    v.as_u64()
        .and_then(|p| u16::try_from(p).ok())
        .filter(|p| *p != 0)
        .context("invalid port")
}

fn id(value: &str) -> Result<&str> {
    ensure!(
        !value.is_empty()
            && value.len() <= 128
            && value
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"-_".contains(&b)),
        "invalid task or approval id"
    );
    Ok(value)
}

fn http_command(args: &[String], session: Option<&str>) -> Result<(String, Option<Value>)> {
    let args: Vec<_> = args.iter().map(String::as_str).collect();
    let (route, mut body) = match args.as_slice() {
        ["jobs"] => return Ok(("/v1/harness/goals".into(), None)),
        ["missions"] => return Ok(("/v1/harness/missions".into(), None)),
        [op @ ("mission" | "mission-plan"), raw] => {
            return Ok((
                format!(
                    "/v1/harness/missions{}",
                    if *op == "mission" { "" } else { "/plan" }
                ),
                Some(serde_json::from_str(raw)?),
            ));
        }
        ["mission-status", m] => return Ok((format!("/v1/harness/missions/{}", id(m)?), None)),
        [
            op @ ("mission-pause" | "mission-resume" | "mission-cancel"),
            m,
        ] => {
            return Ok((
                format!("/v1/harness/missions/{}/{}", id(m)?, &op[8..]),
                Some(json!({})),
            ));
        }
        ["mission-revise", m, raw] => {
            return Ok((
                format!("/v1/harness/missions/{}/revise", id(m)?),
                Some(serde_json::from_str(raw)?),
            ));
        }
        ["queue"] => return Ok(("/v1/harness/schedule".into(), None)),
        ["schedule", raw] => {
            let b: Value = serde_json::from_str(raw)?;
            ensure!(
                b.is_object() && b["message"].is_string(),
                "expected a goal object"
            );
            ("/v1/harness/schedule", b)
        }
        ["teams"] => return Ok(("/v1/harness/teams".into(), None)),
        ["goal", words @ ..] if !words.is_empty() => (
            "/v1/harness/tasks",
            json!({"message":words.join(" "),"planning":true,"durable":true}),
        ),
        ["continue", sid, task] => {
            return Ok((
                format!("/v1/harness/tasks/{}/resume", id(task)?),
                Some(json!({"session_id":sid,"background":true})),
            ));
        }
        ["skills"] => return Ok(("/v1/skills".into(), None)),
        ["mcp"] => return Ok(("/v1/mcp".into(), None)),
        ["tools"] => return Ok(("/v1/aif/capabilities".into(), None)),
        ["pending"] => return Ok(("/v1/aif/approvals".into(), None)),
        ["status"] => return Ok(("/v1/health".into(), None)),
        ["diff", task, ticket] => {
            return Ok((
                format!("/v1/aif/approvals/{}/patch", id(ticket)?),
                Some(json!({"task_id":id(task)?})),
            ));
        }
        ["team-auto", words @ ..] if !words.is_empty() => {
            return Ok((
                "/v1/harness/teams/auto".into(),
                Some(json!({"goal":words.join(" ")})),
            ));
        }
        [command @ ("team-auto-json" | "team-plan"), raw] => {
            let input: Value = serde_json::from_str(raw)?;
            ensure!(input.is_object(), "expected a team planning request");
            let op = if *command == "team-plan" {
                "plan"
            } else {
                "auto"
            };
            return Ok((format!("/v1/harness/teams/{op}"), Some(input)));
        }
        [
            "memory",
            action @ ("write" | "recall" | "semantic" | "index" | "vector" | "unindex" | "pin"
            | "unpin" | "forget"),
            raw,
        ] => {
            let input: Value = serde_json::from_str(raw)?;
            ensure!(input.is_object(), "expected a memory request");
            return Ok((format!("/v1/memory/{action}"), Some(input)));
        }
        [
            "memory-job",
            action @ ("start" | "status" | "list" | "accept" | "reject" | "cancel"),
            raw,
        ] => {
            let b: Value = serde_json::from_str(raw)?;
            ensure!(b.is_object(), "expected a memory job object");
            return Ok((format!("/v1/memory/jobs/{action}"), Some(b)));
        }
        ["skills-refresh"] => return Ok(("/v1/skills/refresh".into(), Some(json!({})))),
        ["mcp-sessions"] => return Ok(("/v1/mcp/sessions".into(), None)),
        ["mcp-disconnect", server, sid, connection] => {
            return Ok((
                "/v1/mcp/disconnect".into(),
                Some(json!({"server":server,"session_id":sid,"connection_id":connection})),
            ));
        }
        ["team-submit", raw] => {
            let input: Value = serde_json::from_str(raw)?;
            ensure!(input.is_object(), "expected a team object");
            return Ok(("/v1/harness/teams".into(), Some(input)));
        }
        ["team-memory", team, raw] => {
            return Ok((
                format!("/v1/harness/teams/{}/memory", id(team)?),
                Some(serde_json::from_str(raw)?),
            ));
        }
        ["team-revise", team, raw] => {
            return Ok((
                format!("/v1/harness/teams/{}/revise", id(team)?),
                Some(serde_json::from_str(raw)?),
            ));
        }
        ["team-status", team] => return Ok((format!("/v1/harness/teams/{}", id(team)?), None)),
        [
            action @ ("team-pause" | "team-resume" | "team-cancel"),
            team,
        ] => {
            let op = action.trim_start_matches("team-");
            return Ok((
                format!("/v1/harness/teams/{}/{op}", id(team)?),
                Some(json!({})),
            ));
        }
        ["team", raw] => {
            let input: Value = serde_json::from_str(raw)?;
            ensure!(input.is_object(), "expected a team object");
            return Ok(("/v1/agent/subagents".into(), Some(input)));
        }
        ["code", check, words @ ..] if !words.is_empty() => (
            "/v1/harness/tasks",
            json!({"message":words.join(" "),"planning":true,"durable":true,"required_commands":[check],"allowed_commands":[check],
                "allowed_tools":["list_files","search_files","search_text","read_file","preview_patch_set","apply_patch_set","run_command"]}),
        ),
        ["approve-background", task, ticket] => {
            return Ok((
                format!("/v1/aif/approvals/{}/approve", id(ticket)?),
                Some(json!({"task_id":id(task)?,"background":true})),
            ));
        }
        [action @ ("approve" | "reject"), task, ticket] => {
            return Ok((
                format!("/v1/aif/approvals/{}/{action}", id(ticket)?),
                Some(json!({"task_id":id(task)?})),
            ));
        }
        [op @ ("pause" | "resume"), sid, task] => {
            return Ok((
                format!("/v1/harness/tasks/{}/{op}", id(task)?),
                Some(json!({"session_id":sid})),
            ));
        }
        ["steer", sid, task, words @ ..] if !words.is_empty() => {
            return Ok((
                format!("/v1/harness/tasks/{}/steer", id(task)?),
                Some(json!({"session_id":sid,"text":words.join(" ")})),
            ));
        }
        ["cancel", task] => {
            return Ok((
                format!("/v1/aif/tasks/{}/cancel", id(task)?),
                Some(json!({})),
            ));
        }
        ["submit", words @ ..] if !words.is_empty() => (
            "/v1/harness/tasks",
            json!({"message":words.join(" "),"planning":true}),
        ),
        ["plan", words @ ..] if !words.is_empty() => (
            "/v1/chat",
            json!({"message":words.join(" "),"planning":true}),
        ),
        ["execute", raw] => (
            "/v1/aif/plan/execute",
            json!({"plan":serde_json::from_str::<Value>(raw)?}),
        ),
        ["task", task] => return Ok((format!("/v1/harness/tasks/{}", id(task)?), None)),
        ["trace", sid, task] => {
            return Ok((
                format!(
                    "/v1/harness/timeline?session_id={}&task_id={}",
                    id(sid)?,
                    id(task)?
                ),
                None,
            ));
        }
        ["chat-memory", ns, words @ ..] if !words.is_empty() => (
            "/v1/chat",
            json!({"message":words.join(" "),"force_model":true,"memory_namespace":ns,"allowed_tools":["recall_memory"]}),
        ),
        ["chat", words @ ..] if !words.is_empty() => {
            ("/v1/chat", json!({"message":words.join(" ")}))
        }
        ["call", name, rest @ ..] if rest.len() <= 1 => {
            let arguments: Value = serde_json::from_str(rest.first().copied().unwrap_or("{}"))
                .context("invalid JSON arguments")?;
            ensure!(arguments.is_object(), "expected a JSON object");
            ("/v1/tools/call", json!({"name":name,"arguments":arguments}))
        }
        _ => bail!("{HELP}"),
    };
    if let Some(sid) = session.filter(|s| !s.trim().is_empty()) {
        body["session_id"] = json!(sid);
    }
    Ok((route.into(), Some(body)))
}

async fn http(cfg: ClientConfig, route: String, body: Option<Value>) -> Result<()> {
    let client = Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .retry(reqwest::retry::never())
        .connect_timeout(Duration::from_secs(3))
        .timeout(Duration::from_secs(3600))
        .build()?;
    let url = format!("http://127.0.0.1:{}{}", cfg.http, route);
    let req = match body {
        Some(b) => client.post(url).json(&b),
        None => client.get(url),
    };
    let res = req
        .header(TOKEN, cfg.token)
        .send()
        .await
        .map_err(|_| anyhow!("local daemon request failed"))?;
    let code = res.status();
    let result: Value = res.json().await.context("invalid daemon JSON")?;
    println!("{result}");
    ensure!(
        code.is_success() && result["ok"] != false,
        "agent request failed (HTTP {})",
        code.as_u16()
    );
    Ok(())
}

fn command(line: &str) -> Result<Value> {
    let s = line.trim();
    let v = if s.starts_with('{') {
        let raw: Value = serde_json::from_str(s)?;
        ensure!(raw["type"].is_string(), "missing command type");
        raw
    } else {
        let parts: Vec<_> = s.split_whitespace().collect();
        match parts.as_slice() {
            ["/delegate", words @ ..] if !words.is_empty() => {
                json!({"type":"task.delegate","text":words.join(" ")})
            }
            ["/tasks"] => json!({"type":"task.status"}),
            ["/steer", task, words @ ..] if !words.is_empty() => {
                json!({"type":"steer","task_id":task,"text":words.join(" ")})
            }
            [key @ ("/ping" | "/audio.start" | "/audio.stop" | "/stop")] => {
                json!({"type":&key[1..]})
            }
            _ => json!({"type":"text","text":s}),
        }
    };
    ensure!(
        v.to_string().len() <= 128 * 1024,
        "realtime message too large"
    );
    Ok(v)
}

// A dedicated terminal reader may outlive a closed socket. Unlike a blocking
// runtime task, it does not keep the process alive after the server goes away.
fn terminal() -> mpsc::Receiver<io::Result<String>> {
    let (tx, rx) = mpsc::channel(16);
    std::thread::spawn(move || {
        for line in io::stdin().lock().lines() {
            if tx.blocking_send(line).is_err() {
                break;
            }
        }
    });
    rx
}

/// On piped EOF, wait for both streams. A rejected command does not cancel
/// an already accepted turn or delegate (for example, a second delegate).
#[derive(Default)]
struct RealtimeJobs {
    pending: usize,
    foreground: bool,
    delegated: std::collections::HashSet<String>,
}

impl RealtimeJobs {
    fn submitted(&mut self, frame: &Value) {
        if matches!(frame["type"].as_str(), Some("text" | "task.delegate")) {
            self.pending += 1;
        }
    }

    fn received(&mut self, event: &Value) {
        match event["type"].as_str() {
            Some("turn.started") => {
                self.pending = self.pending.saturating_sub(1);
                self.foreground = true;
            }
            Some("task.delegated" | "task.queued") => {
                self.pending = self.pending.saturating_sub(1);
                if let Some(id) = event["task_id"].as_str() {
                    self.delegated.insert(id.to_owned());
                }
            }
            Some("turn.cancelled") if !self.foreground => {
                // A replacement can arrive before the worker sends turn.started.
                self.pending = self.pending.saturating_sub(1);
            }
            Some("error") => self.pending = self.pending.saturating_sub(1),
            Some("turn.done" | "turn.cancelled") => self.foreground = false,
            Some("task.done" | "task.stopped") => {
                if let Some(id) = event["task_id"].as_str() {
                    self.delegated.remove(id);
                }
            }
            Some("stopped") => {
                self.foreground = false;
                self.delegated.clear();
            }
            _ => (),
        }
    }
}

type LiveSocket =
    tokio_tungstenite::WebSocketStream<tokio_tungstenite::MaybeTlsStream<tokio::net::TcpStream>>;
async fn connect_live(cfg: ClientConfig) -> Result<(LiveSocket, Value)> {
    let mut request = format!("ws://127.0.0.1:{}/v1/realtime", cfg.ws).into_client_request()?;
    request.headers_mut().insert(TOKEN, cfg.token);
    let (mut socket, _) = timeout(Duration::from_secs(5), connect_async(request))
        .await?
        .map_err(|_| {
            anyhow!("cannot open local WebSocket, check realtime.enabled, port and token")
        })?;
    let ready = timeout(Duration::from_secs(5), socket.next()).await?;
    let Some(Ok(Message::Text(ready))) = ready else {
        bail!("realtime session unavailable or already in use");
    };
    let ready: Value = serde_json::from_str(&ready)?;
    ensure!(
        ready["type"] == "session.ready",
        "unexpected realtime handshake"
    );
    Ok((socket, ready))
}

async fn realtime(cfg: ClientConfig) -> Result<()> {
    let (mut socket, ready) = connect_live(cfg).await?;
    println!("{ready}");
    if io::stdin().is_terminal() {
        eprintln!("{INTERACTIVE}");
    }
    let mut lines = terminal();
    let mut eof = None;
    let mut jobs = RealtimeJobs::default();
    loop {
        let grace = if jobs.pending == 0 {
            Duration::from_millis(500)
        } else {
            Duration::from_secs(5)
        };
        tokio::select! {
            _=tokio::signal::ctrl_c()=>break,
            _=sleep_until(eof.unwrap_or_else(Instant::now)+grace),
                if eof.is_some() && !jobs.foreground && jobs.delegated.is_empty()=>{
                    ensure!(jobs.pending==0,"timed out waiting for realtime submission");
                    break;
                },
            frame=socket.next()=>match frame {
                Some(Ok(Message::Text(text)))=>{
                    let event:Value=serde_json::from_str(&text).context("invalid daemon event")?;
                    println!("{event}");
                    jobs.received(&event);
                }
                Some(Ok(Message::Close(_)))|None=>return Ok(()),
                Some(Err(_))=>bail!("WebSocket connection lost"),
                _=>()
            },
            line=lines.recv(), if eof.is_none()=>{
                let Some(line)=line else {
                    eof=Some(Instant::now());
                    continue;
                };
                let line=line?;
                match line.trim(){
                    "/quit"=>break,
                    "/help"=>{eprintln!("{INTERACTIVE}"); continue;}
                    ""=>continue,
                    _=>()
                }
                match command(&line) {
                    Ok(frame)=>{
                        socket.send(Message::Text(frame.to_string().into())).await?;
                        jobs.submitted(&frame);
                    }
                    Err(e)=>eprintln!("{e}")
                }
            }
        }
    }
    // Acknowledge replies already in flight before the close handshake.
    let _ = timeout(Duration::from_secs(1), async {
        let _ = socket.close(None).await;
        while let Some(Ok(Message::Text(text))) = socket.next().await {
            if let Ok(event) = serde_json::from_str::<Value>(&text) {
                println!("{event}");
            }
        }
    })
    .await;
    Ok(())
}

/// Line-oriented transport for local clients. Keep the request IDs
/// and all notifications intact, including server-initiated approvals.
async fn app_server(cfg: ClientConfig) -> Result<()> {
    let mut req = format!("ws://127.0.0.1:{}/v1/app-server", cfg.http).into_client_request()?;
    req.headers_mut().insert(TOKEN, cfg.token);
    let (mut ws, _) = timeout(Duration::from_secs(5), connect_async(req))
        .await?
        .map_err(|_| anyhow!("cannot open Clavis app-server"))?;
    let init = json!({"id":0,"method":"initialize","params":{"clientInfo":{"name":"clavisctl","version":env!("CARGO_PKG_VERSION")}}});
    ws.send(Message::Text(init.to_string().into())).await?;
    let Some(Ok(Message::Text(ready))) = timeout(Duration::from_secs(5), ws.next()).await? else {
        bail!("app-server handshake failed")
    };
    let response: Value = serde_json::from_str(&ready)?;
    ensure!(
        response["result"]["protocol"] == "clavis/2",
        "unsupported app-server protocol"
    );
    ws.send(Message::Text(
        json!({"method":"initialized"}).to_string().into(),
    ))
    .await?;
    println!("{ready}");
    let mut lines = terminal();
    let mut eof = None;
    let mut active = std::collections::HashSet::<String>::new();
    let mut resumed = std::collections::HashMap::<String, String>::new();
    let mut pending = std::collections::HashSet::<String>::new();
    loop {
        // A pipe may close as soon as turn/start was written. Keep the
        // socket alive through the terminal event or an approval request.
        let idle = if pending.is_empty() {
            Duration::from_millis(250)
        } else {
            Duration::from_secs(5)
        };
        tokio::select! {
            _=tokio::signal::ctrl_c()=>break,
            _=sleep_until(eof.unwrap_or_else(Instant::now)+idle), if eof.is_some() && active.is_empty() && resumed.is_empty()=>break,
            frame=ws.next()=>match frame{
                Some(Ok(Message::Text(s)))=>{
                    let event:Value=serde_json::from_str(&s)?;
                    let params=&event["params"];
                    let id=event["id"].as_str().unwrap_or_default();
                    if event.get("result").is_some() || event.get("error").is_some(){
                        pending.remove(&event["id"].to_string());
                        if event.get("error").is_some(){resumed.remove(id);}
                    }
                    match event["method"].as_str(){
                        Some("turn/started")=>{
                            if let Some(task)=params["turn"]["id"].as_str(){active.insert(task.to_owned());}
                        },
                        Some("turn/completed")=>{
                            if let Some(task)=params["turn"]["id"].as_str(){
                                active.remove(task);
                                resumed.retain(|_,t|t!=task);
                            }
                        },
                        Some("item/tool/requestApproval") if !resumed.contains_key(id)=>{
                            if let Some(task)=params["turnId"].as_str(){
                                active.remove(task);
                                resumed.retain(|_,t|t!=task);
                            }
                        },
                        _=>()
                    }
                    if eof.is_some(){eof=Some(Instant::now());}
                    println!("{s}");
                },
                Some(Ok(Message::Close(_)))|None=>return Ok(()),
                Some(Err(_))=>bail!("app-server connection lost"),
                _=>()
            },
            line=lines.recv(),if eof.is_none()=>{
                let Some(line)=line else {
                    eof=Some(Instant::now());
                    continue;
                };
                let line=line?;
                if line.trim()=="/quit"{break}
                if line.trim().is_empty(){continue}
                ensure!(line.len()<=128*1024,"RPC message too large");
                let frame:Value=serde_json::from_str(&line)?;
                ensure!(frame.is_object(),"expected an RPC object");
                if frame["method"].is_string() && !frame["id"].is_null(){
                    ensure!(pending.len()<256,"too many pending requests");
                    pending.insert(frame["id"].to_string());
                }else if frame["result"]["decision"]=="accept" && let Some(ticket)=frame["id"].as_str()
                   && let Some((task,_))=ticket.strip_prefix("approval:").and_then(|v|v.split_once(':')){
                    ensure!(!resumed.contains_key(ticket) && resumed.len()<16,"approval already submitted or busy");
                    resumed.insert(ticket.to_string(),task.to_owned());
                }
                ws.send(Message::Text(line.into())).await?;
            }
        }
    }
    let _ = timeout(Duration::from_secs(1), ws.close(None)).await;
    Ok(())
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<()> {
    let args: Vec<_> = env::args().skip(1).collect();
    if args.is_empty() || matches!(args[0].as_str(), "--help" | "-h" | "help") {
        println!("{HELP}\n\n{INTERACTIVE}");
        return Ok(());
    }
    if args == ["app-server"] {
        return app_server(ClientConfig::load()?).await;
    }
    if args == ["voice-devices"] {
        return voice::devices().await;
    }
    if args[0] == "voice-live" {
        return voice::live(ClientConfig::load()?, &args[1..]).await;
    }
    if args == ["voice-stream"] {
        return voice::run(ClientConfig::load()?).await;
    }
    if args == ["realtime"] {
        return realtime(ClientConfig::load()?).await;
    }
    let session = env::var("CLAVIS_SESSION_ID").ok();
    let (path, body) = http_command(&args, session.as_deref())?;
    http(ClientConfig::load()?, path, body).await
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn schedule_cli_distinguishes_listing_and_submission() {
        assert_eq!(
            parse(&["queue"]).unwrap(),
            ("/v1/harness/schedule".into(), None)
        );
        assert!(parse(&["schedule", "[]"]).is_err());
        let (_, body) = parse(&[
            "schedule",
            r#"{"message":"list files","schedule":{"priority":2}}"#,
        ])
        .unwrap();
        assert_eq!(body.unwrap()["schedule"]["priority"], 2);
    }
    fn parse(args: &[&str]) -> Result<(String, Option<Value>)> {
        http_command(
            &args.iter().map(|s| s.to_string()).collect::<Vec<_>>(),
            Some("session"),
        )
    }
    #[test]
    fn http_cli_routes_and_scope() {
        assert_eq!(
            parse(&["chat", "hi", "there"]).unwrap().1.unwrap(),
            json!({"message":"hi there","session_id":"session"})
        );
        assert_eq!(
            parse(&["call", "list_files"]).unwrap().1.unwrap()["arguments"],
            json!({})
        );
        assert_eq!(
            parse(&["call", "echo", r#"{"x":3}"#]).unwrap().1.unwrap()["arguments"]["x"],
            3
        );
        assert!(parse(&["call", "test", "[]"]).is_err());
        assert_eq!(
            parse(&["approve", "a", "b"]).unwrap(),
            (
                "/v1/aif/approvals/b/approve".into(),
                Some(json!({"task_id":"a"}))
            )
        );
        assert!(parse(&["reject", "a", "../../x"]).is_err());
        assert!(parse(&["tools"]).unwrap().1.is_none());
        assert!(port(&json!(65536), 8765).is_err());
    }
    #[test]
    fn team_and_memory_cli_routes() {
        assert_eq!(
            parse(&["team-auto", "one", "two"]).unwrap(),
            (
                "/v1/harness/teams/auto".into(),
                Some(json!({"goal":"one two"}))
            )
        );
        assert_eq!(
            parse(&["team-plan", "{}"]).unwrap().0,
            "/v1/harness/teams/plan"
        );
        assert_eq!(
            parse(&["team-auto-json", "{}"]).unwrap().0,
            "/v1/harness/teams/auto"
        );
        assert!(parse(&["team-plan", "[]"]).is_err());
        assert_eq!(
            parse(&["memory", "forget", "{}"]).unwrap().0,
            "/v1/memory/forget"
        );
        assert!(parse(&["memory", "unknown", "{}"]).is_err());
        let b = parse(&["chat-memory", "work", "where"]).unwrap().1.unwrap();
        assert_eq!(b["memory_namespace"], "work");
        assert_eq!(b["allowed_tools"], json!(["recall_memory"]));
    }
    #[test]
    fn management_commands_do_not_inherit_chat_session() {
        assert_eq!(
            parse(&["skills-refresh"]).unwrap(),
            ("/v1/skills/refresh".into(), Some(json!({})))
        );
        assert_eq!(
            parse(&["mcp-sessions"]).unwrap(),
            ("/v1/mcp/sessions".into(), None)
        );
        assert_eq!(
            parse(&["mcp-disconnect", "db", "s", "conn"])
                .unwrap()
                .1
                .unwrap(),
            json!({"server":"db","session_id":"s","connection_id":"conn"})
        );
        assert!(parse(&["mcp-disconnect", "db", "s"]).is_err());
        assert_eq!(
            parse(&["memory-job", "start", "{}"]).unwrap(),
            ("/v1/memory/jobs/start".into(), Some(json!({})))
        );
        assert!(parse(&["memory-job", "accept", "[]"]).is_err());
        assert!(parse(&["memory-job", "unknown", "{}"]).is_err());
    }
    #[test]
    fn interactive_commands() {
        assert_eq!(command("/delegate hello").unwrap()["type"], "task.delegate");
        assert_eq!(command("/steer t go").unwrap()["task_id"], "t");
        assert_eq!(
            parse(&["plan", "work"]).unwrap().1.unwrap()["planning"],
            true
        );
        assert_eq!(command("/audio.start").unwrap()["type"], "audio.start");
        assert_eq!(command("你好").unwrap()["text"], "你好");
        assert_eq!(command(r#"{"type":"ping"}"#).unwrap()["type"], "ping");
        assert!(command("{}").is_err());
    }
}
