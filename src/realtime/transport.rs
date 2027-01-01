//! Shared outbound audio transport. Endpoints come exclusively from host configuration.
use crate::domain::text;
use anyhow::{Context, Result, anyhow, ensure};
use reqwest::Url;
use serde_json::Value;
use std::{net::IpAddr, sync::Arc};
use tokio::{
    io::{AsyncRead, AsyncWrite},
    net::TcpStream,
    time::{Duration, timeout},
};
use tokio_rustls::{
    TlsConnector,
    rustls::{self, RootCertStore, pki_types::ServerName},
};
use tokio_tungstenite::{
    client_async_with_config,
    tungstenite::{client::IntoClientRequest, http::HeaderValue, protocol::WebSocketConfig},
};

const CONNECT: Duration = Duration::from_secs(5);
pub(super) trait Transport: AsyncRead + AsyncWrite + Unpin + Send {}
impl<T: AsyncRead + AsyncWrite + Unpin + Send> Transport for T {}
pub(super) type Socket = tokio_tungstenite::WebSocketStream<Box<dyn Transport>>;
pub(super) struct Endpoint {
    url: Url,
    auth: Option<HeaderValue>,
}
impl Endpoint {
    pub(super) fn load(cfg: &Value) -> Result<Arc<Self>> {
        ensure!(cfg["enabled"] == true, "voice disabled");
        Self::from_spec(&cfg["vosk"], None)
    }
    pub(super) fn from_spec(spec: &Value, model: Option<&str>) -> Result<Arc<Self>> {
        let mut url =
            Url::parse(text(spec, "endpoint")).map_err(|_| anyhow!("configure speech endpoint"))?;
        let local = url
            .host_str()
            .and_then(|s| s.trim_matches(['[', ']']).parse::<IpAddr>().ok())
            .is_some_and(|ip| ip.is_loopback());
        ensure!(
            url.host().is_some()
                && (url.scheme() == "wss" || url.scheme() == "ws" && local)
                && url.username().is_empty()
                && url.password().is_none()
                && url.query().is_none()
                && url.fragment().is_none(),
            "speech requires WSS or loopback WS without credentials, query or fragment"
        );
        ensure!(spec.get("api_key").is_none(), "use api_key_env");
        if let Some(model) = model {
            url.query_pairs_mut().append_pair("model", model);
        }
        let auth = spec
            .get("api_key_env")
            .map(|v| -> Result<HeaderValue> {
                let name = v.as_str().context("invalid speech api_key_env")?;
                ensure!(
                    !name.is_empty()
                        && name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_'),
                    "invalid speech api_key_env"
                );
                let key = std::env::var(name)
                    .ok()
                    .filter(|v| !v.trim().is_empty())
                    .context("missing speech API key")?;
                let mut value = HeaderValue::from_str(&format!("Bearer {key}"))
                    .map_err(|_| anyhow!("invalid speech API key"))?;
                value.set_sensitive(true);
                Ok(value)
            })
            .transpose()?;
        Ok(Arc::new(Self { url, auth }))
    }

    pub(super) async fn connect(&self, max_bytes: usize) -> Result<Socket> {
        let host = self
            .url
            .host_str()
            .context("missing speech host")?
            .trim_matches(['[', ']']);
        let port = self
            .url
            .port_or_known_default()
            .context("missing speech port")?;
        let tcp = timeout(CONNECT, TcpStream::connect((host, port)))
            .await
            .ok()
            .and_then(Result::ok)
            .context("speech connection failed")?;
        tcp.set_nodelay(true)?;
        let io: Box<dyn Transport> = if self.url.scheme() == "wss" {
            let roots = RootCertStore::from_iter(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());
            // Prefer the provider selected by the embedding application. The
            // locked HTTP stack and our offline build both ship ring.
            let provider = rustls::crypto::CryptoProvider::get_default()
                .cloned()
                .unwrap_or_else(|| {
                    #[expect(
                        deprecated,
                        reason = "rustls 0.23.49 flags ring's lack of post-quantum support"
                    )]
                    let default = rustls::crypto::ring::default_provider();
                    Arc::new(default)
                });
            let config = rustls::ClientConfig::builder_with_provider(provider)
                .with_safe_default_protocol_versions()?
                .with_root_certificates(roots)
                .with_no_client_auth();
            let name = ServerName::try_from(host.to_owned())
                .map_err(|_| anyhow!("invalid speech hostname"))?;
            let tls = timeout(
                CONNECT,
                TlsConnector::from(Arc::new(config)).connect(name, tcp),
            )
            .await
            .ok()
            .and_then(Result::ok)
            .context("speech TLS handshake failed")?;
            Box::new(tls)
        } else {
            Box::new(tcp)
        };
        let mut req = self
            .url
            .as_str()
            .into_client_request()
            .map_err(|_| anyhow!("invalid speech endpoint"))?;
        if let Some(key) = &self.auth {
            req.headers_mut().insert("authorization", key.clone());
        }
        let config = WebSocketConfig::default()
            .max_frame_size(Some(max_bytes))
            .max_message_size(Some(max_bytes));
        let (ws, _) = timeout(CONNECT, client_async_with_config(req, io, Some(config)))
            .await
            .ok()
            .and_then(Result::ok)
            .context("speech handshake failed")?;
        Ok(ws)
    }
}
