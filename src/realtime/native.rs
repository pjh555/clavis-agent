//! Speech-to-speech WebSocket session. The provider receives PCM directly.
//! Its transcript is a control signal, never a replacement prompt for audio.
mod amphion;
mod route;
use super::{Session, Worker, transport};
use crate::domain::{id, text};
use anyhow::{Context, Result, bail, ensure};
use axum::extract::ws::Message;
use base64::{Engine, engine::general_purpose::STANDARD};
use futures_util::{SinkExt, StreamExt};
use route::{Input, Route};
use serde_json::{Value, json};
use std::{collections::HashSet, sync::Arc};
use tokio::time::{Duration, timeout};
use tokio_tungstenite::tungstenite::Message as Up;

fn label(v: &str) -> bool {
    !v.is_empty()
        && v.len() <= 128
        && v.bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"._-".contains(&c))
}
fn endpoint(cfg: &Value) -> Result<Arc<transport::Endpoint>> {
    let spec = &cfg["voice"]["native"];
    ensure!(
        cfg["voice"]["enabled"] == true && spec["enabled"] == true,
        "native voice disabled"
    );
    let model = text(spec, "model");
    ensure!(
        matches!(
            spec.get("routing").and_then(Value::as_str),
            Some("off" | "rules" | "model")
        ),
        "invalid native routing mode"
    );
    if spec["routing"] != "off" {
        let tools = spec["allowed_tools"]
            .as_array()
            .context("native routing requires an explicit allowed_tools list")?;
        ensure!(
            (1..=64).contains(&tools.len()) && tools.iter().all(|v| v.as_str().is_some_and(label)),
            "invalid native tool scope"
        );
    }
    ensure!(
        label(text(spec, "voice")),
        "invalid native voice configuration"
    );
    if spec["protocol"] == "amphion_live" {
        ensure!(
            text(spec, "endpoint").starts_with("ws://"),
            "local AmphionLive requires loopback WS"
        );
        ensure!(
            spec.get("feedback")
                .is_none_or(|v| matches!(v.as_str(), Some("off" | "status" | "summary"))),
            "invalid native feedback"
        );
        return transport::Endpoint::from_spec(spec, None);
    }
    ensure!(
        spec.get("protocol").is_none_or(|v| v == "openai")
            && spec.get("feedback").is_none_or(|v| v == "off")
            && label(model)
            && label(text(spec, "transcription_model")),
        "invalid native voice configuration"
    );
    transport::Endpoint::from_spec(spec, Some(model))
}
pub(super) fn validate(cfg: &Value) -> Result<()> {
    if cfg["voice"]["native"]["enabled"] == true {
        ensure!(
            cfg["realtime"]["require_wake_word"] != true
                && cfg["realtime"]["confirm_dates"] != true
                && cfg["realtime"]["confirm_times"] != true,
            "native voice cannot bypass local wake or date/time guards"
        );
        endpoint(cfg)?;
    }
    Ok(())
}

async fn write(ws: &mut transport::Socket, v: Value) -> Result<()> {
    timeout(
        Duration::from_secs(3),
        ws.send(Up::Text(v.to_string().into())),
    )
    .await
    .ok()
    .and_then(Result::ok)
    .context("native speech send failed")
}
async fn read(ws: &mut transport::Socket) -> Result<Value> {
    loop {
        match ws.next().await.and_then(Result::ok) {
            Some(Up::Text(s)) => {
                return serde_json::from_str(&s)
                    .ok()
                    .context("invalid native event");
            }
            Some(Up::Ping(_) | Up::Pong(_)) => continue,
            _ => bail!("native speech disconnected"),
        }
    }
}
async fn connect(cfg: &Value) -> Result<transport::Socket> {
    let mut ws = endpoint(cfg)?.connect(512 * 1024).await?;
    let spec = &cfg["voice"]["native"];
    let format = json!({"type":"audio/pcm","rate":24000});
    write(&mut ws,json!({"type":"session.update","session":{
        "type":"realtime","output_modalities":["audio"],"tools":[],"tool_choice":"none",
        "instructions":"Respond conversationally to the user's audio in their language. Never claim to have performed actions or accessed tools.",
        "audio":{"input":{"format":format,"transcription":{"model":spec["transcription_model"]},
            "turn_detection":{"type":"semantic_vad","eagerness":"auto","interrupt_response":false,"create_response":false}},
            "output":{"format":format,"voice":spec["voice"]}}
    }})).await?;
    loop {
        let event = read(&mut ws).await?;
        match text(&event, "type") {
            "session.updated" => {
                let audio = &event["session"]["audio"];
                let vad = &audio["input"]["turn_detection"];
                ensure!(
                    vad["type"] == "semantic_vad"
                        && vad["create_response"] == false
                        && vad["interrupt_response"] == false
                        && ["input", "output"]
                            .iter()
                            .all(
                                |direction| audio[*direction]["format"]["type"] == "audio/pcm"
                                    && audio[*direction]["format"]["rate"] == 24000
                            ),
                    "native provider did not accept manual semantic turns and 24 kHz PCM"
                );
                break;
            }
            "session.created" | "rate_limits.updated" => {}
            _ => bail!("native session configuration rejected"),
        }
    }
    Ok(ws)
}

