//! One local microphone session shared by two independently armed consumers.
//! No transcript is published to the event store, agents, or model providers.
use crate::{
    audio::{Speech, Voice},
    domain::{id, now, short, text},
    runtime::App,
};
use anyhow::{Result, bail, ensure};
use serde_json::{Value, json};
use std::{
    collections::VecDeque,
    sync::{Arc, Mutex},
};
use tokio::{
    sync::{mpsc, oneshot},
    task::JoinHandle,
};
use tokio_util::sync::CancellationToken;

const MAX_SEGMENTS: usize = 24;

#[derive(Default)]
pub struct Monitor {
    state: Arc<Mutex<State>>,
    worker: tokio::sync::Mutex<Option<JoinHandle<()>>>,
}
impl Drop for Monitor {
    fn drop(&mut self) {
        if let Some(worker) = self.worker.get_mut().take() {
            worker.abort();
        }
    }
}

#[derive(Default)]
struct State {
    wake: bool,
    captions: bool,
    detected: bool,
    count: u64,
    revision: u64,
    segments: VecDeque<Value>,
    // A recognition can finish after a clear, stop or a new subscription.
    latest: u64,
    wake_after: u64,
    captions_after: u64,
    error: String,
}

fn normalize(s: &str) -> String {
    s.chars()
        .filter(|c| c.is_alphanumeric())
        .flat_map(char::to_lowercase)
        .collect()
}

fn validate_start(config: &Value, wake: bool, body: &Value) -> Result<()> {
    ensure!(config["enabled"] == true, "voice disabled");
    let source = text(config, "source");
    ensure!(
        !source.is_empty() && !source.chars().any(char::is_control),
        "configure voice.source"
    );
    ensure!(
        body.as_object()
            .is_some_and(|object| object.iter().all(|(k, v)| match k.as_str() {
                "source" => v.as_str() == Some(source),
                "translate_to" => v.as_str() == Some(""),
                _ => false,
            })),
        "only the configured local source is supported"
    );
    if wake {
        let phrase = text(config, "wake_word");
        ensure!(
            config["wake_word_enabled"] == true
                && phrase.len() <= 128
                && !normalize(phrase).is_empty(),
            "configure and enable voice.wake_word"
        );
    }
    Ok(())
}

impl State {
    fn active(&self) -> bool {
        self.captions || self.wake
    }
    fn arm(&mut self, wake: bool) {
        if !self.active() {
            self.latest = 0;
            self.error.clear();
        }
        if wake && !self.wake {
            self.wake_after = self.latest;
            self.wake = true;
            self.detected = false;
        } else if !wake && !self.captions {
            self.captions_after = self.latest;
            self.captions = true;
            self.revision += 1;
        }
    }
    fn clear(&mut self) {
        self.segments.clear();
        self.captions_after = self.latest;
        self.revision += 1;
    }
    fn stopped(&mut self, error: Option<String>) {
        self.wake = false;
        self.captions = false;
        self.error = error.unwrap_or_default();
        self.revision += 1;
    }
    fn consume(&mut self, event: Speech, keyword: &str) {
        match event {
            Speech::Started(seq) => self.latest = self.latest.max(seq),
            Speech::Final(seq, value) => {
                let value = value.trim();
                if value.is_empty() {
                    return;
                }
                if self.wake
                    && seq > self.wake_after
                    && !keyword.is_empty()
                    && normalize(value).starts_with(keyword)
                {
                    self.wake = false;
                    self.detected = true;
                    self.count += 1;
                }
                if self.captions && seq > self.captions_after {
                    self.captions_after = seq;
                    if self.segments.len() == MAX_SEGMENTS {
                        self.segments.pop_front();
                    }
                    self.segments
                        .push_back(json!({"id":id(),"text":short(value,1024),"translation":"",
                        "ended_at":now(),"engine":"whisper-cli"}));
                    self.revision += 1;
                }
            }
        }
    }
    fn snapshot(&self, wake: bool, cfg: &Value) -> Value {
        if wake {
            // Return only the matched phrase, never a following instruction.
            let phrase = text(cfg, "wake_word");
            json!({"ok":true,"state":{"active":self.wake,"detected":self.detected,"count":self.count,
                "phrase":phrase,"text":if self.detected{phrase}else{""},"error":self.error}})
        } else {
            let mut v = json!({"ok":true,"active":self.captions,"source":text(cfg,"source"),"translate_to":"",
                "segments":self.segments,"revision":self.revision,"partial":"","engine":"whisper-cli","error":self.error});
            v["state"] = v.clone();
            v
        }
    }
}

