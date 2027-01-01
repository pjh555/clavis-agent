//! Stream one VAD utterance over the Vosk WebSocket protocol. A partial
//! response or an intermediate segment can never directly start a turn.
use super::Worker;
use crate::domain::text;
use anyhow::{Context, Result, anyhow, bail, ensure};
use futures_util::{SinkExt, StreamExt};
use reqwest::Url;
use serde_json::{Value, json};
use std::{collections::VecDeque, net::IpAddr, sync::Arc};
use tokio::{
    io::{AsyncRead, AsyncWrite},
    net::TcpStream,
    sync::mpsc,
    time::{Duration, Instant, sleep_until, timeout},
};
use tokio_rustls::{
    TlsConnector,
    rustls::{self, RootCertStore, pki_types::ServerName},
};
use tokio_tungstenite::{
    client_async_with_config,
    tungstenite::{
        Message, client::IntoClientRequest, http::HeaderValue, protocol::WebSocketConfig,
    },
};

const BLOCK: usize = 8 * 640; // 160 ms at 16 kHz, mono PCM16.
const MAX_TEXT: usize = 16_384;
const WINDOW: usize = 4;
const CONNECT: Duration = Duration::from_secs(5);
const REPLY: Duration = Duration::from_secs(6);

pub(super) struct Endpoint {
    url: Url,
    auth: Option<HeaderValue>,
}
impl Endpoint {
    pub(super) fn load(cfg: &Value) -> Result<Arc<Self>> {
        ensure!(cfg["enabled"] == true, "voice disabled");
        let spec = &cfg["vosk"];
        let url = Url::parse(text(spec, "endpoint"))
            .map_err(|_| anyhow!("configure voice.vosk.endpoint"))?;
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
            "Vosk requires WSS or loopback WS without credentials, query or fragment"
        );
        ensure!(spec.get("api_key").is_none(), "use api_key_env");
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

    async fn run(
        &self,
        rx: mpsc::Receiver<Block>,
        tx: &mpsc::Sender<Event>,
        early_wake: bool,
    ) -> Result<String> {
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
            .context("streaming ASR connection failed")?;
        tcp.set_nodelay(true)?;
        if self.url.scheme() == "wss" {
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
            .context("streaming ASR TLS handshake failed")?;
            self.exchange(tls, rx, tx, early_wake).await
        } else {
            self.exchange(tcp, rx, tx, early_wake).await
        }
    }

