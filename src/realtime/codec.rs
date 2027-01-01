//! Optional, explicitly configured voice service. No URL, credential or model
//! selection is taken from a socket or a transcript.
use super::turn::TurnEvent;
use crate::{
    audio::wav,
    domain::{id, text, valid_key},
};
use anyhow::{Context, Result, anyhow, ensure};
use reqwest::{Client, Response, Url, header};
use serde_json::{Value, json};
use std::sync::Arc;
use tokio::sync::mpsc;
use tokio_util::sync::CancellationToken;

pub(super) struct Endpoint {
    client: Client,
    url: Url,
    model: String,
    voice: String,
}
impl Endpoint {
    pub(super) fn load(cfg: &Value, service: &str) -> Result<Arc<Self>> {
        ensure!(cfg["enabled"] == true, "voice disabled");
        let endpoint = &cfg[service];
        let url = crate::endpoint::parse_url(text(endpoint, "endpoint"))
            .with_context(|| format!("configure voice.{service}.endpoint"))?;
        let model = text(endpoint, "model");
        let voice = text(endpoint, "voice");
        ensure!(
            valid_key(model) && (service != "tts" || valid_key(voice)),
            "invalid speech model or voice"
        );
        ensure!(endpoint.get("api_key").is_none(), "use api_key_env");
        let key = endpoint
            .get("api_key_env")
            .map(|v| v.as_str().context("invalid speech api_key_env"))
            .transpose()?;
        let client = crate::endpoint::client(key, 35)?;
        Ok(Arc::new(Self {
            client,
            url,
            model: model.to_owned(),
            voice: voice.to_owned(),
        }))
    }

    async fn send(&self, r: reqwest::RequestBuilder) -> Result<Response> {
        let response = r
            .send()
            .await
            .map_err(|_| anyhow!("speech service unavailable"))?;
        ensure!(
            response.status().is_success(),
            "speech service HTTP {}",
            response.status().as_u16()
        );
        Ok(response)
    }

    pub(super) async fn transcribe(&self, pcm: &[u8]) -> Result<String> {
        let boundary = id();
        let mut body=format!(
            "--{boundary}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n{}\r\n\
             --{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"audio.wav\"\r\nContent-Type: audio/wav\r\n\r\n", self.model
        ).into_bytes();
        body.extend(wav(pcm));
        body.extend(format!("\r\n--{boundary}--\r\n").bytes());
        let req = self
            .client
            .post(self.url.clone())
            .header(
                header::CONTENT_TYPE,
                format!("multipart/form-data; boundary={boundary}"),
            )
            .body(body);
        let mut response = self.send(req).await?;
        let mut bytes = Vec::new();
        while let Some(chunk) = response
            .chunk()
            .await
            .map_err(|_| anyhow!("transcription interrupted"))?
        {
            ensure!(
                bytes.len() + chunk.len() <= 64 * 1024,
                "transcription response too large"
            );
            bytes.extend_from_slice(&chunk);
        }
        let data: Value =
            serde_json::from_slice(&bytes).context("invalid transcription response")?;
        let transcript = data["text"].as_str().context("missing transcript")?;
        ensure!(transcript.len() <= 16384, "transcript too large");
        Ok(transcript.trim().to_owned())
    }

    // Headers may be requested for the following phrase while the current
    // one is playing. Never buffer the entire body in order to reorder it.
    pub(super) async fn synthesize(&self, words: &str) -> Result<PcmReply> {
        let req = self.client.post(self.url.clone()).json(
            &json!({"model":self.model,"voice":self.voice,"input":words,"response_format":"pcm"}),
        );
        let response = self.send(req).await?;
        let kind = response
            .headers()
            .get(header::CONTENT_TYPE)
            .and_then(|v| v.to_str().ok())
            .unwrap_or_default()
            .split(';')
            .next()
            .unwrap_or_default();
        ensure!(
            matches!(
                kind,
                "audio/pcm" | "audio/x-pcm" | "application/octet-stream"
            ),
            "speech service must return PCM"
        );
        Ok(PcmReply::Network(response))
    }
}

