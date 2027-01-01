//! Only the host allowlist can grant access. Discovery refines descriptions,
//! never capabilities. A single in-flight request owns the connection so
//! interruption or timeout automatically retires that connection.
mod http;
mod oauth;
mod pool;
mod prompts;
mod rpc;

use crate::{process::DEADLINE, spec};
use anyhow::{Context, Result, ensure};
use rpc::Rpc;
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, HashSet},
    path::Path,
    time::Duration,
};
use tokio::time::timeout;

const PAGE_LIMIT: u8 = 16;
const WIRE_CAP: usize = 512 * 1024;
const IDLE: Duration = Duration::from_secs(120);
const PROTOCOLS: [&str; 4] = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"];

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Config {
    enabled: bool,
    transport: Option<String>,
    command: Option<String>,
    #[serde(default)]
    args: Vec<String>,
    #[serde(default)]
    env: BTreeMap<String, String>,
    url: Option<String>,
    #[serde(alias = "bearer_token_env_var")]
    bearer_token_env: Option<String>,
    oauth: Option<oauth::Settings>,
    persistent: Option<bool>,
    #[serde(default)]
    tools: Vec<String>,
    #[serde(default)]
    resources: Vec<String>,
    #[serde(default)]
    resource_templates: Vec<String>,
    #[serde(default)]
    prompts: BTreeMap<String, prompts::Policy>,
    #[serde(default, rename = "inputSchemas")]
    input_schemas: BTreeMap<String, Value>,
}
impl Config {
    fn persistent(&self) -> bool {
        self.persistent.unwrap_or(self.url.is_some())
    }
    fn transport(&self) -> &'static str {
        if self.url.is_some() {
            "streamable_http"
        } else {
            "stdio"
        }
    }
    fn validate(&self, name: &str) -> Result<()> {
        ensure!(
            self.enabled && valid_label(name) && !name.ends_with('_') && name.len() <= 56,
            "invalid MCP server id"
        );
        if let Some(url) = &self.url {
            let resource = http::endpoint(url)?;
            if let Some(settings) = &self.oauth {
                ensure!(
                    self.bearer_token_env.is_none(),
                    "choose either MCP bearer or OAuth credentials"
                );
                settings.validate(&resource)?;
            }
            ensure!(
                self.command.is_none()
                    && self.args.is_empty()
                    && self.env.is_empty()
                    && self.transport.as_deref().is_none_or(|v| matches!(
                        v,
                        "http" | "streamable_http" | "streamable-http"
                    )),
                "conflicting HTTP MCP configuration"
            );
            if let Some(key) = &self.bearer_token_env {
                ensure!(
                    !key.is_empty()
                        && key.len() <= 128
                        && key.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_'),
                    "invalid credential variable name"
                );
            }
        } else {
            ensure!(
                self.command
                    .as_deref()
                    .is_some_and(|s| Path::new(s).is_absolute())
                    && self.bearer_token_env.is_none()
                    && self.oauth.is_none()
                    && self.transport.as_deref().is_none_or(|v| v == "stdio"),
                "MCP requires an absolute executable and a valid transport"
            );
        }
        ensure!(
            !self.resource_templates.is_empty()
                || !self.tools.is_empty()
                || !self.resources.is_empty()
                || !self.prompts.is_empty(),
            "missing MCP allowlist"
        );
        ensure!(
            self.resource_templates.len() <= 64
                && self.tools.len() <= 64
                && self.resources.len() <= 64
                && self.prompts.len() <= 64,
            "too many MCP tools, resources or prompts"
        );
        for (i, tool) in self.tools.iter().enumerate() {
            ensure!(
                valid_label(tool)
                    && name.len() + tool.len() + 7 <= 64
                    && !self.tools[..i].contains(tool),
                "invalid or duplicate MCP tool name"
            );
        }
        for (i, template) in self.resource_templates.iter().enumerate() {
            let head = template
                .strip_suffix("/{key}")
                .context("expected MCP template ending in /{key}")?;
            ensure!(
                head.len() <= 3967
                    && head
                        .split_once("://")
                        .is_some_and(|(scheme, base)| !scheme.is_empty() && !base.is_empty())
                    && head
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || b":/-_.".contains(&b))
                    && !self.resource_templates[..i].contains(template),
                "invalid or duplicate MCP template"
            );
        }
        for (i, uri) in self.resources.iter().enumerate() {
            ensure!(
                uri.len() <= 4096
                    && uri.contains(':')
                    && !uri.chars().any(|c| c.is_control() || c.is_whitespace())
                    && !self.resources[..i].contains(uri),
                "invalid or duplicate MCP resource URI"
            );
        }
        for (tool, input) in &self.input_schemas {
            ensure!(
                self.tools.contains(tool)
                    && input["type"] == "object"
                    && input.get("additionalProperties").is_none_or(|v| v == false),
                "MCP inputSchemas must refer to allowed tools and use closed objects"
            );
        }
        Ok(())
    }
}
struct Server {
    cfg: Config,
    pool: pool::Pool,
}
pub(crate) struct Servers {
    entries: BTreeMap<String, Server>,
    prompt_specs: Vec<Value>,
}

