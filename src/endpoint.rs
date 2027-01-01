//! Host-configured HTTPS or loopback services. No redirects, retries or ambient proxy.
use anyhow::{Context, Result, anyhow, ensure};
use reqwest::{Client, Url, header, redirect, retry};
use std::{net::IpAddr, time::Duration};

pub(crate) fn parse_url(raw: &str) -> Result<Url> {
    let url = Url::parse(raw).map_err(|_| anyhow!("invalid service endpoint"))?;
    let local = url
        .host_str()
        .and_then(|s| s.trim_matches(['[', ']']).parse::<IpAddr>().ok())
        .is_some_and(|v| v.is_loopback());
    ensure!(
        url.host().is_some()
            && (url.scheme() == "https" || url.scheme() == "http" && local)
            && url.query().is_none()
            && url.fragment().is_none()
            && url.username().is_empty()
            && url.password().is_none(),
        "service endpoint requires HTTPS or loopback HTTP without credentials, query or fragment"
    );
    Ok(url)
}

pub(crate) fn client(key_env: Option<&str>, timeout: u64) -> Result<Client> {
    let mut headers = header::HeaderMap::new();
    if let Some(name) = key_env {
        ensure!(
            !name.is_empty() && name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_'),
            "invalid service api_key_env"
        );
        let key = std::env::var(name)
            .ok()
            .filter(|v| !v.trim().is_empty())
            .context("missing service API key")?;
        let mut auth = header::HeaderValue::from_str(&format!("Bearer {key}"))
            .map_err(|_| anyhow!("invalid service API key"))?;
        auth.set_sensitive(true);
        headers.insert(header::AUTHORIZATION, auth);
    }
    let client = Client::builder()
        .no_proxy()
        .redirect(redirect::Policy::none())
        .retry(retry::never())
        .default_headers(headers)
        .connect_timeout(Duration::from_secs(5))
        .timeout(Duration::from_secs(timeout))
        .build()
        .map_err(|_| anyhow!("service client setup failed"))?;
    Ok(client)
}