#[derive(Default)]
struct Playback {
    token: String,
    response: String,
    item: String,
    sent: u64,
    heard: u64,
    done: bool,
}
impl Playback {
    fn acknowledge(&mut self, c: &Value) -> Result<()> {
        let n = c["samples"].as_u64().context("samples required")?;
        ensure!(
            !self.item.is_empty()
                && c["item_id"] == self.item
                && (self.heard..=self.sent).contains(&n),
            "invalid playback position"
        );
        self.heard = n;
        Ok(())
    }
    fn accepts(&self, event: &Value) -> bool {
        !self.done && !self.response.is_empty() && event["response_id"] == self.response
    }
}

struct Native {
    ws: transport::Socket,
    routing: String,
    tools: Value,
    playback: Playback,
    captured: Option<Input>,
    seen: HashSet<String>,
    quota: super::preview::Quota,
    classifying: Option<String>,
    classifier: Worker<(Input, Route)>,
}
impl Session {
    pub(super) async fn native(&mut self, c: Value) -> Result<()> {
        ensure!(
            !self.turn.active()
                && !self.mic.active()
                && self.pcm.is_none()
                && !self.recognizer.active()
                && !self.speech.current(self.utterance)
                && !self.delegate.busy(),
            "finish current input or task before native.start"
        );
        ensure!(
            c.as_object().is_some_and(|m| m
                .keys()
                .all(|k| matches!(k.as_str(), "type" | "auto_route")))
                && c.get("auto_route").is_none_or(Value::is_boolean),
            "invalid native.start options"
        );
        let spec = &self.app.config["voice"]["native"];
        let routing = if c["auto_route"] == true {
            ensure!(
                matches!(text(spec, "routing"), "rules" | "model"),
                "native routing disabled"
            );
            text(spec, "routing")
        } else {
            "off"
        };
        if spec["protocol"] == "amphion_live" {
            let result = amphion::run(self, routing.to_owned()).await;
            self.send(json!({"type":"native.stopped","flush":true}))
                .await?;
            return result;
        }
        let ws = timeout(Duration::from_secs(12), connect(&self.app.config))
            .await
            .context("native connection timeout")??;
        let mut native = Native {
            ws,
            routing: routing.to_owned(),
            tools: spec["allowed_tools"].clone(),
            playback: Default::default(),
            captured: None,
            seen: HashSet::new(),
            quota: Default::default(),
            classifying: None,
            classifier: Default::default(),
        };
        self.send(json!({"type":"native.started","format":"pcm16le","rate":24000,"channels":1,"routing":routing})).await?;
        let result = native.run(self).await;
        native.classifier.stop().await;
        drop(native);
        self.send(json!({"type":"native.stopped","flush":true}))
            .await?;
        result
    }
}
impl Native {
    async fn run(&mut self, s: &mut Session) -> Result<()> {
        loop {
            tokio::select! {
                _=s.app.shutdown.cancelled()=>return Ok(()),
                frame=s.socket.recv()=>if !self.client(s,frame).await?{return Ok(())},
                event=read(&mut self.ws)=>self.event(s,event?).await?,
                (input,route)=self.classifier.next()=>{
                    self.classifier.stop().await;
                    self.classifying=None;
                    self.apply(s,input,route).await?;
                },
                e=s.delegate.next()=>if let Some(event)=s.delegate.project(e).await{s.send(event).await?},
            }
        }
    }
    async fn client(
        &mut self,
        s: &mut Session,
        frame: Option<Result<Message, axum::Error>>,
    ) -> Result<bool> {
        match frame {
            Some(Ok(Message::Binary(pcm))) => {
                ensure!(
                    !pcm.is_empty() && pcm.len() <= 24000 && pcm.len().is_multiple_of(2),
                    "invalid native audio frame"
                );
                write(
                    &mut self.ws,
                    json!({"type":"input_audio_buffer.append","audio":STANDARD.encode(pcm)}),
                )
                .await?;
            }
            Some(Ok(Message::Text(data))) => {
                let c: Value = serde_json::from_str(&data).unwrap_or_default();
                match text(&c, "type") {
                    "native.stop" => return Ok(false),
                    "stop" => {
                        s.stop_all().await?;
                        return Ok(false);
                    }
                    "ping" => s.send(json!({"type":"pong"})).await?,
                    "native.played" => {
                        if c["item_id"] == self.playback.item
                            && self.playback.acknowledge(&c).is_err()
                        {
                            s.send(json!({"type":"error","error":"invalid playback position"}))
                                .await?
                        }
                    }
                    "playback.stop" => self.cut(s, "client").await?,
                    "task.list" | "task.stop" | "task.status" | "task.steer" => {
                        match s.delegate.command(s.app.clone(), &c, None).await {
                            Ok(event) => s.send(event).await?,
                            Err(_) => {
                                s.send(json!({"type":"error","error":"invalid delegate control"}))
                                    .await?
                            }
                        }
                    }
                    _ => {
                        s.send(json!({"type":"error","error":"unsupported native command"}))
                            .await?
                    }
                }
            }
            Some(Ok(Message::Ping(_) | Message::Pong(_))) => {}
            _ => return Ok(false),
        }
        Ok(true)
    }
    async fn cut(&mut self, s: &mut Session, reason: &str) -> Result<()> {
        let old = std::mem::take(&mut self.playback);
        let active = !old.token.is_empty() && (!old.done || old.sent > old.heard);
        if active || reason == "client" {
            s.send(json!({"type":"playback.stopped","active":active,"reason":reason,"flush":true,"item_id":old.item})).await?;
        }
        if !old.token.is_empty() && old.response.is_empty() {
            // A second turn may arrive before response.created. The socket is
            // dedicated to one voice session, so cancel the sole pending reply.
            write(&mut self.ws, json!({"type":"response.cancel"})).await?;
        } else if !old.response.is_empty() && !old.done {
            write(
                &mut self.ws,
                json!({"type":"response.cancel","response_id":old.response}),
            )
            .await?;
        }
        if !old.item.is_empty() && old.heard < old.sent {
            write(&mut self.ws,json!({"type":"conversation.item.truncate","item_id":old.item,"content_index":0,"audio_end_ms":old.heard/24})).await?;
        }
        Ok(())
    }
    async fn apply(&mut self, s: &mut Session, input: Input, route: Route) -> Result<()> {
        s.send(json!({"type":"native.route","item_id":input.item,"route":route}))
            .await?;
        if route != Route::Chat {
            write(
                &mut self.ws,
                json!({"type":"conversation.item.delete","item_id":input.item}),
            )
            .await?;
        }
        match route {
            Route::Continue => Ok(()),
            Route::Mute => self.cut(s, "voice").await,
            Route::Chat => {
                self.cut(s, "new_turn").await?;
                s.turn_id += 1;
                self.playback.token = id();
                write(&mut self.ws,json!({"type":"response.create","response":{"metadata":{"clavis_turn":self.playback.token}}})).await
            }
            _ => {
                let command = match route {
                    Route::Delegate
                        if input.task.is_none()
                            || s.app.config["realtime"]["max_delegates"]
                                .as_u64()
                                .unwrap_or(1)
                                > 1
                            || s.app.config["realtime"]["delegate_queue"]
                                .as_u64()
                                .unwrap_or(0)
                                > 0 =>
                    {
                        json!({"type":"task.delegate","text":input.words,"planning":true,"force_model":true,"allowed_tools":self.tools})
                    }
                    Route::Steer => {
                        json!({"type":"task.steer","text":input.words,"task_id":input.task})
                    }
                    Route::Cancel => json!({"type":"task.stop","task_id":input.task}),
                    Route::Status => json!({"type":"task.status","task_id":input.task}),
                    _ => {
                        return s
                            .send(json!({"type":"native.route_rejected","reason":"delegate busy"}))
                            .await;
                    }
                };
                if route != Route::Delegate
                    && (input.task.is_none() || input.task.as_deref() != s.delegate.active_id())
                {
                    return s
                        .send(json!({"type":"native.route_rejected","reason":"stale task"}))
                        .await;
                }
                match s.delegate.command(s.app.clone(), &command, None).await {
                    Ok(event) => s.send(event).await,
                    Err(_) => {
                        s.send(json!({"type":"native.route_rejected","reason":"task unavailable"}))
                            .await
                    }
                }
            }
        }
    }
    async fn event(&mut self, s: &mut Session, e: Value) -> Result<()> {
        let item = text(&e, "item_id");
        match text(&e, "type") {
            "input_audio_buffer.speech_started" => {
                ensure!(
                    label(item) && self.seen.len() < 4096,
                    "invalid native input id or session limit"
                );
                if !self.seen.insert(item.to_owned()) {
                    return Ok(());
                }
                self.classifier.stop().await;
                if let Some(old) = self.classifying.take() {
                    write(
                        &mut self.ws,
                        json!({"type":"conversation.item.delete","item_id":old}),
                    )
                    .await?;
                }
                s.speech.age();
                self.captured = Some(Input {
                    item: item.into(),
                    words: String::new(),
                    task: s.delegate.active_id().map(str::to_owned),
                });
                s.send(json!({"type":"native.speech_started","item_id":item}))
                    .await?;
            }
            "conversation.item.input_audio_transcription.completed"
            | "conversation.item.input_audio_transcription.failed" => {
                if !self.captured.as_ref().is_some_and(|i| i.item == item) {
                    return Ok(());
                }
                let mut input = self.captured.take().unwrap();
                let words = text(&e, "transcript");
                ensure!(words.len() <= 16384, "native transcript too long");
                if e["type"] == "conversation.item.input_audio_transcription.failed"
                    || words.is_empty()
                {
                    write(
                        &mut self.ws,
                        json!({"type":"conversation.item.delete","item_id":item}),
                    )
                    .await?;
                    return s
                        .send(json!({"type":"native.transcription_failed","item_id":item}))
                        .await;
                }
                input.words = words.to_owned();
                s.send(json!({"type":"native.transcript","item_id":item,"text":words}))
                    .await?;
                if let Some(route) = route::immediate(&s.speech, words, self.routing != "off") {
                    self.apply(s, input, route).await?;
                } else if self.routing == "model"
                    && self
                        .quota
                        .admit(self.seen.len() as u64, tokio::time::Instant::now())
                {
                    let app = s.app.clone();
                    self.classifying = Some(input.item.clone());
                    self.classifier.start(move |tx| async move {
                        let route = route::classify(app, &input).await;
                        let _ = tx.send((input, route)).await;
                    });
                } else {
                    self.apply(s, input, Route::Chat).await?;
                }
            }
            "response.created" => {
                let r = &e["response"];
                let rid = text(r, "id");
                ensure!(label(rid), "invalid native response id");
                if self.playback.token.is_empty()
                    || r["metadata"]["clavis_turn"] != self.playback.token
                {
                    write(
                        &mut self.ws,
                        json!({"type":"response.cancel","response_id":rid}),
                    )
                    .await?;
                } else if self.playback.response.is_empty() {
                    self.playback.response = rid.into();
                }
            }
            "response.output_audio.delta" | "response.audio.delta" if self.playback.accepts(&e) => {
                let p = &mut self.playback;
                ensure!(
                    label(item)
                        && e.get("content_index").is_none_or(|i| i == 0)
                        && (p.item.is_empty() || item == p.item),
                    "unexpected native audio track"
                );
                let bytes = STANDARD
                    .decode(text(&e, "delta"))
                    .ok()
                    .context("invalid native PCM")?;
                ensure!(
                    !bytes.is_empty() && bytes.len().is_multiple_of(2) && bytes.len() <= 128 * 1024,
                    "invalid native PCM length"
                );
                p.sent += bytes.len() as u64 / 2;
                ensure!(p.sent <= 24000 * 600, "native reply too long");
                if p.item.is_empty() {
                    p.item = item.to_owned();
                    s.send(json!({"type":"playback.started","item_id":item,"response_id":p.response,"format":"pcm16le","rate":24000,"channels":1})).await?;
                }
                timeout(
                    Duration::from_secs(5),
                    s.socket.send(Message::Binary(bytes.into())),
                )
                .await??;
            }
            "response.output_audio_transcript.done" | "response.audio_transcript.done"
                if self.playback.accepts(&e) =>
            {
                let words = text(&e, "transcript");
                if !words.is_empty() && words.len() <= 16384 {
                    s.speech.played(words);
                    s.send(json!({"type":"native.reply","text":words,"item_id":item}))
                        .await?;
                }
            }
            "response.done" | "response.cancelled" => {
                let p = &mut self.playback;
                if !p.done && !p.response.is_empty() && e["response"]["id"] == p.response {
                    p.done = true;
                    let ok = e["response"]["status"] == "completed";
                    s.send(json!({"type":"native.response_done","response_id":p.response,"samples":p.sent,"ok":ok})).await?;
                }
            }
            "error" if e["error"]["code"] != "response_cancel_not_active" => {
                bail!("native speech provider error")
            }
            _ => {}
        }
        Ok(())
    }
}
