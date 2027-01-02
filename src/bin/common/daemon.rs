use anyhow::{Context, Result, ensure};
use reqwest::header::HeaderValue;
use serde_json::{Value, json};
use std::{env, fs, io, os::unix::fs::PermissionsExt, path::PathBuf};

pub const TOKEN: &str = "x-clavis-token";

pub fn config() -> Result<Value> {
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
    Ok(cfg)
}

pub fn token() -> Result<HeaderValue> {
    let home = PathBuf::from(env::var_os("HOME").context("HOME required")?);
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
    Ok(token)
}

pub fn port(v: &Value, default: u16) -> Result<u16> {
    if v.is_null() {
        return Ok(default);
    }
    v.as_u64()
        .and_then(|p| u16::try_from(p).ok())
        .filter(|p| *p != 0)
        .context("invalid port")
}