#[derive(Clone)]
pub(super) enum Synthesizer {
    Network(Arc<Endpoint>),
    Flite(String),
    Vits(super::vits::Vits),
}
impl Synthesizer {
    pub(super) fn load(cfg: &Value) -> Result<Self> {
        let spec = &cfg["tts"];
        match spec.get("engine").map(Value::as_str) {
            None | Some(Some("provider")) => Ok(Self::Network(Endpoint::load(cfg, "tts")?)),
            Some(Some("vits")) => Ok(Self::Vits(super::vits::Vits::load(cfg)?)),
            Some(Some("flite")) => {
                let voice = spec
                    .get("voice")
                    .map_or(Some("slt"), Value::as_str)
                    .context("invalid Flite voice")?;
                ensure!(
                    cfg["enabled"] == true
                        && matches!(voice, "slt" | "kal" | "kal16" | "awb" | "rms")
                        && spec.as_object().is_some_and(|m| m
                            .keys()
                            .all(|k| matches!(k.as_str(), "engine" | "voice"))),
                    "configure Flite with an approved voice and no HTTP settings"
                );
                Ok(Self::Flite(voice.to_owned()))
            }
            _ => anyhow::bail!("unknown speech engine"),
        }
    }
    pub(super) async fn synthesize(&self, words: &str) -> Result<PcmReply> {
        match self {
            Self::Network(ep) => ep.synthesize(words).await,
            Self::Vits(model) => Ok(PcmReply::Rendered(Some(model.render(words).await?))),
            Self::Flite(voice) => Ok(PcmReply::Local(super::offline::Flite::start(voice, words)?)),
        }
    }
}
pub(super) enum PcmReply {
    Network(Response),
    Rendered(Option<Vec<u8>>),
    Local(super::offline::Flite),
}
pub(super) const MAX_PCM: usize = 24_000 * 2 * 90;
impl PcmReply {
    pub(super) async fn forward(
        self,
        tx: &mpsc::Sender<TurnEvent>,
        stop: CancellationToken,
        remaining: &mut usize,
    ) -> Result<()> {
        let mut source = self;
        let mut pending = Vec::with_capacity(4096);
        let mut received = 0;
        loop {
            let next = match &mut source {
                Self::Network(response) => response
                    .chunk()
                    .await
                    .map_err(|_| anyhow!("speech output interrupted"))?,
                Self::Local(pipe) => pipe.next().await?.map(Into::into),
                Self::Rendered(pcm) => pcm.take().map(Into::into),
            };
            let Some(chunk) = next else { break };

            *remaining = remaining
                .checked_sub(chunk.len())
                .context("speech output too large")?;
            received += chunk.len();
            for slice in chunk.chunks(4096) {
                pending.extend_from_slice(slice);
                let n = pending.len() & !1;
                if n != 0 {
                    let tail = pending.split_off(n);
                    let samples = std::mem::replace(&mut pending, tail);
                    tx.send(TurnEvent::Pcm(samples, stop.clone())).await?;
                }
            }
        }
        ensure!(
            pending.is_empty() && received > 0,
            "incomplete speech result"
        );
        Ok(())
    }
}

#[test]
fn service_rejects_plaintext_network_and_ignores_caller_overrides() {
    for url in [
        "http://example.org/v1/audio",
        "https://user@invalid.test/v1",
        "https://example.org/v1?key=secret",
    ] {
        assert!(
            Endpoint::load(
                &json!({"enabled":true,"asr":{"endpoint":url,"model":"unit"}}),
                "asr"
            )
            .is_err()
        );
    }
    assert!(
        Endpoint::load(
            &json!({"enabled":true,"asr":{"endpoint":"http://127.0.0.1:1/x","model":"unit"}}),
            "asr"
        )
        .is_ok()
    );
}
