//! Rust PCM16LE ingress, independent of local capture and recognition drivers.
use super::codec::Endpoint;
use crate::{
    audio::{Edge, Vad, transcribe},
    domain::text,
};
use anyhow::{Result, bail, ensure};
use serde_json::Value;
use std::sync::Arc;
#[derive(Clone)]
pub(super) enum Asr {
    Client,
    Provider(Arc<Endpoint>),
    Vosk(Arc<super::vosk::Endpoint>),
    Hybrid {
        prefix: Arc<super::vosk::Endpoint>,
        final_asr: super::paraformer::Paraformer,
    },
    PocketSphinx(std::path::PathBuf),
    Paraformer(super::paraformer::Paraformer),
    Local(String),
}
impl Asr {
    pub(super) fn stream(&self) -> Option<&Arc<super::vosk::Endpoint>> {
        match self {
            Self::Vosk(prefix) | Self::Hybrid { prefix, .. } => Some(prefix),
            _ => None,
        }
    }
    pub(super) fn hybrid(&self) -> bool {
        matches!(self, Self::Hybrid { .. })
    }

    pub(super) async fn recognize(&self, samples: &[u8]) -> Result<String> {
        match self {
            Self::Client | Self::Vosk(_) => bail!("external transcript expected"),
            Self::Provider(endpoint) => endpoint.transcribe(samples).await,
            Self::Paraformer(asr) | Self::Hybrid { final_asr: asr, .. } => {
                asr.recognize(samples).await
            }
            Self::PocketSphinx(dir) => super::offline::recognize(dir, samples).await,
            Self::Local(model) => transcribe(model, samples).await,
        }
    }
}

pub(super) struct Input {
    pub(super) asr: Asr,
    vad: Vad,
    tail: Vec<u8>,
    pub(super) ended: bool,
}

impl Input {
    pub(super) fn new(
        cfg: &Value,
        cmd: &Value,
        pool: &super::ResidentPool,
        shutdown: &tokio_util::sync::CancellationToken,
    ) -> Result<Self> {
        let asr = match text(cmd, "transcriber") {
            "" | "client" => Asr::Client,
            "provider" => Asr::Provider(Endpoint::load(cfg, "asr")?),
            "vosk" => Asr::Vosk(super::vosk::Endpoint::load(cfg)?),
            "hybrid" => Asr::Hybrid {
                prefix: super::vosk::Endpoint::load(cfg)?,
                final_asr: super::paraformer::Paraformer::connect(cfg, pool, shutdown)?,
            },
            "paraformer" => {
                Asr::Paraformer(super::paraformer::Paraformer::connect(cfg, pool, shutdown)?)
            }
            "pocketsphinx" => Asr::PocketSphinx(super::offline::model(cfg)?),
            "local" => {
                let model = text(cfg, "whisper_model");
                ensure!(
                    cfg["enabled"] == true
                        && !model.is_empty()
                        && std::path::Path::new(model).is_file(),
                    "local voice model unavailable"
                );
                Asr::Local(model.to_owned())
            }
            _ => bail!("unsupported transcriber"),
        };
        Ok(Self {
            asr,
            vad: Vad::new(cfg),
            tail: Vec::new(),
            ended: false,
        })
    }
    pub(super) fn reset(&mut self, cfg: &Value) {
        self.tail.clear();
        self.vad = Vad::new(cfg);
        self.ended = false;
    }
    pub(super) fn stream_prefix(&self) -> &[u8] {
        self.vad.stream_prefix()
    }
    pub(super) fn voiced_prefix(&self) -> &[u8] {
        self.vad.voiced_prefix()
    }
    pub(super) fn receive(&mut self, bytes: &[u8]) -> Result<Vec<Edge>> {
        // WebSocket frames need not align to a 20 ms window or a sample.
        ensure!(
            !bytes.is_empty() && bytes.len() <= 32_000,
            "send at most one second of PCM per message"
        );
        self.tail.extend_from_slice(bytes);
        let (frames, tail) = self.tail.as_chunks::<640>();
        let edges = frames
            .iter()
            .filter_map(|frame| match self.vad.push(frame) {
                Edge::More => None,
                event => Some(event),
            })
            .collect();
        self.tail = tail.to_vec();
        Ok(edges)
    }
}

#[test]
fn pcm_edges_are_independent_of_transport_chunking() {
    let cfg = serde_json::json!({"vad_silence_ms":100});
    let mut input =
        Input::new(&cfg, &Value::Null, &Default::default(), &Default::default()).unwrap();
    let mut bytes = vec![9; 640 * 5];
    bytes.extend([0; 640 * 5]);
    let edges = bytes
        .chunks(113)
        .flat_map(|b| input.receive(b).unwrap())
        .collect::<Vec<_>>();
    assert!(matches!(edges.as_slice(),[Edge::Start,Edge::End(samples)] if samples==&bytes));
    assert!(input.receive(&[0; 32001]).is_err());
    assert!(input.receive(&[9; 1279]).unwrap().is_empty());
    input.reset(&cfg);
    assert!(input.receive(&[9; 641]).unwrap().is_empty());
}