impl Monitor {
    pub async fn request(&self, app: &App, path: &str, body: &Value) -> Result<Value> {
        let cfg = &app.config["voice"];
        let wake = path.starts_with("/v1/wake/");
        let mut worker = self.worker.lock().await;
        if !self.state.lock().unwrap().active() {
            stop(&mut worker).await;
        }
        match path {
            "/v1/wake/start" | "/v1/captions/start" => {
                validate_start(cfg, wake, body)?;
                ensure!(!app.shutdown.is_cancelled(), "shutting down");
                let launch = {
                    let mut state = self.state.lock().unwrap();
                    let launch = !state.active();
                    state.arm(wake);
                    launch
                };
                if launch {
                    stop(&mut worker).await;
                    let (ready, started) = oneshot::channel();
                    *worker = Some(tokio::spawn(capture(
                        self.state.clone(),
                        app.voice.clone(),
                        normalize(text(cfg, "wake_word")),
                        app.shutdown.clone(),
                        ready,
                    )));
                    ensure!(
                        started.await.is_ok(),
                        "could not start local recording, check voice configuration and device availability"
                    );
                }
            }
            "/v1/wake/state" | "/v1/captions/state" => (),
            "/v1/wake/ack" => self.state.lock().unwrap().detected = false,
            "/v1/captions/clear" => self.state.lock().unwrap().clear(),
            "/v1/wake/stop" | "/v1/captions/stop" => {
                let idle = {
                    let mut state = self.state.lock().unwrap();
                    if wake {
                        state.wake = false;
                    } else {
                        state.captions = false;
                        state.revision += 1;
                    }
                    !state.active()
                };
                if idle {
                    stop(&mut worker).await;
                }
            }
            _ => bail!("unknown monitor request"),
        }
        Ok(self.state.lock().unwrap().snapshot(wake, cfg))
    }
}
async fn stop(slot: &mut Option<JoinHandle<()>>) {
    if let Some(task) = slot.take() {
        task.abort();
        let _ = task.await;
    }
}

async fn capture(
    state: Arc<Mutex<State>>,
    voice: Arc<Voice>,
    keyword: String,
    shutdown: CancellationToken,
    ready: oneshot::Sender<()>,
) {
    let (tx, mut rx) = mpsc::channel(8);
    let listen = voice.listen(tx);
    tokio::pin!(listen);
    // Poll listen first so a missing model, busy device or spawn failure
    // cannot be reported as successful startup.
    let mut ready = Some(ready);
    let error = loop {
        tokio::select! {
            biased;
            _=shutdown.cancelled()=>break None,
            result=&mut listen=>break result.err().map(|e|short(&e.to_string(),180)),
            _=std::future::ready(()),if ready.is_some()=>{
                if ready.take().unwrap().send(()).is_err(){break None;}
            }
            event=rx.recv()=>{
                let Some(event)=event else{break None};
                let mut current=state.lock().unwrap();
                current.consume(event,&keyword);
                if !current.active(){return;}
            }
        }
    };
    state.lock().unwrap().stopped(error);
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn local_policy_rejects_overrides() {
        let mut cfg = json!({"enabled":true,"source":"input","wake_word":"你好 Clavis"});
        assert!(validate_start(&cfg, true, &json!({})).is_err());
        cfg["wake_word_enabled"] = json!(true);
        assert!(validate_start(&cfg, true, &json!({})).is_ok());
        assert!(validate_start(&cfg, false, &json!({"source":"other"})).is_err());
        assert!(validate_start(&cfg, false, &json!({"translate_to":"en"})).is_err());
        assert!(validate_start(&cfg, true, &json!({"text":"你好 Clavis"})).is_err());
        cfg["wake_word"] = json!("!!!");
        assert!(validate_start(&cfg, true, &json!({})).is_err());
    }

    #[test]
    fn wake_is_one_shot_and_does_not_return_following_words() {
        let mut s = State::default();
        s.arm(true);
        let phrase = normalize("你好 Clavis");
        s.consume(Speech::Started(1), &phrase);
        s.consume(
            Speech::Final(1, "你好，CLAVIS！打开私人文件".into()),
            &phrase,
        );
        assert!(!s.active());
        assert!(s.detected && s.segments.is_empty());
        assert!(
            !s.snapshot(true, &json!({"wake_word":"你好 Clavis"}))
                .to_string()
                .contains("私人文件")
        );
        s.consume(Speech::Final(1, "你好 Clavis".into()), &phrase);
        assert_eq!(s.count, 1);
    }

    #[test]
    fn shared_capture_ignores_late_captions_and_bounds_history() {
        let mut s = State::default();
        s.arm(false);
        s.consume(Speech::Started(1), "hello");
        s.arm(true);
        s.clear();
        s.consume(Speech::Final(1, "hello".into()), "hello");
        assert!(!s.detected && s.segments.is_empty());
        for seq in 2..=35 {
            s.consume(Speech::Started(seq), "hello");
            s.consume(Speech::Final(seq, format!("hello {seq}")), "hello");
        }
        assert_eq!(s.segments.len(), MAX_SEGMENTS);
        assert!(s.detected && s.captions && !s.wake);
        assert_eq!(s.segments.back().unwrap()["text"], "hello 35");
        s.clear();
        assert!(s.segments.is_empty());
    }

    #[tokio::test]
    async fn shutdown_without_accessing_audio() {
        let token = CancellationToken::new();
        token.cancel();
        let state = Arc::new(Mutex::new(State::default()));
        state.lock().unwrap().arm(false);
        let (ready, rx) = oneshot::channel();
        let voice = Arc::new(Voice::new(&json!({})));
        capture(state.clone(), voice, String::new(), token, ready).await;
        assert!(rx.await.is_err());
        assert!(!state.lock().unwrap().active());
    }
}
