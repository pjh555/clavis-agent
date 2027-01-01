//! Audio devices are opt-in. A dropped future also drops its child process.
use crate::domain::*;
use anyhow::{Context, Result, bail, ensure};
use serde_json::{Value, json};
use std::{process::Stdio, sync::Mutex, time::Duration};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    process::Command,
    sync::mpsc,
};
use tokio_util::sync::CancellationToken;

#[derive(Default)]
struct Device(Mutex<Option<(String, CancellationToken)>>);
struct Held<'a>(&'a Device, String, CancellationToken);
impl Device {
    fn take(&self) -> Result<Held<'_>> {
        let mut guard = self.0.lock().unwrap();
        ensure!(guard.is_none(), "audio device busy");
        let key = id();
        let token = CancellationToken::new();
        *guard = Some((key.clone(), token.clone()));
        Ok(Held(self, key, token))
    }
    fn stop(&self) -> bool {
        if let Some((_, t)) = self.0.lock().unwrap().as_ref() {
            t.cancel();
            true
        } else {
            false
        }
    }
    fn active(&self) -> bool {
        self.0.lock().unwrap().is_some()
    }
}
impl Drop for Held<'_> {
    fn drop(&mut self) {
        self.0.0.lock().unwrap().take();
    }
}

pub struct Voice {
    cfg: Value,
    mic: Device,
    player: Device,
}
pub enum Speech {
    Started(u64),
    Final(u64, String),
}
impl Voice {
    pub fn new(config: &Value) -> Self {
        Self {
            cfg: config["voice"].clone(),
            mic: Device::default(),
            player: Device::default(),
        }
    }
    pub fn enabled(&self) -> bool {
        self.cfg["enabled"] == true
    }
    pub fn auto(&self) -> bool {
        self.enabled() && self.cfg["auto_speak"] == true
    }
    pub fn state(&self) -> Value {
        json!({
            "ok":true,
            "state":{"enabled":self.enabled(),"listening":self.mic.active(),"speaking":self.player.active()},
            "capabilities":{
                "stt_configured":!text(&self.cfg,"whisper_model").is_empty(),
                "tts_engine":"espeak-ng",
                "pcm_transcriber":self.cfg["transcriber"].as_str().unwrap_or("vosk"),
                "pcm_tts_engine":if self.cfg["tts"]["engine"]=="flite" {"flite"} else if self.cfg["tts"]["endpoint"].is_string() {"provider"} else {"unconfigured"},
                "pcm_input_hz":16000,
                "pcm_output_hz":24000,
                "asr_service":self.enabled() && self.cfg["asr"]["endpoint"].is_string(),
                "tts_service":self.enabled() && self.cfg["tts"]["endpoint"].is_string()
            }
        })
    }
    pub fn stop(&self, mic: bool) -> bool {
        if mic {
            self.mic.stop()
        } else {
            self.player.stop()
        }
    }
    pub async fn speak(&self, value: &str) -> Result<Value> {
        ensure!(self.enabled(), "voice disabled");
        ensure!(
            !value.trim().is_empty() && value.len() <= 16384,
            "invalid speech length"
        );
        let held = self.player.take()?;
        let mut process = Command::new("espeak-ng")
            .args([
                "-v",
                self.cfg["tts_voice"].as_str().unwrap_or("zh"),
                "--stdin",
            ])
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .kill_on_drop(true)
            .spawn()
            .context("espeak-ng unavailable")?;
        let job = async {
            process
                .stdin
                .take()
                .unwrap()
                .write_all(value.as_bytes())
                .await?;
            ensure!(process.wait().await?.success(), "speech synthesis failed");
            Ok(json!({"ok":true,"playback_id":held.1}))
        };
        tokio::select! {_=held.2.cancelled()=>bail!("playback stopped"),v=tokio::time::timeout(Duration::from_secs(90),job)=>v?}
    }
    pub async fn listen(&self, tx: mpsc::Sender<Speech>) -> Result<()> {
        ensure!(self.enabled(), "voice disabled");
        let model = text(&self.cfg, "whisper_model");
        ensure!(
            !model.is_empty() && std::path::Path::new(model).is_file(),
            "configure local voice.whisper_model"
        );
        let held = self.mic.take()?;
        let mut child = Command::new("parecord");
        child.args([
            "--raw",
            "--format=s16le",
            "--channels=1",
            "--rate=16000",
            "--latency-msec=40",
        ]);
        if let Some(src) = self.cfg["source"].as_str().filter(|s| !s.is_empty()) {
            child.arg(format!("--device={src}"));
        }
        let mut child = child
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .kill_on_drop(true)
            .spawn()
            .context("parecord unavailable")?;
        let mut pipe = child.stdout.take().unwrap();
        let mut vad = Vad::new(&self.cfg);
        let mut frame = [0u8; 640];
        let (stt, mut queue) = mpsc::channel::<(u64, Vec<u8>)>(2);
        let mut utterance = 0;
        let capture = async {
            loop {
                pipe.read_exact(&mut frame)
                    .await
                    .context("microphone stopped")?;
                match vad.push(&frame) {
                    Edge::Start => {
                        utterance += 1;
                        tx.send(Speech::Started(utterance)).await?;
                    }
                    Edge::End(buf) => stt
                        .try_send((utterance, buf))
                        .map_err(|_| anyhow::anyhow!("recognition overloaded"))?,
                    Edge::More => (),
                }
            }
            #[allow(unreachable_code)]
            Ok::<(), anyhow::Error>(())
        };
        let recognize = async {
            while let Some((seq, samples)) = queue.recv().await {
                let value = transcribe(model, &samples).await?;
                if !value.is_empty() {
                    tx.send(Speech::Final(seq, value)).await?;
                }
            }
            Ok::<(), anyhow::Error>(())
        };
        tokio::select! {_=held.2.cancelled()=>Ok(()),r=capture=>r,r=recognize=>r}
    }
    pub async fn once(&self) -> Result<Value> {
        let (tx, mut rx) = mpsc::channel(4);
        let receive = async {
            while let Some(s) = rx.recv().await {
                if let Speech::Final(_, v) = s {
                    return Ok(json!({"ok":true,"text":v}));
                }
            }
            bail!("no speech")
        };
        tokio::select! {r=self.listen(tx)=>{r?;bail!("recording stopped")},r=tokio::time::timeout(Duration::from_secs(60),receive)=>r?}
    }
}
pub(crate) enum Edge {
    Start,
    End(Vec<u8>),
    More,
}
pub(crate) struct Vad {
    threshold: i64,
    tail: u64,
    hot: u64,
    silent: u64,
    buf: Vec<u8>,
}
impl Vad {
    pub(crate) fn new(cfg: &Value) -> Self {
        Self {
            threshold: cfg["vad_threshold"].as_i64().unwrap_or(500).clamp(1, 32767),
            tail: cfg["vad_silence_ms"]
                .as_u64()
                .unwrap_or(450)
                .clamp(100, 2000)
                .div_ceil(20),
            hot: 0,
            silent: 0,
            buf: vec![],
        }
    }
    // The live recognizer must also see short pauses within an utterance.
    pub(crate) fn stream_prefix(&self) -> &[u8] {
        &self.buf
    }
    pub(crate) fn voiced_prefix(&self) -> &[u8] {
        if self.hot >= 3 && self.silent == 0 {
            &self.buf
        } else {
            &[]
        }
    }
    pub(crate) fn push(&mut self, frame: &[u8; 640]) -> Edge {
        let energy: i64 = frame
            .as_chunks::<2>()
            .0
            .iter()
            .map(|x| i64::from(i16::from_le_bytes([x[0], x[1]])).pow(2))
            .sum();
        if energy >= 320 * self.threshold.pow(2) {
            self.hot += 1;
            self.silent = 0;
        } else if self.hot < 3 {
            self.hot = 0;
            self.buf.clear();
            return Edge::More;
        } else {
            self.silent += 1;
        }
        self.buf.extend_from_slice(frame);
        if self.hot == 3 && self.silent == 0 {
            return Edge::Start;
        }
        if self.silent >= self.tail || self.buf.len() >= 960000 {
            self.hot = 0;
            self.silent = 0;
            return Edge::End(std::mem::take(&mut self.buf));
        }
        Edge::More
    }
}
pub(crate) fn wav(data: &[u8]) -> Vec<u8> {
    let n = data.len() as u32;
    let mut out = b"RIFF".to_vec();
    out.extend((36 + n).to_le_bytes());
    out.extend(b"WAVEfmt \x10\0\0\0\x01\0\x01\0");
    out.extend(16000u32.to_le_bytes());
    out.extend(32000u32.to_le_bytes());
    out.extend(b"\x02\0\x10\0data");
    out.extend(n.to_le_bytes());
    out.extend(data);
    out
}
pub(crate) async fn transcribe(model: &str, data: &[u8]) -> Result<String> {
    let file = tempfile::Builder::new().suffix(".wav").tempfile()?;
    tokio::fs::write(file.path(), wav(data)).await?;
    let mut cmd = Command::new("whisper-cli");
    cmd.args(["-m", model, "-nt", "-np", "-l", "auto", "-f"])
        .arg(file.path())
        .kill_on_drop(true)
        .stderr(Stdio::null());
    let out = tokio::time::timeout(Duration::from_secs(35), cmd.output())
        .await?
        .context("whisper-cli unavailable")?;
    ensure!(
        out.status.success() && out.stdout.len() <= 16384,
        "transcription failed"
    );
    Ok(String::from_utf8(out.stdout)?.trim().to_owned())
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn barge_in_and_tail() {
        let mut v = Vad::new(&json!({"vad_silence_ms":100}));
        for _ in 0..2 {
            assert!(matches!(v.push(&[7; 640]), Edge::More));
        }
        assert!(matches!(v.push(&[7; 640]), Edge::Start));
        for _ in 0..4 {
            assert!(matches!(v.push(&[0; 640]), Edge::More));
        }
        let Edge::End(data) = v.push(&[0; 640]) else {
            panic!()
        };
        assert_eq!(wav(&data).len(), 8 * 640 + 44);
    }
}
