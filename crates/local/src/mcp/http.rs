//! Streamable HTTP client for POST responses. No transparent retry, redirects,
//! browser cookies or credentials from the MCP service itself.
use super::{
    Config, WIRE_CAP,
    oauth::OAuth,
    pool::Discovery,
    rpc::{self, Reply},
};
use anyhow::{Context, Result, bail, ensure};
use reqwest::{
    Client, Response, StatusCode, Url,
    header::{self, HeaderValue},
};
use serde_json::Value;
use std::net::IpAddr;

pub(super) fn endpoint(raw: &str) -> Result<Url> {
    let url = Url::parse(raw).map_err(|_| anyhow::anyhow!("invalid MCP URL"))?;
    let loopback = url.host_str().is_some_and(|h| {
        h == "localhost"
            || h.trim_matches(['[', ']'])
                .parse::<IpAddr>()
                .is_ok_and(|ip| ip.is_loopback())
    });
    ensure!(
        (url.scheme() == "https" || url.scheme() == "http" && loopback)
            && url.host_str().is_some()
            && url.username().is_empty()
            && url.password().is_none()
            && url.fragment().is_none(),
        "MCP requires HTTPS or loopback HTTP and no embedded credentials"
    );
    Ok(url)
}

pub(super) struct Http {
    client: Client,
    url: Url,
    bearer: Option<HeaderValue>,
    oauth: Option<Box<OAuth>>,
    session: Option<HeaderValue>,
    pub(super) protocol: Option<String>,
}
impl Http {
    pub(super) fn new(cfg: &Config) -> Result<Self> {
        let url = endpoint(cfg.url.as_deref().context("missing MCP URL")?)?;
        let bearer = if let Some(name) = &cfg.bearer_token_env {
            let raw = std::env::var(name).context("MCP bearer credential missing")?;
            ensure!(
                !raw.is_empty() && raw.len() <= 8192 && raw.bytes().all(|c| c.is_ascii_graphic()),
                "invalid MCP bearer credential"
            );
            let mut value = HeaderValue::from_str(&format!("Bearer {raw}"))?;
            value.set_sensitive(true);
            Some(value)
        } else {
            None
        };
        let client = Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .no_proxy()
            .build()?;
        Ok(Self {
            client,
            url,
            bearer,
            oauth: cfg.oauth.as_ref().map(OAuth::new).map(Box::new),
            session: None,
            protocol: None,
        })
    }
    async fn post(&mut self, body: &Value) -> Result<Response> {
        let data = serde_json::to_vec(body)?;
        ensure!(data.len() <= WIRE_CAP, "MCP request too large");
        let mut req = self
            .client
            .post(self.url.clone())
            .header(header::ACCEPT, "application/json, text/event-stream")
            .header(header::CONTENT_TYPE, "application/json")
            .body(data);
        if let Some(flow) = &mut self.oauth {
            req = req.header(
                header::AUTHORIZATION,
                flow.authorization(&self.client, &self.url).await?,
            );
        } else if let Some(value) = &self.bearer {
            req = req.header(header::AUTHORIZATION, value);
        }
        if let Some(id) = &self.session {
            req = req.header("mcp-session-id", id);
        }
        if let Some(v) = &self.protocol {
            req = req.header("mcp-protocol-version", v);
        }
        let res = req
            .send()
            .await
            .map_err(|_| anyhow::anyhow!("MCP HTTP transport failed, outcome unknown"))?;
        ensure!(
            res.status().is_success(),
            "MCP HTTP status {}",
            res.status().as_u16()
        );
        Ok(res)
    }
    pub(super) async fn notify(&mut self, body: &Value) -> Result<()> {
        let res = self.post(body).await?;
        ensure!(
            res.status() == StatusCode::ACCEPTED,
            "MCP notification not acknowledged"
        );
        Ok(())
    }
    pub(super) async fn request(
        &mut self,
        body: &Value,
        budget: &mut usize,
        discovery: &mut Discovery,
    ) -> Result<Value> {
        let mut res = self.post(body).await?;
        if let Some(header) = res.headers().get("mcp-session-id") {
            ensure!(
                !header.is_empty()
                    && header.as_bytes().len() <= 1024
                    && header.as_bytes().iter().all(u8::is_ascii_graphic),
                "invalid MCP session id"
            );
            if self.protocol.is_none() {
                let mut header = header.clone();
                header.set_sensitive(true);
                self.session = Some(header);
            } else {
                ensure!(
                    self.session.as_ref() == Some(header),
                    "MCP session changed unexpectedly"
                );
            }
        }
        let mime = res
            .headers()
            .get(header::CONTENT_TYPE)
            .and_then(|v| v.to_str().ok())
            .and_then(|v| v.split(';').next())
            .unwrap_or_default()
            .trim()
            .to_ascii_lowercase();
        ensure!(
            matches!(mime.as_str(), "application/json" | "text/event-stream"),
            "invalid MCP response content type"
        );
        let mut bytes = Vec::new();
        let mut events = Events::default();
        while let Some(chunk) = res
            .chunk()
            .await
            .map_err(|_| anyhow::anyhow!("MCP HTTP response interrupted"))?
        {
            ensure!(chunk.len() <= *budget, "MCP response too large");
            *budget -= chunk.len();
            if mime == "application/json" {
                bytes.extend_from_slice(&chunk);
            } else {
                for &byte in &chunk {
                    if let Some(data) = events.push(byte)? {
                        match rpc::parse(&data, Some(&body["id"]))? {
                            Reply::Result(result) => return Ok(result),
                            Reply::Ping(pong) => self.notify(&pong).await?,
                            Reply::Notification(method) => discovery.notify(&method),
                        }
                    }
                }
            }
        }
        if mime == "application/json"
            && let Reply::Result(result) = rpc::parse(&bytes, Some(&body["id"]))?
        {
            return Ok(result);
        }
        bail!("MCP response did not include request result")
    }
}

#[derive(Default)]
struct Events {
    line: Vec<u8>,
    data: Vec<u8>,
    after_cr: bool,
    count: usize,
}
impl Events {
    fn push(&mut self, byte: u8) -> Result<Option<Vec<u8>>> {
        let was_cr = std::mem::replace(&mut self.after_cr, byte == b'\r');
        if byte == b'\n' && was_cr {
            return Ok(None);
        }
        if !matches!(byte, b'\r' | b'\n') {
            self.line.push(byte);
        } else if self.line.is_empty() {
            if !self.data.is_empty() {
                self.count += 1;
                ensure!(self.count <= 64, "too many MCP events");
                return Ok(Some(std::mem::take(&mut self.data)));
            }
        } else {
            if let Some(part) = self.line.strip_prefix(b"data:") {
                if !self.data.is_empty() {
                    self.data.push(b'\n');
                }
                self.data
                    .extend_from_slice(part.strip_prefix(b" ").unwrap_or(part));
            }
            self.line.clear();
        }
        Ok(None)
    }
}
