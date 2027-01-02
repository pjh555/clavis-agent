//! Asynchronous model port. The caller owns the conversation, authorization,
//! and task lifetime. Dropping `complete` drops the in-flight HTTP request.
mod reply;
mod request;
mod web;

pub use web::Web;

use std::{
    sync::Mutex,
    time::{Duration, Instant},
};

use anyhow::{Result, anyhow, bail, ensure};
use reqwest::{
    Client, Url,
    header::{AUTHORIZATION, HeaderValue},
    redirect, retry,
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use tokio::sync::mpsc::Sender;

#[derive(Deserialize, Serialize, Clone, Copy, Default, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
enum Style {
    #[default]
    Chat,
    Responses,
    Messages,
}

#[derive(Deserialize, Default)]
#[serde(default)]
struct Settings {
    base_url: String,
    model: String,
    provider: String,
    api_style: Style,
    api_key: String,
    api_key_env: String,
    timeout: Option<u64>,
    max_tokens: Option<u32>,
    temperature: Option<f64>,
    stream: Option<bool>,
    deepseek: Value,
}

#[derive(Default)]
struct Health {
    failures: u32,
    until: Option<Instant>,
}

impl Health {
    fn cooling(&self) -> bool {
        self.until.is_some_and(|time| time > Instant::now())
    }
    fn failure(&mut self) {
        self.failures = self.failures.saturating_add(1);
        if self.failures >= 3 {
            self.until = Some(Instant::now() + Duration::from_secs(30));
        }
    }
}

struct Provider {
    settings: Settings,
    deepseek: bool,
    url: Url,
    credential: Option<HeaderValue>,
    health: Mutex<Health>,
}

impl Provider {
    fn parse(v: &Value) -> Result<Self> {
        let mut cfg: Settings = serde_json::from_value(v.clone())
            .map_err(|_| anyhow!("invalid model configuration"))?;
        ensure!(!cfg.model.trim().is_empty(), "model name is required");
        ensure!(
            (1..=3600).contains(&cfg.timeout.unwrap_or(120)),
            "invalid model timeout"
        );
        ensure!(cfg.max_tokens != Some(0), "invalid max_tokens");
        let mut url = Url::parse(&cfg.base_url).map_err(|_| anyhow!("invalid model base_url"))?;
        ensure!(
            matches!(url.scheme(), "https" | "http")
                && url.host().is_some()
                && url.password().is_none()
                && url.username().is_empty()
                && url.query().is_none()
                && url.fragment().is_none(),
            "model base_url must be an HTTP(S) URL without credentials, query, or fragment"
        );
        let deepseek = cfg.provider.eq_ignore_ascii_case("deepseek")
            || url.host_str() == Some("api.deepseek.com");
        let base = url.path().trim_end_matches('/');
        let path = match cfg.api_style {
            Style::Chat => format!("{base}/chat/completions"),
            Style::Responses if deepseek => format!("{}/responses", base.trim_end_matches("/v1")),
            Style::Responses => format!("{base}/responses"),
            Style::Messages if deepseek => {
                let root = base.trim_end_matches("/v1").trim_end_matches("/anthropic");
                format!("{root}/anthropic/v1/messages")
            }
            Style::Messages => format!("{}/v1/messages", base.trim_end_matches("/v1")),
        };
        url.set_path(&path);

        let key = if cfg.api_key_env.is_empty() {
            std::mem::take(&mut cfg.api_key)
        } else {
            cfg.api_key.clear();
            std::env::var(&cfg.api_key_env)
                .ok()
                .filter(|s| !s.trim().is_empty())
                .ok_or_else(|| anyhow!("model API key environment variable is missing"))?
        };
        let credential = if key.is_empty() {
            None
        } else {
            let header = if cfg.api_style == Style::Messages {
                key
            } else {
                format!("Bearer {key}")
            };
            let mut value =
                HeaderValue::from_str(&header).map_err(|_| anyhow!("invalid model API key"))?;
            value.set_sensitive(true);
            Some(value)
        };
        Ok(Self {
            settings: cfg,
            deepseek,
            url,
            credential,
            health: Mutex::default(),
        })
    }

    async fn run(
        &self,
        client: &Client,
        messages: &[Value],
        tools: &[Value],
        tx: &Sender<String>,
        started: &mut bool,
    ) -> Result<Value> {
        let body = self.body(messages, tools)?;
        let mut req = client
            .post(self.url.clone())
            .json(&body)
            .timeout(Duration::from_secs(self.settings.timeout.unwrap_or(120)));
        let messages_api = self.settings.api_style == Style::Messages;
        if messages_api {
            req = req.header("anthropic-version", "2023-06-01");
        }
        if let Some(credential) = &self.credential {
            let name = if messages_api {
                "x-api-key"
            } else {
                AUTHORIZATION.as_str()
            };
            req = req.header(name, credential.clone());
        }
        let res = req.send().await.map_err(network_error)?;
        ensure!(
            res.status().is_success(),
            "model HTTP {}",
            res.status().as_u16()
        );
        reply::read(res, self.settings.api_style, tx, started).await
    }
}

// Do not include raw reqwest errors or provider bodies in exported errors.
// Either can contain sensitive URLs, prompts, server echoes or auth details.
fn network_error(e: reqwest::Error) -> anyhow::Error {
    if e.is_timeout() {
        anyhow!("model request timed out")
    } else {
        anyhow!("model transport error")
    }
}

/// Ordered providers share the connection pool and keep independent circuit breakers.
pub struct Models {
    client: Client,
    providers: Vec<Provider>,
}

impl Models {
    /// Accept the agent's full configuration. An empty config is offline.
    pub fn from_config(cfg: &Value) -> Result<Self> {
        let mut providers = vec![];
        if cfg["enabled"] != false {
            if let Some(list) = cfg["models"].get("providers") {
                for item in list
                    .as_array()
                    .ok_or_else(|| anyhow!("models.providers must be an array"))?
                {
                    if item["enabled"] != false {
                        providers.push(Provider::parse(item)?);
                    }
                }
            } else {
                if cfg["model"].as_str().is_some_and(|s| !s.trim().is_empty()) {
                    providers.push(Provider::parse(cfg)?);
                }
                if cfg["fallback"]["enabled"] == true {
                    providers.push(Provider::parse(&cfg["fallback"])?);
                }
            }
        }
        let client = Client::builder()
            .redirect(redirect::Policy::none())
            .retry(retry::never())
            .connect_timeout(Duration::from_secs(10))
            .build()
            .map_err(|_| anyhow!("model HTTP initialization failed"))?;
        Ok(Self { client, providers })
    }

    /// Compare all configured model identifiers, including fallback providers.
    /// The host cannot infer which weights a remote alias serves.
    pub fn distinct_from(&self, other: &Self) -> bool {
        !self.providers.is_empty()
            && !other.providers.is_empty()
            && self.providers.iter().all(|a| {
                other
                    .providers
                    .iter()
                    .all(|b| a.settings.model != b.settings.model)
            })
    }

    /// No hostnames, API keys, raw errors or prompts.
    pub fn status(&self) -> Value {
        let providers: Vec<_> = self
            .providers
            .iter()
            .map(|p| {
                let health = p.health.lock().unwrap();
                json!({
                    "model": p.settings.model,
                    "api_style": p.settings.api_style,
                    "failures": health.failures,
                    "cooling_down": health.cooling()
                })
            })
            .collect();
        json!({"configured":!providers.is_empty(),"providers":providers})
    }

    /// Input and output use chat-completions message and function-call shapes.
    /// Drain the delta receiver concurrently. Closing it cancels the request.
    pub async fn complete(
        &self,
        messages: Vec<Value>,
        tools: Vec<Value>,
        delta: Sender<String>,
    ) -> Result<Value> {
        ensure!(!self.providers.is_empty(), "no model configured");
        let mut failure = anyhow!("all models cooling down");
        for provider in &self.providers {
            if provider.health.lock().unwrap().cooling() {
                continue;
            }
            let mut started = false;
            let result = tokio::select! {
                biased;
                _ = delta.closed() => bail!("model request cancelled"),
                result = provider.run(&self.client, &messages, &tools, &delta, &mut started) => result
            };
            let mut health = provider.health.lock().unwrap();
            match result {
                Ok(message) => {
                    *health = Health::default();
                    return Ok(message);
                }
                Err(error) => {
                    if delta.is_closed() {
                        bail!("model request cancelled");
                    }
                    health.failure();
                    // Even a tool-only partial response is an irreversible boundary.
                    if started {
                        return Err(error);
                    }
                    failure = error;
                }
            }
        }
        Err(failure)
    }
}