    async fn exchange<S: AsyncRead + AsyncWrite + Unpin>(
        &self,
        io: S,
        mut rx: mpsc::Receiver<Block>,
        tx: &mpsc::Sender<Event>,
        early_wake: bool,
    ) -> Result<String> {
        let mut req = self
            .url
            .as_str()
            .into_client_request()
            .map_err(|_| anyhow!("invalid speech endpoint"))?;
        if let Some(key) = &self.auth {
            req.headers_mut().insert("authorization", key.clone());
        }
        let config = WebSocketConfig::default()
            .max_frame_size(Some(65536))
            .max_message_size(Some(65536));
        let (mut ws, _) = timeout(CONNECT, client_async_with_config(req, io, Some(config)))
            .await
            .ok()
            .and_then(Result::ok)
            .context("streaming ASR handshake failed")?;
        let hello = json!({"config":{"sample_rate":16000,"words":false,"max_alternatives":0}});
        ws.send(Message::Text(hello.to_string().into()))
            .await
            .context("streaming ASR configuration failed")?;
        let mut pending = VecDeque::<(Instant, Option<usize>)>::new();
        let mut finished = false;
        let mut transcript = Transcript::default();
        loop {
            let deadline = pending
                .front()
                .map_or_else(|| Instant::now() + Duration::from_secs(35), |p| p.0);
            tokio::select! {
                biased;
                _=tx.closed()=>{
                    // A hybrid stream no longer needs hypotheses. The socket
                    // writer attempts a close without delaying local decoding.
                    let _=timeout(Duration::from_millis(100),ws.close(None)).await;
                    bail!("ASR cancelled");
                }
                _=sleep_until(deadline)=>bail!("streaming ASR response timeout"),
                frame=ws.next()=>{
                    let frame=frame.context("streaming ASR closed")?.map_err(|_|anyhow!("streaming ASR transport error"))?;
                    match frame {
                        Message::Text(data)=>{
                            let (_,samples)=pending.pop_front().context("unexpected streaming ASR response")?;
                            let response:Value=serde_json::from_str(&data).map_err(|_|anyhow!("invalid streaming ASR response"))?;
                            let result=transcript.update(&response,samples.is_none())?;
                            if let Some(samples)=samples {
                                if let Some(words)=result.or_else(|| early_wake.then(||transcript.previous.clone())) {
                                    tx.send(Event::Partial(samples,words)).await.context("ASR cancelled")?;
                                }
                            }else{
                                return result.context("missing final ASR result")
                            }
                        }
                        Message::Ping(_)=>ws.flush().await.context("streaming ASR interrupted")?,
                        Message::Pong(_)=>(),
                        _=>bail!("streaming ASR ended before final result"),
                    }
                }
                item=rx.recv(),if !finished && pending.len()<WINDOW=>{
                    let (message,samples)=match item.context("ASR cancelled")?{
                        Block::Audio(bytes,samples)=>(Message::Binary(bytes.into()),Some(samples)),
                        Block::End=>{
                            finished=true;
                            // The upstream server compares this literal including its spaces.
                            (Message::Text(r#"{"eof" : 1}"#.into()),None)
                        }
                    };
                    timeout(REPLY,ws.send(message)).await.ok().and_then(Result::ok).context("streaming ASR send failed")?;
                    pending.push_back((Instant::now()+REPLY,samples));
                }
            }
        }
    }
}

// Vosk can finalize a segment before our local VAD ends the utterance.
// Keep these segments and replace only the trailing partial hypothesis.
#[derive(Default)]
struct Transcript {
    fixed: String,
    previous: String,
}
impl Transcript {
    fn update(&mut self, value: &Value, eof: bool) -> Result<Option<String>> {
        ensure!(value.get("error").is_none(), "streaming ASR rejected input");
        let (segment, stable) = match (value.get("text"), value.get("partial")) {
            (Some(Value::String(s)), None) => (s, true),
            (None, Some(Value::String(s))) if !eof => (s, false),
            _ => bail!("invalid streaming ASR result"),
        };
        let segment = segment.trim();
        let mut words = self.fixed.clone();
        if !segment.is_empty() {
            if !words.is_empty() {
                words.push(' ');
            }
            words.push_str(segment);
        }
        ensure!(
            words.len() <= MAX_TEXT && !words.contains('\0'),
            "invalid ASR transcript"
        );
        if stable {
            self.fixed.clone_from(&words);
        }
        if eof {
            return Ok(Some(words));
        }
        if self.previous == words {
            return Ok(None);
        }
        self.previous.clone_from(&words);
        Ok(Some(words))
    }
}

enum Block {
    Audio(Vec<u8>, usize),
    End,
}
pub(super) enum Event {
    Partial(usize, String),
    Final(Result<String>),
}

#[derive(Default)]
pub(super) struct Stream {
    worker: Worker<Event>,
    input: Option<mpsc::Sender<Block>>,
    cursor: usize,
    utterance: u64,
}
impl Stream {
    pub(super) fn start(&mut self, seq: u64, endpoint: Arc<Endpoint>, early_wake: bool) {
        self.utterance = seq;
        self.cursor = 0;
        // A VAD utterance holds at most 30 seconds. Sending never waits on
        // a provider or a full TCP buffer on the session's control path.
        let (input, rx) = mpsc::channel(960000_usize.div_ceil(BLOCK) + 1);
        self.input = Some(input);
        self.worker.start(move |tx| async move {
            let answer = timeout(Duration::from_secs(55), endpoint.run(rx, &tx, early_wake))
                .await
                .unwrap_or_else(|_| Err(anyhow!("streaming ASR deadline exceeded")));
            let _ = tx.send(Event::Final(answer)).await;
        });
    }
    pub(super) fn offer(&mut self, pcm: &[u8], end: bool) -> Result<()> {
        let Some(tx) = &self.input else { return Ok(()) };
        ensure!(
            self.cursor <= pcm.len() && pcm.len() <= 960000,
            "invalid ASR frame sequence"
        );
        while pcm.len() - self.cursor >= BLOCK || (end && self.cursor < pcm.len()) {
            let next = (self.cursor + BLOCK).min(pcm.len());
            let part = Block::Audio(pcm[self.cursor..next].to_vec(), next / 2);
            if let Err(e) = tx.try_send(part) {
                if matches!(e, mpsc::error::TrySendError::Closed(_)) {
                    return Ok(());
                }
                bail!("ASR input queue full")
            }
            self.cursor = next;
        }
        if end && let Some(sender) = self.input.take() {
            let _ = sender.try_send(Block::End);
        }
        Ok(())
    }
    pub(super) async fn next(&mut self) -> (u64, Event) {
        (self.utterance, self.worker.next().await)
    }
    // Discard queued events synchronously. Closing the worker output also
    // signals the socket writer. Its task stays in the bounded JoinSet until
    // the next interrupt, new utterance, or session cleanup joins it.
    pub(super) fn end_prefix(&mut self) {
        self.worker.queue = None;
        self.input = None;
        self.cursor = 0;
    }

    pub(super) async fn cancel(&mut self) {
        self.input = None;
        self.worker.stop().await;
        self.cursor = 0;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn segment_boundaries_and_retracted_partials_are_not_final() {
        let mut t = Transcript::default();
        assert_eq!(
            t.update(&json!({"partial":"a"}), false).unwrap().unwrap(),
            "a"
        );
        assert_eq!(
            t.update(&json!({"partial":""}), false).unwrap().unwrap(),
            ""
        );
        assert_eq!(
            t.update(&json!({"text":"alpha"}), false).unwrap().unwrap(),
            "alpha"
        );
        assert_eq!(
            t.update(&json!({"partial":"beta"}), false)
                .unwrap()
                .unwrap(),
            "alpha beta"
        );
        assert_eq!(
            t.update(&json!({"text":"gamma"}), true).unwrap().unwrap(),
            "alpha gamma"
        );
        assert!(t.update(&json!({"partial":"ignore"}), true).is_err());
        assert!(
            t.update(&json!({"text":"x".repeat(MAX_TEXT+1)}), true)
                .is_err()
        );
    }
    #[tokio::test]
    async fn ending_prefix_closes_without_waiting_for_remote_final() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let cfg = json!({"enabled":true,"vosk":{"endpoint":format!("ws://{}",listener.local_addr().unwrap())}});
        let mut stream = Stream::default();
        stream.start(1, Endpoint::load(&cfg).unwrap(), false);
        timeout(Duration::from_secs(3), async {
            let (tcp, _) = listener.accept().await.unwrap();
            let mut peer = tokio_tungstenite::accept_async(tcp).await.unwrap();
            assert!(peer.next().await.unwrap().unwrap().is_text());
            stream.offer(&[9; BLOCK], false).unwrap();
            assert!(peer.next().await.unwrap().unwrap().is_binary());
            stream.end_prefix();
            assert!(peer.next().await.unwrap().unwrap().is_close());
            stream.cancel().await;
        })
        .await
        .unwrap();
    }

    #[test]
    fn endpoint_only_accepts_configured_loopback_or_tls() {
        for (url, valid) in [
            ("ws://127.0.0.1:2700", true),
            ("ws://[::1]/", true),
            ("wss://speech.example/asr", true),
            ("ws://example.org", false),
            ("ws://user:password@127.0.0.1", false),
            ("wss://speech.example/?key=bad", false),
            ("file:///test", false),
        ] {
            assert_eq!(
                Endpoint::load(&json!({"enabled":true,"vosk":{"endpoint":url}})).is_ok(),
                valid,
                "{url}"
            );
        }
    }
}
