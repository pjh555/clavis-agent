//! Only the owner of the current connection may hand it to a new RPC.
//! The queue serializes wire access. The small synchronous lock only guards
//! metadata and cancellation, so a stuck peer cannot block the host API.
use super::{IDLE, Rpc, Server, WIRE_CAP, rpc::Reply};
use anyhow::{Context, Result, bail, ensure};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    sync::{Arc, Mutex, Weak},
    time::Duration,
};
use tokio::{
    sync::oneshot,
    time::{Instant, sleep_until, timeout},
};
use uuid::Uuid;

#[derive(Clone, Default, Serialize)]
struct Listing {
    changes: u64,
    count: Option<usize>,
    stale: bool,
    truncated: bool,
}

#[derive(Clone, Default, Serialize)]
pub(super) struct Discovery {
    pub(super) protocol: String,
    tools: Listing,
    resources: Listing,
    prompts: Listing,
}
impl Discovery {
    pub(super) fn notify(&mut self, method: &str) {
        let entry = match method {
            "notifications/tools/list_changed" => &mut self.tools,
            "notifications/prompts/list_changed" => &mut self.prompts,
            "notifications/resources/list_changed" => &mut self.resources,
            _ => return,
        };
        entry.changes = entry.changes.saturating_add(1);
        entry.stale = true;
        entry.count = None;
        entry.truncated = false;
    }

    pub(super) fn listed(&mut self, method: &str, before: &Self, result: &mut Value) {
        let (field, entry, initial) = match method {
            "tools/list" => ("tools", &mut self.tools, &before.tools),
            "prompts/list" => ("prompts", &mut self.prompts, &before.prompts),
            "resources/list" => ("resources", &mut self.resources, &before.resources),
            _ => return,
        };
        // A notification between two pages means the enumerated items
        // cannot safely be treated as a complete view of the new catalog.
        if initial.changes == entry.changes {
            entry.stale = false;
            entry.count = result[field].as_array().map(Vec::len);
            entry.truncated = result["truncated"] == true;
        } else {
            result["stale"] = json!(true);
        }
    }
}

type Slot = Mutex<Option<Session>>;
type Wake = oneshot::Sender<oneshot::Sender<Rpc>>;
enum State {
    Active { _stop: oneshot::Sender<()> },
    Idle { wake: Wake, expires: Instant },
}
struct Session {
    owner: String,
    id: Uuid,
    discovery: Discovery,
    state: State,
}

#[derive(Default)]
pub(super) struct Pool {
    queue: tokio::sync::Mutex<()>,
    slot: Arc<Slot>,
}

// A cancelled future drops the active RPC and its local inventory together.
struct Lease<'a> {
    slot: &'a Arc<Slot>,
    id: Uuid,
}
impl Drop for Lease<'_> {
    fn drop(&mut self) {
        let mut slot = self.slot.lock().unwrap();
        if slot
            .as_ref()
            .is_some_and(|s| s.id == self.id && matches!(s.state, State::Active { .. }))
        {
            slot.take();
        }
    }
}
impl Lease<'_> {
    fn park(&self, rpc: Rpc) -> Result<()> {
        let mut slot = self.slot.lock().unwrap();
        let session = slot
            .as_mut()
            .filter(|s| s.id == self.id)
            .context("MCP disconnected, outcome unknown")?;
        let (wake, resume) = oneshot::channel();
        let expires = Instant::now() + IDLE;
        session.discovery = rpc.discovery.clone();
        session.state = State::Idle { wake, expires };
        tokio::spawn(idle(
            Arc::downgrade(self.slot),
            self.id,
            expires,
            resume,
            rpc,
        ));
        Ok(())
    }
}

