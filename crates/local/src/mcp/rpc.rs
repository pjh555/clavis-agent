//! One outstanding RPC per connection. A failed request is never replayed.
use super::{Config, PROTOCOLS, WIRE_CAP, http::Http, pool::Discovery};
use crate::process::{Job, command};
use anyhow::{Context, Result, bail, ensure};
use serde_json::{Value, json};
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};

struct Stdio {
    job: Job,
    stdin: tokio::process::ChildStdin,
    reader: BufReader<tokio::process::ChildStdout>,
    partial: Vec<u8>,
}
impl Stdio {
    fn start(cfg: &Config) -> Result<Self> {
        let mut job = Job(
            command(cfg.command.as_deref().context("missing executable")?)
                .args(&cfg.args)
                .envs(&cfg.env)
                .spawn()
                .context("MCP server could not start")?,
        );
        let stdin = job.0.stdin.take().context("missing MCP stdin")?;
        let stdout = job.0.stdout.take().context("missing MCP stdout")?;
        Ok(Self {
            job,
            stdin,
            reader: BufReader::new(stdout),
            partial: Vec::new(),
        })
    }
    async fn send(&mut self, body: &Value) -> Result<()> {
        let mut bytes = serde_json::to_vec(body)?;
        ensure!(bytes.len() <= WIRE_CAP, "MCP request too large");
        bytes.push(b'\n');
        self.stdin.write_all(&bytes).await?;
        Ok(())
    }
    // read_until is cancellation-safe. Retain any half-line when the idle
    // listener hands this reader back to the next approved RPC.
    async fn receive(&mut self, id: Option<&Value>, budget: &mut usize) -> Result<Reply> {
        let room = budget.saturating_sub(self.partial.len());
        (&mut self.reader)
            .take(room as u64)
            .read_until(b'\n', &mut self.partial)
            .await?;
        ensure!(
            self.partial.last() == Some(&b'\n'),
            "MCP response incomplete or too large"
        );
        *budget -= self.partial.len();
        let reply = parse(&self.partial, id)?;
        self.partial.clear();
        Ok(reply)
    }
    async fn request(
        &mut self,
        body: &Value,
        budget: &mut usize,
        discovery: &mut Discovery,
    ) -> Result<Value> {
        self.send(body).await?;
        for _ in 0..64 {
            match self.receive(Some(&body["id"]), budget).await? {
                Reply::Ping(pong) => self.send(&pong).await?,
                Reply::Notification(method) => discovery.notify(&method),
                Reply::Result(result) => return Ok(result),
            }
        }
        bail!("too many MCP notifications")
    }
}

pub(super) enum Reply {
    Ping(Value),
    Notification(String),
    Result(Value),
}
pub(super) fn parse(data: &[u8], id: Option<&Value>) -> Result<Reply> {
    let mut msg: Value =
        serde_json::from_slice(data).map_err(|_| anyhow::anyhow!("invalid MCP response"))?;
    ensure!(msg["jsonrpc"] == "2.0", "invalid JSON-RPC version");
    if let Some(method) = msg.get("method") {
        ensure!(
            method.is_string() && msg.get("result").is_none() && msg.get("error").is_none(),
            "invalid MCP message"
        );
        if msg.get("id").is_none() {
            return Ok(Reply::Notification(method.as_str().unwrap().to_owned()));
        }
        ensure!(
            method == "ping" && (msg["id"].is_string() || msg["id"].is_i64()),
            "unsupported MCP server request"
        );
        return Ok(Reply::Ping(
            json!({"jsonrpc":"2.0","id":msg["id"],"result":{}}),
        ));
    }
    ensure!(Some(&msg["id"]) == id, "MCP response id mismatch");
    ensure!(
        msg.get("error").is_none() && msg["result"].is_object(),
        "MCP request failed"
    );
    Ok(Reply::Result(msg["result"].take()))
}

enum Transport {
    Stdio(Stdio),
    Http(Http),
}

pub(super) struct Rpc {
    transport: Transport,
    id: u64,
    remaining: usize,
    capabilities: Value,
    pub(super) discovery: Discovery,
}
impl Rpc {
    pub(super) async fn start(cfg: &Config) -> Result<Self> {
        let transport = if cfg.url.is_some() {
            Transport::Http(Http::new(cfg)?)
        } else {
            Transport::Stdio(Stdio::start(cfg)?)
        };
        let mut rpc = Self {
            transport,
            id: 0,
            remaining: WIRE_CAP,
            capabilities: Value::Null,
            discovery: Default::default(),
        };
        let mut init = rpc
            .request(
                "initialize",
                json!({
                    "protocolVersion":PROTOCOLS[0],"capabilities":{},
                    "clientInfo":{"name":"clavis-local","version":env!("CARGO_PKG_VERSION")}
                }),
            )
            .await?;
        let version = init["protocolVersion"]
            .as_str()
            .filter(|s| PROTOCOLS.contains(s))
            .context("unsupported MCP protocol")?;
        let notify = json!({"jsonrpc":"2.0","method":"notifications/initialized"});
        match &mut rpc.transport {
            Transport::Stdio(io) => io.send(&notify).await?,
            Transport::Http(io) => {
                ensure!(version != "2024-11-05", "HTTP MCP version incompatible");
                io.protocol = Some(version.to_owned());
                io.notify(&notify).await?;
            }
        }
        rpc.discovery.protocol = version.to_owned();
        rpc.capabilities = init["capabilities"].take();
        Ok(rpc)
    }
    pub(super) fn ready(&mut self) -> bool {
        self.remaining = WIRE_CAP;
        match &mut self.transport {
            Transport::Stdio(io) => matches!(io.job.0.try_wait(), Ok(None)),
            Transport::Http(_) => true,
        }
    }
    pub(super) async fn request(&mut self, method: &str, params: Value) -> Result<Value> {
        if let Some((capability, _)) = method.split_once('/') {
            ensure!(
                self.capabilities[capability].is_object(),
                "MCP server lacks required capability"
            );
        }
        self.id = self.id.checked_add(1).context("RPC id exhausted")?;
        let body = json!({"jsonrpc":"2.0","method":method,"params":params,"id":self.id});
        match &mut self.transport {
            Transport::Stdio(io) => {
                io.request(&body, &mut self.remaining, &mut self.discovery)
                    .await
            }
            Transport::Http(io) => {
                io.request(&body, &mut self.remaining, &mut self.discovery)
                    .await
            }
        }
    }
    pub(super) async fn idle_message(&mut self, budget: &mut usize) -> Result<Reply> {
        match &mut self.transport {
            Transport::Stdio(io) => io.receive(None, budget).await,
            Transport::Http(_) => std::future::pending().await,
        }
    }

    pub(super) async fn idle_pong(&mut self, body: &Value) -> Result<()> {
        if let Transport::Stdio(io) = &mut self.transport {
            io.send(body).await?;
        }
        Ok(())
    }

    pub(super) async fn finish(self) {
        if let Transport::Stdio(mut io) = self.transport {
            drop(io.stdin);
            drop(io.reader);
            let _ =
                tokio::time::timeout(std::time::Duration::from_millis(200), io.job.0.wait()).await;
        }
    }
}