fn valid_label(name: &str) -> bool {
    !name.is_empty()
        && !name.contains("__")
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
}

impl crate::Local {
    /// Preflight a concrete MCP target without opening a connection.
    /// This is safe to call for every local action during plan validation.
    pub fn validate_mcp_call(&self, name: &str, args: &Value) -> Result<()> {
        if name.starts_with("mcp_") {
            self.servers.prepare(name, args)?;
        }
        Ok(())
    }
}
impl Servers {
    pub(crate) fn new(config: &Value) -> Result<Self> {
        let mut servers = BTreeMap::new();
        let cfg = &config["mcp"];
        if cfg["enabled"] == true
            && let Some(map) = cfg["servers"].as_object()
        {
            for (name, value) in map {
                if value["enabled"] != true
                    || (value["tools"].is_null()
                        && value["resources"].is_null()
                        && value["resource_templates"].is_null()
                        && value["prompts"].is_null())
                {
                    continue;
                }
                let cfg: Config = serde_json::from_value(value.clone())
                    .map_err(|_| anyhow::anyhow!("invalid MCP configuration"))?;
                cfg.validate(name)?;
                ensure!(servers.len() < 64, "too many MCP servers");
                servers.insert(
                    name.clone(),
                    Server {
                        cfg,
                        pool: pool::Pool::default(),
                    },
                );
            }
        }
        Ok(Self {
            prompt_specs: prompts::specs(&servers)?,
            entries: servers,
        })
    }
    pub(crate) fn status(&self) -> Value {
        Value::Array(self.entries.iter().map(|(name,s)|json!({
            "name":name,"enabled":true,"transport":s.cfg.transport(),"tool_count":s.cfg.tools.len(),
            "resource_template_count":s.cfg.resource_templates.len(),"resource_count":s.cfg.resources.len(),"prompt_count":s.cfg.prompts.len(),"persistent":s.cfg.persistent()
        })).collect())
    }
    pub(crate) fn tools(&self, out: &mut Vec<Value>) {
        let names: Vec<_> = self
            .entries
            .iter()
            .filter(|(_, s)| !s.cfg.tools.is_empty())
            .map(|(n, _)| n)
            .collect();
        if !names.is_empty() {
            out.push(spec(
                "mcp_list_tools",
                "Discover permitted tools and input schemas on a configured server.",
                "mcp",
                "write",
                json!({"server":{"type":"string","enum":names}}),
                &["server"],
            ));
        }
        let names: Vec<_> = self
            .entries
            .iter()
            .filter(|(_, s)| !s.cfg.resources.is_empty() || !s.cfg.resource_templates.is_empty())
            .map(|(n, _)| n)
            .collect();
        if !names.is_empty() {
            let fixed: Vec<_> = self
                .entries
                .iter()
                .filter(|(_, s)| !s.cfg.resources.is_empty())
                .map(|(n, _)| n)
                .collect();
            if !fixed.is_empty() {
                out.push(spec(
                    "mcp_list_resources",
                    "List permitted resource URIs on a configured server.",
                    "mcp",
                    "write",
                    json!({"server":{"type":"string","enum":fixed}}),
                    &["server"],
                ));
            }
            out.push(spec("mcp_read_resource","Read a single explicitly permitted resource URI.","mcp","write",
                json!({"server":{"type":"string","enum":names},"uri":{"type":"string","maxLength":4096}}),&["server","uri"]));
        }
        let templates: Vec<_> = self
            .entries
            .iter()
            .filter(|(_, s)| !s.cfg.resource_templates.is_empty())
            .map(|(n, _)| n)
            .collect();
        if !templates.is_empty() {
            out.push(spec("mcp_list_resource_templates","List permitted URI templates. Replace {key} with 1-128 ASCII letters, digits, _ or - and pass the URI to mcp_read_resource.","mcp","write",json!({"server":{"type":"string","enum":templates}}),&["server"]));
        }
        out.extend_from_slice(&self.prompt_specs);
        for (name, server) in &self.entries {
            for tool in &server.cfg.tools {
                let schema = server.cfg.input_schemas.get(tool).cloned().unwrap_or_else(
                    || json!({"type":"object","properties":{},"additionalProperties":true}),
                );
                out.push(json!({"name":format!("mcp__{name}__{tool}"),
                "description":format!("Call {tool} on {name}. Use mcp_list_tools to inspect its schema first."),
                "permission":"mcp","risk":"write","parameters":schema}));
            }
        }
    }
    fn prepare(&self, name: &str, args: &Value) -> Result<(&Server, &'static str, Value)> {
        let fields = args
            .as_object()
            .context("MCP arguments must be an object")?;
        let (server_name, tool) = match name {
            "mcp_get_prompt" => {
                ensure!(
                    fields
                        .keys()
                        .all(|k| matches!(k.as_str(), "server" | "name" | "arguments")),
                    "invalid MCP arguments"
                );
                (args["server"].as_str().context("missing server")?, None)
            }
            "mcp_list_resource_templates"
            | "mcp_list_tools"
            | "mcp_list_resources"
            | "mcp_read_resource"
            | "mcp_list_prompts" => {
                let count = if name == "mcp_read_resource" { 2 } else { 1 };
                ensure!(fields.len() == count, "invalid MCP arguments");
                (args["server"].as_str().context("missing server")?, None)
            }
            _ => {
                let (server, tool) = name
                    .strip_prefix("mcp__")
                    .and_then(|s| s.split_once("__"))
                    .context("unknown tool")?;
                (server, Some(tool))
            }
        };
        let server = self
            .entries
            .get(server_name)
            .context("MCP server not enabled")?;
        let (method, params) = match (tool, name) {
            (Some(tool), _) => {
                ensure!(
                    server.cfg.tools.iter().any(|t| t == tool),
                    "MCP tool not allowed"
                );
                ("tools/call", json!({"name":tool,"arguments":args}))
            }
            (None, "mcp_list_prompts") => {
                ensure!(!server.cfg.prompts.is_empty(), "MCP prompts not allowed");
                ("prompts/list", json!({}))
            }
            (None, "mcp_get_prompt") => {
                let name = args["name"].as_str().context("missing MCP prompt name")?;
                let policy = server
                    .cfg
                    .prompts
                    .get(name)
                    .context("MCP prompt not allowed")?;
                ("prompts/get", policy.parameters(args)?)
            }
            (None, "mcp_list_resource_templates") => {
                ensure!(
                    !server.cfg.resource_templates.is_empty(),
                    "MCP templates not allowed"
                );
                ("resources/templates/list", json!({}))
            }
            (None, "mcp_list_resources") => {
                ensure!(
                    !server.cfg.resources.is_empty(),
                    "MCP resources not allowed"
                );
                ("resources/list", json!({}))
            }
            (None, "mcp_read_resource") => {
                let uri = args["uri"].as_str().context("missing URI")?;
                ensure!(
                    server.cfg.resources.iter().any(|u| u == uri)
                        || server.cfg.resource_templates.iter().any(|t| {
                            t.strip_suffix("{key}")
                                .and_then(|prefix| uri.strip_prefix(prefix))
                                .is_some_and(|key| {
                                    (1..=128).contains(&key.len())
                                        && key.bytes().all(|b| {
                                            b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_')
                                        })
                                })
                        }),
                    "MCP resource not allowed"
                );
                ("resources/read", json!({"uri":uri}))
            }
            (None, _) => {
                ensure!(!server.cfg.tools.is_empty(), "MCP tools not allowed");
                ("tools/list", json!({}))
            }
        };
        ensure!(
            serde_json::to_vec(&params)?.len() + 128 <= WIRE_CAP,
            "MCP request too large"
        );
        Ok((server, method, params))
    }
    pub(crate) async fn call(&self, session: &str, name: &str, args: Value) -> Result<Value> {
        let (server, method, params) = self.prepare(name, &args)?;
        timeout(DEADLINE, server.invoke(session, method, params))
            .await
            .context("MCP timeout, outcome unknown")?
    }
}
impl Server {
    async fn invoke(&self, session: &str, method: &str, params: Value) -> Result<Value> {
        if !self.cfg.persistent() || session.is_empty() {
            let mut rpc = Rpc::start(&self.cfg).await?;
            let result = self.run(&mut rpc, method, params).await?;
            rpc.finish().await;
            return Ok(result);
        }
        self.pool.invoke(self, session, method, params).await
    }
    async fn run(&self, rpc: &mut Rpc, method: &str, params: Value) -> Result<Value> {
        match method {
            "prompts/get" => prompts::project(&rpc.request(method, params).await?),
            "resources/templates/list" | "tools/list" | "resources/list" | "prompts/list" => {
                let before = rpc.discovery.clone();
                let mut list = self.discover(rpc, method).await?;
                if matches!(method, "prompts/list" | "resources/templates/list") {
                    list["untrusted"] = json!(true);
                }
                rpc.discovery.listed(method, &before, &mut list);
                Ok(list)
            }
            "resources/read" => {
                let result = rpc.request(method, params.clone()).await?;
                let contents = result["contents"]
                    .as_array()
                    .context("missing MCP resource contents")?;
                ensure!(
                    !contents.is_empty()
                        && contents.iter().all(|c| c["uri"] == params["uri"]
                            && (c["text"].is_string() ^ c["blob"].is_string())),
                    "invalid MCP resource or mismatched URI"
                );
                Ok(result)
            }
            _ => {
                let result = rpc.request(method, params).await?;
                ensure!(
                    result.get("isError").is_none_or(|v| v == false),
                    "MCP tool reported failure"
                );
                let content = result["content"]
                    .as_array()
                    .context("missing MCP content")?;
                ensure!(
                    content.iter().all(|item| item["type"].is_string()
                        && (item["type"] != "text" || item["text"].is_string())),
                    "malformed MCP content"
                );
                Ok(result)
            }
        }
    }
    async fn discover(&self, rpc: &mut Rpc, method: &str) -> Result<Value> {
        let (field, key) = match method {
            "tools/list" => ("tools", "name"),
            "resources/list" => ("resources", "uri"),
            "resources/templates/list" => ("resourceTemplates", "uriTemplate"),
            "prompts/list" => ("prompts", "name"),
            _ => anyhow::bail!("unknown MCP list"),
        };
        let mut items = vec![];
        let mut cursors = HashSet::new();
        let mut seen = HashSet::new();
        let mut params = json!({});
        for _ in 0..PAGE_LIMIT {
            let result = rpc.request(method, params).await?;
            for item in result[field].as_array().context("missing MCP list")? {
                let name = item[key].as_str().context("missing MCP item id")?;
                let desc = item["description"].as_str().unwrap_or_default();
                if field == "resourceTemplates" {
                    if !self.cfg.resource_templates.iter().any(|t| t == name) {
                        continue;
                    }
                    items.push(json!({"uriTemplate":name,"name":item["name"].as_str().unwrap_or_default(),"description":desc,"mimeType":item["mimeType"].as_str()}));
                } else if field == "prompts" {
                    let Some(policy) = self.cfg.prompts.get(name) else {
                        continue;
                    };
                    items.push(policy.describe(item)?);
                } else if field == "tools" {
                    if !self.cfg.tools.iter().any(|tool| tool == name) {
                        continue;
                    }
                    let schema = &item["inputSchema"];
                    ensure!(schema["type"] == "object", "invalid MCP input schema");
                    let schema = self.cfg.input_schemas.get(name).unwrap_or(schema);
                    items.push(json!({"name":name,"description":desc,"inputSchema":schema}));
                } else {
                    if !self.cfg.resources.iter().any(|uri| uri == name) {
                        continue;
                    }
                    items.push(json!({"uri":name,"name":item["name"].as_str().unwrap_or_default(),"description":desc,"mimeType":item["mimeType"].as_str()}));
                }
                ensure!(seen.insert(name.to_owned()), "duplicate MCP definition");
            }
            if result["nextCursor"].is_null() {
                return Ok(json!({(field):items,"truncated":false}));
            }
            let cursor = result["nextCursor"]
                .as_str()
                .context("invalid MCP cursor")?;
            ensure!(
                !cursor.is_empty() && cursor.len() <= 4096 && cursors.insert(cursor.to_owned()),
                "invalid or repeated MCP cursor"
            );
            params = json!({"cursor":cursor});
        }
        Ok(json!({(field):items,"truncated":true}))
    }
}
