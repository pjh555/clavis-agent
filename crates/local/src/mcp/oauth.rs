//! Explicit machine credentials only. Never follow discovery URLs returned
//! by an MCP service or pass its bearer token to the authorization server.
use super::http::endpoint;
use anyhow::{Context, Result, anyhow, ensure};
use reqwest::{
    Client, Url,
    header::{self, HeaderValue},
};
use serde::Deserialize;
use std::time::Duration;
use tokio::time::Instant;

#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Settings {
    grant_type: Option<String>,
    token_endpoint: String,
    client_id_env: String,
    client_secret_env: String,
    scope: Option<String>,
}
impl Settings {
    pub(super) fn validate(&self, resource: &Url) -> Result<()> {
        let target = endpoint(&self.token_endpoint)?;
        ensure!(
            target != *resource && target.query().is_none() && resource.query().is_none(),
            "OAuth requires distinct token and resource URLs with no query parameters"
        );
        ensure!(
            self.grant_type
                .as_deref()
                .is_none_or(|s| s == "client_credentials"),
            "unsupported MCP OAuth grant"
        );
        ensure!(
            self.client_id_env != self.client_secret_env,
            "OAuth variable names must be distinct"
        );
        for var in [&self.client_id_env, &self.client_secret_env] {
            ensure!(
                !var.is_empty()
                    && var.len() <= 128
                    && var.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_'),
                "invalid OAuth credential variable name"
            );
        }
        if let Some(scope) = &self.scope {
            ensure!(
                scope.len() <= 1024
                    && scope.split(' ').all(|s| !s.is_empty()
                        && s.bytes()
                            .all(|b| b.is_ascii_graphic() && b != b'"' && b != b'\\')),
                "invalid OAuth scope"
            );
        }
        Ok(())
    }
}
pub(super) struct OAuth {
    cfg: Settings,
    cached: Option<(Instant, HeaderValue)>,
}
#[derive(Deserialize)]
struct Token {
    access_token: String,
    token_type: String,
    expires_in: Option<u64>,
}
// RFC 6749 §2.3.1 encodes each component before HTTP Basic authentication.
fn credential(key: &str) -> Result<String> {
    let raw = std::env::var(key).map_err(|_| anyhow!("MCP OAuth credentials unavailable"))?;
    ensure!(
        !raw.is_empty() && raw.len() <= 4096 && !raw.chars().any(char::is_control),
        "invalid OAuth credential"
    );
    let mut url = Url::parse("https://encoding.invalid/")?;
    url.query_pairs_mut().append_pair("x", &raw);
    Ok(url
        .query()
        .and_then(|s| s.strip_prefix("x="))
        .context("OAuth credential encoding failed")?
        .to_string())
}
impl OAuth {
    pub(super) fn new(cfg: &Settings) -> Self {
        Self {
            cfg: cfg.clone(),
            cached: None,
        }
    }
    pub(super) async fn authorization(
        &mut self,
        client: &Client,
        resource: &Url,
    ) -> Result<HeaderValue> {
        let start = Instant::now();
        if let Some((expiry, token)) = &self.cached
            && *expiry > start
        {
            return Ok(token.clone());
        }
        self.cached = None;
        let mut form = vec![
            ("grant_type", "client_credentials"),
            ("resource", resource.as_str()),
        ];
        if let Some(scope) = &self.cfg.scope {
            form.push(("scope", scope.as_str()));
        }
        let mut res = client
            .post(endpoint(&self.cfg.token_endpoint)?)
            .basic_auth(
                credential(&self.cfg.client_id_env)?,
                Some(credential(&self.cfg.client_secret_env)?),
            )
            .header(header::ACCEPT, "application/json")
            .form(&form)
            .send()
            .await
            .map_err(|_| anyhow!("MCP OAuth token request failed"))?;
        ensure!(
            res.status() == reqwest::StatusCode::OK,
            "MCP OAuth token endpoint status {}",
            res.status().as_u16()
        );
        ensure!(
            res.headers()
                .get(header::CONTENT_TYPE)
                .and_then(|v| v.to_str().ok())
                .and_then(|v| v.split(';').next())
                .is_some_and(|v| v.trim().eq_ignore_ascii_case("application/json")),
            "invalid MCP OAuth token response type"
        );
        let mut data = Vec::new();
        while let Some(chunk) = res
            .chunk()
            .await
            .map_err(|_| anyhow!("MCP OAuth token response interrupted"))?
        {
            ensure!(
                data.len() + chunk.len() <= 64 * 1024,
                "MCP OAuth token response too large"
            );
            data.extend_from_slice(&chunk);
        }
        let token: Token = serde_json::from_slice(&data)
            .map_err(|_| anyhow!("invalid MCP OAuth token response"))?;
        let raw = &token.access_token;
        ensure!(
            token.token_type.eq_ignore_ascii_case("bearer")
                && !raw.is_empty()
                && raw.len() <= 8192
                && raw
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"-._~+/=".contains(&b)),
            "invalid OAuth bearer token"
        );
        let mut auth = HeaderValue::from_str(&format!("Bearer {raw}"))
            .map_err(|_| anyhow!("invalid OAuth credential"))?;
        auth.set_sensitive(true);
        if let Some(seconds) = token.expires_in {
            let expiry = start + Duration::from_secs(seconds.min(86_400));
            ensure!(expiry > Instant::now(), "OAuth credential already expired");
            self.cached = Some((expiry, auth.clone()));
        }
        Ok(auth)
    }
}