impl Pool {
    fn checkout(
        &self,
        owner: &str,
        stop: oneshot::Sender<()>,
    ) -> (Lease<'_>, Option<oneshot::Receiver<Rpc>>) {
        let mut slot = self.slot.lock().unwrap();
        let (id, discovery, old) = match slot.take() {
            Some(Session {
                owner: prev,
                id,
                discovery,
                state: State::Idle { wake, expires },
            }) if prev == owner && expires > Instant::now() => {
                let (send, take) = oneshot::channel();
                // A dead listener drops send. No request has been sent yet.
                let _ = wake.send(send);
                (id, discovery, Some(take))
            }
            _ => (Uuid::new_v4(), Discovery::default(), None),
        };
        *slot = Some(Session {
            owner: owner.to_owned(),
            id,
            discovery,
            state: State::Active { _stop: stop },
        });
        (
            Lease {
                slot: &self.slot,
                id,
            },
            old,
        )
    }
    pub(super) async fn invoke(
        &self,
        server: &Server,
        owner: &str,
        method: &str,
        params: Value,
    ) -> Result<Value> {
        let _turn = self.queue.lock().await;
        let (mut rpc, lease, mut cancel) = loop {
            let (stop, mut cancel) = oneshot::channel();
            let (lease, old) = self.checkout(owner, stop);
            let reused = old.is_some();
            let open = async {
                match old {
                    Some(wait) => Ok(wait.await.ok()),
                    None => Rpc::start(&server.cfg).await.map(Some),
                }
            };
            let candidate = tokio::select! {
                biased;
                _=&mut cancel=>bail!("MCP disconnected before dispatch"),
                result=open=>result?,
            };
            if let Some(mut rpc) = candidate
                && (!reused || rpc.ready())
            {
                break (rpc, lease, cancel);
            }
            // Only a dead pooled connection can reach this path. Never retry
            // if a disconnect won, or after dispatching any user operation.
            ensure!(
                self.slot.lock().unwrap().take().is_some(),
                "MCP disconnected before dispatch"
            );
            drop(lease);
        };
        let result = tokio::select! {
            biased;
            _=&mut cancel=>bail!("MCP disconnected, outcome unknown"),
            answer=server.run(&mut rpc,method,params)=>answer?,
        };
        lease.park(rpc)?;
        Ok(result)
    }
}

// No independent HTTP subscriptions. Stdio already has an inbound channel;
// keep reading it during idle time without sending any discovery requests.
// Dropping a Session drops its wake sender and terminates this task.
async fn idle(
    slot: Weak<Slot>,
    id: Uuid,
    expires: Instant,
    mut resume: oneshot::Receiver<oneshot::Sender<Rpc>>,
    mut rpc: Rpc,
) {
    let mut budget = WIRE_CAP;
    for _ in 0..64 {
        let message = tokio::select! {
            biased;
            wake=&mut resume=>{
                if let Ok(send)=wake{let _=send.send(rpc);}
                return
            },
            _=sleep_until(expires)=>break,
            reply=rpc.idle_message(&mut budget)=>reply
        };
        match message {
            Ok(Reply::Notification(method)) => {
                rpc.discovery.notify(&method);
                let Some(shared) = slot.upgrade() else { return };
                let mut entry = shared.lock().unwrap();
                let Some(session) = entry.as_mut().filter(|s| s.id == id) else {
                    return;
                };
                session.discovery = rpc.discovery.clone();
            }
            Ok(Reply::Ping(pong)) => {
                if !matches!(
                    timeout(Duration::from_secs(1), rpc.idle_pong(&pong)).await,
                    Ok(Ok(()))
                ) {
                    break;
                }
            }
            _ => break,
        }
    }
    if let Some(shared) = slot.upgrade() {
        let mut entry = shared.lock().unwrap();
        if entry
            .as_ref()
            .is_some_and(|s| s.id == id && matches!(s.state, State::Idle { .. }))
        {
            entry.take();
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Target {
    server: String,
    session_id: String,
    connection_id: String,
}
impl crate::Local {
    /// Snapshot of local persistent links. This never dials a server or
    /// copies peer credentials, schema bodies or descriptions.
    pub fn mcp_sessions(&self) -> Value {
        let mut sessions = Vec::new();
        for (name, server) in &self.servers.entries {
            let slot = server.pool.slot.lock().unwrap();
            let Some(s) = slot.as_ref() else { continue };
            let (state, remaining) = match s.state {
                State::Active { .. } => ("busy", None),
                State::Idle { expires, .. } if expires > Instant::now() => (
                    "idle",
                    Some(
                        expires
                            .saturating_duration_since(Instant::now())
                            .as_millis() as u64,
                    ),
                ),
                _ => continue,
            };
            sessions.push(json!({"server":name,"session_id":s.owner,"connection_id":s.id.to_string(),
                "transport":server.cfg.transport(),"state":state,"expires_in_ms":remaining,"discovery":s.discovery}));
        }
        json!({"ok":true,"sessions":sessions})
    }

    /// Retire exactly the observed client connection. A late command must
    /// never close a replacement opened under the same local session ID.
    pub fn mcp_disconnect(&self, body: &Value) -> Result<Value> {
        let t: Target =
            serde_json::from_value(body.clone()).context("invalid MCP connection target")?;
        let id = Uuid::parse_str(&t.connection_id).context("invalid MCP connection id")?;
        ensure!(!t.session_id.is_empty(), "MCP session required");
        let server = self
            .servers
            .entries
            .get(&t.server)
            .context("MCP server not enabled")?;
        let mut slot = server.pool.slot.lock().unwrap();
        let matched = slot
            .as_ref()
            .is_some_and(|s| s.owner == t.session_id && s.id == id);
        if matched {
            slot.take();
        }
        Ok(json!({"ok":true,"disconnected":matched}))
    }
}
