//! One socket writer multiplexes independent input, foreground, speech and
//! delegated work. Nothing except an explicit user request starts a turn.
mod asr_wire;
mod codec;
mod context;
mod dates;
mod delegate;
mod feedback;
mod mandarin;
mod native;
mod offline;
mod paraformer;
mod pcm;
mod preview;
mod progressive;
mod resident;
mod speech;
mod transport;
mod turn;
mod vits;
mod vosk;

use crate::{
    audio::{Edge, Speech},
    domain::{PreparedReply, id, text},
    runtime::App,
};
use anyhow::{Context, Result, bail, ensure};
use axum::{
    extract::{
        State,
        ws::{Message, WebSocket, WebSocketUpgrade},
    },
    http::StatusCode,
    response::{IntoResponse, Response},
};
pub(crate) use resident::ResidentPool;
use serde_json::{Value, json};
use speech::{Hearing, Intent, SpeechGate};
use tokio::{
    sync::mpsc,
    task::JoinSet,
    time::{Duration, timeout},
};
use turn::{Output, TurnEvent};

pub(crate) fn validate_config(cfg: &Value) -> Result<()> {
    native::validate(cfg)?;
    for (key, min, max) in [("max_delegates", 1, 8), ("delegate_queue", 0, 32)] {
        ensure!(
            cfg["realtime"]
                .get(key)
                .is_none_or(|v| v.as_u64().is_some_and(|n| (min..=max).contains(&n))),
            "invalid realtime.{key}"
        );
    }
    if let Some(value) = cfg["voice"].get("transcriber") {
        ensure!(
            matches!(
                value.as_str(),
                Some("pocketsphinx" | "paraformer" | "hybrid" | "local" | "provider" | "vosk")
            ),
            "invalid voice.transcriber"
        );
        if matches!(value.as_str(), Some("paraformer" | "hybrid"))
            && cfg["voice"]["enabled"] == true
        {
            ensure!(
                value != "hybrid" || cfg["realtime"]["streaming_asr"] == true,
                "hybrid requires streaming_asr and voice.vosk"
            );
            paraformer::Paraformer::validate(&cfg["voice"])?;
        }
        if value == "pocketsphinx" && cfg["voice"]["enabled"] == true {
            offline::model(&cfg["voice"])?;
        }
    }
    for key in [
        "streaming_asr",
        "streaming_tts",
        "mandarin",
        "confirm_dates",
        "confirm_times",
        "require_wake_word",
        "early_wake",
    ] {
        ensure!(
            cfg["realtime"].get(key).is_none_or(Value::is_boolean),
            "realtime.{key} must be boolean"
        );
    }
    ensure!(
        cfg["realtime"]["early_wake"] != true || cfg["realtime"]["require_wake_word"] == true,
        "early_wake requires require_wake_word"
    );
    ensure!(
        cfg["realtime"]["confirm_dates"] != true || cfg["realtime"]["mandarin"] == true,
        "confirm_dates requires mandarin"
    );
    ensure!(
        cfg["realtime"]["confirm_times"] != true || cfg["realtime"]["mandarin"] == true,
        "confirm_times requires mandarin"
    );
    if cfg["realtime"]["require_wake_word"] == true {
        let wake = text(&cfg["voice"], "wake_word");
        ensure!(
            cfg["voice"]["wake_word_enabled"] == true
                && !wake.is_empty()
                && wake.len() <= 128
                && wake.chars().all(|c| c.is_alphanumeric() || c == ' '),
            "realtime.require_wake_word requires voice.wake_word_enabled and an alphanumeric voice.wake_word (spaces allowed, max 128 bytes)"
        );
    }
    if cfg["realtime"]["streaming_asr"] == true {
        vosk::Endpoint::load(&cfg["voice"])?;
    }
    if cfg["realtime"]["streaming_tts"] == true || cfg["voice"]["tts"]["engine"] == "vits" {
        codec::Synthesizer::load(&cfg["voice"])?;
    }
    Ok(())
}
pub async fn upgrade(State(app): State<App>, ws: WebSocketUpgrade) -> Response {
    if app.config["realtime"]["enabled"] != true {
        return StatusCode::NOT_FOUND.into_response();
    }
    ws.max_message_size(128 * 1024)
        .max_frame_size(128 * 1024)
        .on_upgrade(move |socket| async move {
            let Ok(_permit) = app.realtime.try_acquire() else {
                return;
            };
            let mut session = Session::new(app.clone(), socket);
            let _ = timeout(Duration::from_secs(3600), session.run()).await;
            session.close().await;
        })
}

/// Each generation owns its channel. Stop joins the producer before reuse and
/// drops all unsent events, even if the producer already finished.
struct Worker<T> {
    tasks: JoinSet<()>,
    queue: Option<mpsc::Receiver<T>>,
}
impl<T> Default for Worker<T> {
    fn default() -> Self {
        Self {
            tasks: JoinSet::new(),
            queue: None,
        }
    }
}
impl<T> Worker<T> {
    fn active(&self) -> bool {
        self.queue.is_some()
    }
    async fn stop(&mut self) {
        self.queue = None;
        self.tasks.shutdown().await;
    }
    fn start<F: Future<Output = ()> + Send + 'static>(
        &mut self,
        f: impl FnOnce(mpsc::Sender<T>) -> F,
    ) {
        debug_assert!(!self.active());
        let (tx, rx) = mpsc::channel(32);
        self.queue = Some(rx);
        self.tasks.spawn(f(tx));
    }
    async fn next(&mut self) -> T {
        if let Some(q) = &mut self.queue {
            if let Some(v) = q.recv().await {
                return v;
            }
            self.queue = None;
        }
        std::future::pending().await
    }
}

struct Session {
    app: App,
    socket: WebSocket,
    sid: String,
    seq: u64,
    turn_id: u64,
    playback: tokio_util::sync::CancellationToken,
    turn: Worker<TurnEvent>,
    discussion_turn: bool,
    mic: Worker<Hearing>,
    speech: SpeechGate,
    dates: dates::Guard,
    wake: Option<String>,
    preview: preview::Preview,
    progressive: progressive::Progressive,
    stream: vosk::Stream,
    recognizer: Worker<(u64, Result<String>)>,
    pcm: Option<pcm::Input>,
    audio_options: Value,
    utterance: u64,
    topics: context::Topics,
    delegate: delegate::Delegate,
    feedback: feedback::Feedback,
}
impl Session {
    fn new(app: App, socket: WebSocket) -> Self {
        let wake = (app.config["realtime"]["require_wake_word"] == true)
            .then(|| text(&app.config["voice"], "wake_word").to_owned());
        let speech = SpeechGate::new(app.config["realtime"]["mandarin"] == true);
        let dates = dates::Guard::new(
            app.config["realtime"]["confirm_dates"] == true,
            app.config["realtime"]["confirm_times"] == true,
        );
        Self {
            dates,
            app,
            socket,
            sid: id(),
            seq: 0,
            turn_id: 0,
            playback: Default::default(),
            turn: Worker::default(),
            discussion_turn: false,
            mic: Worker::default(),
            speech,
            wake,
            preview: preview::Preview::default(),
            progressive: progressive::Progressive::default(),
            stream: vosk::Stream::default(),
            recognizer: Worker::default(),
            pcm: None,
            audio_options: Value::Null,
            utterance: 0,
            topics: context::Topics::default(),
            delegate: delegate::Delegate::default(),
            feedback: Default::default(),
        }
    }
    async fn close(&mut self) {
        tokio::join!(
            self.turn.stop(),
            self.recognizer.stop(),
            self.stream.cancel(),
            self.progressive.cancel(),
            self.mic.stop(),
            self.preview.stop()
        );
        let _ = self.delegate.stop(&self.app).await;
        let _ = self.app.revoke_session(&self.sid);
    }
    async fn send(&mut self, mut v: Value) -> Result<()> {
        self.seq += 1;
        v["seq"] = json!(self.seq);
        v["turn_id"] = json!(self.turn_id);
        v["session_id"] = json!(self.sid);
        timeout(
            Duration::from_secs(5),
            self.socket.send(Message::Text(v.to_string().into())),
        )
        .await??;
        Ok(())
    }
    async fn interrupt(&mut self, reset_pcm: bool) -> Result<()> {
        self.speech.cancel();
        if reset_pcm {
            self.dates.reset();
        }
        if reset_pcm && let Some(pcm) = &mut self.pcm {
            pcm.reset(&self.app.config["voice"]);
        }
        let was_running = self.turn.active();
        tokio::join!(
            self.turn.stop(),
            self.recognizer.stop(),
            self.stream.cancel(),
            self.progressive.cancel(),
            self.preview.stop()
        );
        let n = self.app.revoke_session(&self.sid)?;
        if was_running {
            self.send(json!({"type":"turn.cancelled"})).await?;
        }
        if n > 0 {
            self.send(json!({"type":"approval.revoked","count":n}))
                .await?;
        }
        Ok(())
    }
    async fn stop_all(&mut self) -> Result<()> {
        self.feedback.enabled = false;
        self.interrupt(true).await?;
        // Discard partial local capture and queued microphone results from
        // before an explicit stop, while keeping the listening mode enabled.
        if self.mic.active() {
            self.mic.stop().await;
            self.audio_options["_offset"] = json!(self.utterance);
            let app = self.app.clone();
            self.mic.start(move |tx| speech::capture(app, tx));
        }
        self.topics.clear();
        if self.delegate.stop(&self.app).await? {
            self.send(json!({"type":"task.stopped","cancelled":true}))
                .await?;
        }
        self.send(json!({"type":"stopped"})).await
    }

    async fn run(&mut self) -> Result<()> {
        self.send(json!({"type":"session.ready","version":2,"audio":false,
            "mandarin":self.app.config["realtime"]["mandarin"]==true,
            "confirm_dates":self.dates.confirm_dates,
            "confirm_times":self.dates.confirm_times,
            "require_wake_word":self.wake.is_some(),
            "early_wake_available":self.app.config["realtime"]["early_wake"]==true,
            "preview_available":self.wake.is_none() && !self.dates.enabled() && self.app.config["realtime"]["preview"]==true,
            "streaming_tts_available":self.app.config["realtime"]["streaming_tts"]==true,
            "voice_transcriber":self.app.config["voice"]["transcriber"].as_str().unwrap_or("vosk"),
            "streaming_asr_available":self.app.config["realtime"]["streaming_asr"]==true,
            "progressive_asr_available":self.app.config["realtime"]["progressive_asr"]==true,
            "speculative_reply_available":self.wake.is_none() && !self.dates.enabled() && self.app.config["realtime"]["speculative_reply"]==true,
            "native_available":self.app.config["voice"]["native"]["enabled"]==true,
            "capabilities":["feedback.subscribe","steer","speech","pcm16le","context","task.list","task.delegate","playback.stop","speech.steer"]}))
            .await?;
        let mut timer = tokio::time::interval(Duration::from_millis(750));
        timer.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        loop {
            let outcome = tokio::select! {
                _=timer.tick(),if self.feedback.enabled=>self.offer_feedback().await,
                _ = self.app.shutdown.cancelled() => break,
                _ = self.dates.expiry() => { self.dates.expire(); continue; },
                frame = self.socket.recv() => match frame {
                    None | Some(Err(_)) | Some(Ok(Message::Close(_))) => break,
                    Some(Ok(Message::Text(t))) => self.handle(serde_json::from_str(&t).unwrap_or(Value::Null)).await,
                    Some(Ok(Message::Binary(blob))) => self.samples(&blob).await,
                    _=>continue,
                },
                event = self.delegate.next()=>match self.delegate.project(event).await {
                    Some(packet)=>self.send(packet).await,
                    None=>continue,
                },
                (seq,packet)=self.preview.next(&self.app)=>{
                    if self.speech.current(seq){self.send(packet).await}else{self.preview.stop().await;continue}
                }
                event = self.turn.next()=>self.reply(event).await,
                hearing = self.mic.next()=>self.hear(hearing).await,
                (seq, samples, words) = self.progressive.next() => {
                    let words = self.progressive.accept(words,self.audio_options["early_wake"]==true).await;
                    let Some(input) = self.pcm.as_ref().filter(|p| !p.ended && self.speech.current(seq)) else {continue};
                    // A slow local decoder can span several input chunks. Offer
                    // just the newest voiced prefix, never a backlog of copies.
                    if matches!(input.asr,pcm::Asr::Paraformer(_)) {
                        self.progressive.offer(seq,input);
                    }
                    let Some(words) = words else {continue};
                    self.partial(seq, &words, Some(samples)).await
                }
                (seq,event)=self.stream.next()=>self.on_stream(seq,event).await,
                (id,answer)=self.recognizer.next()=>{
                    self.recognizer.stop().await;
                    match answer{
                        Ok(words)=>self.finish(id,&words).await,
                        Err(e)=>{self.speech.cancel();self.preview.stop().await;Err(e)}
                    }
                }
            };
            if let Err(e) = outcome {
                self.send(json!({"type":"error","error":e.to_string()}))
                    .await?;
            }
        }
        Ok(())
    }
    async fn on_stream(&mut self, seq: u64, event: vosk::Event) -> Result<()> {
        if !self.speech.current(seq) {
            self.stream.cancel().await;
            return Ok(());
        }
        let ended = self.pcm.as_ref().is_some_and(|p| p.ended);
        match event {
            vosk::Event::Partial(samples, words) if !ended => {
                self.partial(seq, &words, Some(samples)).await
            }
            vosk::Event::Partial(..) => Ok(()),
            vosk::Event::Final(answer) => {
                if self.hybrid() {
                    // A transport failure or premature result is advisory.
                    // Never pass the Vosk final to the conversation in this mode.
                    return self.lost_prefix(seq).await;
                }
                self.stream.cancel().await;
                match answer {
                    Ok(words) if ended => self.finish(seq, &words).await,
                    other => {
                        self.speech.cancel();
                        self.preview.stop().await;
                        other?;
                        bail!("unexpected early ASR final")
                    }
                }
            }
        }
    }
    fn hybrid(&self) -> bool {
        self.pcm.as_ref().is_some_and(|p| p.asr.hybrid())
    }
    async fn lost_prefix(&mut self, seq: u64) -> Result<()> {
        tokio::join!(self.stream.cancel(), self.preview.stop());
        self.send(json!({"type":"speech.partial_unavailable","utterance":seq,
            "source":"vosk","final_source":"paraformer"}))
            .await
    }
    async fn reply(&mut self, event: TurnEvent) -> Result<()> {
        // Audio may already be queued when the client requests silence.
        if self.playback.is_cancelled()
            && match &event {
                TurnEvent::Speaking(..) | TurnEvent::Pcm(..) => true,
                TurnEvent::Wire(v) => {
                    v["type"] == "playback.finished" || v["type"] == "feedback.ready"
                }
                TurnEvent::Done => false,
            }
        {
            return Ok(());
        }
        let packet = match event {
            TurnEvent::Wire(v) => {
                self.feedback_packet(&v)?;
                v
            }
            TurnEvent::Speaking(phrase, format, stop) => {
                if stop.is_cancelled() {
                    return Ok(());
                }
                self.speech.played(&phrase);
                match format {
                    "text" => json!({"type":"playback.started","format":"text","text":phrase}),
                    "pcm16le" => {
                        json!({"type":"playback.started","format":"pcm16le","rate":24000,"channels":1})
                    }
                    _ => json!({"type":"playback.started","format":"local"}),
                }
            }
            TurnEvent::Pcm(samples, stop) => {
                if !stop.is_cancelled() {
                    timeout(
                        Duration::from_secs(5),
                        self.socket.send(Message::Binary(samples.into())),
                    )
                    .await??;
                }
                return Ok(());
            }
            TurnEvent::Done => {
                self.turn.stop().await;
                json!({"type":"turn.done"})
            }
        };
        self.send(packet).await
    }
    async fn begin(&mut self) -> Result<()> {
        // Ambient speech must not cancel playback, tools or approvals. When a
        // wake word is required, supersede only the preceding ASR generation.
        let targeted = self.audio_options.get("steer_task_id").is_some();
        let event = if self.wake.is_some() || targeted {
            tokio::join!(
                self.recognizer.stop(),
                self.stream.cancel(),
                self.progressive.cancel(),
                self.preview.stop()
            );
            if self.wake.is_some() {
                "speech.detected"
            } else {
                "speech.started"
            }
        } else {
            self.interrupt(false).await?;
            "speech.started"
        };
        self.utterance += 1;
        self.speech.begin(self.utterance);
        self.dates.begin();
        self.send(json!({"type":event,"utterance":self.utterance}))
            .await
    }
    fn transcript<'a>(&self, words: &'a str) -> std::borrow::Cow<'a, str> {
        if self.app.config["realtime"]["mandarin"] == true
            && self.audio_options["discussion_only"] == true
        {
            mandarin::compact(words)
        } else {
            std::borrow::Cow::Borrowed(words)
        }
    }
    async fn partial(&mut self, seq: u64, words: &str, samples: Option<usize>) -> Result<()> {
        if self.dates.enabled() {
            // Do not expose a day or time extracted from undirected background speech.
            let body = match self.wake.as_deref() {
                Some(wake) if !self.speech.is_echo(words) => mandarin::directed(words, wake),
                Some(_) => None,
                None => Some(words),
            };
            if let Some(body) = body {
                self.dates.observe(body)
            }
        }
        // Even a seemingly correct wake prefix can disappear in a revision.
        if let Some(wake) = self.wake.as_deref() {
            if self.audio_options.get("steer_task_id").is_none()
                && self.audio_options["early_wake"] == true
                && self.discussion_turn
                && self.turn.active()
                && let Some(samples) = samples
                && self.speech.stable_wake(words, wake, samples)
            {
                // Stop only this foreground discussion. Keep the ASR generation,
                // approvals and background work intact until the final verdict.
                self.turn.stop().await;
                self.send(json!({"type":"turn.cancelled","reason":"early_wake",
                    "utterance":seq,"samples":samples}))
                    .await?;
            }
            return Ok(());
        }
        let mut packet =
            json!({"type":"speech.partial","utterance":seq,"text":self.transcript(words)});
        if self.dates.conflicting_prefixes() {
            packet["date_conflict"] = json!(true);
        }
        if self.dates.conflicting_times() {
            packet["time_conflict"] = json!(true);
        }
        if let Some(samples) = samples {
            packet["source"] = if self.hybrid() {
                json!("vosk")
            } else {
                self.audio_options["transcriber"].clone()
            };
            packet["samples"] = json!(samples);
        }
        if self.audio_options.get("steer_task_id").is_none()
            && !self.dates.enabled()
            && let Some(mode) =
                preview::Mode::select(&self.app.config, &self.audio_options, &self.sid)
        {
            if matches!(mode, preview::Mode::Reply(_))
                && self.speech.classify(words) != Intent::Request
            {
                self.preview.stop().await;
            } else {
                let revision = self.preview.replace(seq, words, mode).await;
                packet["revision"] = json!(revision);
            }
        }
        self.send(packet).await
    }
    async fn finish(&mut self, seq: u64, words: &str) -> Result<()> {
        if !self.speech.current(seq) {
            return Ok(());
        }
        let directed = match self.wake.as_deref() {
            Some(wake) if !self.speech.is_echo(words) => mandarin::directed(words, wake),
            Some(_) => None,
            None => Some(words),
        };
        let Some(intent) = self.speech.finish(seq, directed.unwrap_or_default()) else {
            return Ok(());
        };
        let draft = self.preview.finish(seq, words).await;
        if self.wake.is_some() {
            if intent == Intent::Ignore {
                return self
                    .send(json!({"type":"speech.ignored","utterance":seq}))
                    .await;
            }
            if self.audio_options.get("steer_task_id").is_none() {
                self.interrupt(false).await?;
            }
            self.send(json!({"type":"speech.started","utterance":seq}))
                .await?;
        }
        let words = self.transcript(directed.unwrap_or_default());
        let mut packet = json!({"type":"speech.final","utterance":seq,"text":words});
        if intent == Intent::Request {
            let decision = self.dates.finish(seq, &words, &self.audio_options);
            match decision {
                dates::Verdict::Proceed => {}
                dates::Verdict::Hold(event) => return self.send(event).await,
                dates::Verdict::Ignore(reason) => {
                    return self
                        .send(json!({"type":"speech.ignored","utterance":seq,"reason":reason}))
                        .await;
                }
                dates::Verdict::Corrected {
                    seq: previous,
                    text,
                    method,
                    field,
                } => {
                    packet["text"] = json!(text);
                    packet["corrects"] = json!(previous);
                    packet[field] = json!(method);
                }
            }
        }
        if self.hybrid() {
            packet["source"] = json!("paraformer");
        }
        let accepted = packet["text"].clone();
        self.send(packet).await?;
        // The capture owner pins the delegate before transcription. A final
        // transcript may never retarget a newer task or change its grants.
        if let Some(task) = self.audio_options.get("steer_task_id")
            && intent != Intent::Ignore
        {
            self.delegate.check_target(task)?;
            let kind = if intent == Intent::Stop {
                "task.stop"
            } else {
                "task.steer"
            };
            let command = json!({"type":kind,"task_id":task,"text":accepted});
            let result = self
                .delegate
                .command(self.app.clone(), &command, None)
                .await?;
            return self.send(result).await;
        }
        match intent {
            Intent::Request => {
                let mut request = self.audio_options.clone();
                if self.audio_options["schedule_voice"] == true {
                    let words = accepted.as_str().unwrap_or_default().trim();
                    if let Some(task) = words
                        .strip_prefix("后台执行")
                        .or_else(|| words.strip_prefix("请在后台"))
                        .or_else(|| words.strip_prefix("run in background "))
                    {
                        let mut ack=self.app.schedule(&json!({"message":task.trim(),"schedule":{"notify":true},"allowed_tools":self.app.config["scheduler"]["voice_tools"]}))?;
                        ack["type"] = json!("task.scheduled");
                        return self.send(ack).await;
                    }
                    request["discussion_only"] = json!(true);
                }
                // Spoken text cannot invoke the explicit /tool shortcut.
                request["force_model"] = json!(true);
                request["text"] = accepted;
                self.launch(request, true, draft).await
            }
            Intent::Stop => self.stop_all().await,
            Intent::Ignore => {
                self.send(json!({"type":"speech.ignored","utterance":seq}))
                    .await
            }
        }
    }
    async fn hear(&mut self, hearing: Hearing) -> Result<()> {
        match hearing {
            Hearing::Input(Speech::Started(_)) => self.begin().await,
            Hearing::Input(Speech::Final(seq, words)) => {
                // Microphone sequence is local to one stream and starts at one.
                let base = self.audio_options["_offset"].as_u64().unwrap_or(0);
                self.finish(seq + base, &words).await
            }
            Hearing::Ended(error) => {
                self.mic.stop().await;
                self.dates.reset();
                self.speech.cancel();
                self.send(json!({"type":"audio.stopped","error":error}))
                    .await
            }
        }
    }
    async fn samples(&mut self, blob: &[u8]) -> Result<()> {
        let edges = self
            .pcm
            .as_mut()
            .context("start PCM input first")?
            .receive(blob)?;
        for edge in edges {
            match edge {
                Edge::Start => {
                    self.pcm.as_mut().unwrap().ended = false;
                    self.begin().await?;
                    if let Some(endpoint) = self.pcm.as_ref().unwrap().asr.stream() {
                        self.stream.start(
                            self.utterance,
                            endpoint.clone(),
                            self.audio_options["early_wake"] == true,
                        );
                    }
                }
                Edge::End(pcm) => {
                    if self.hybrid() {
                        // The retained VAD buffer is complete. Drop the streaming
                        // worker and its queue without waiting for remote EOF.
                        self.stream.end_prefix();
                        self.preview.end_input().await;
                    } else if self.audio_options["progressive_asr"] == true {
                        tokio::join!(self.progressive.cancel(), self.preview.end_input());
                    }
                    let input = self.pcm.as_mut().unwrap();
                    input.ended = true;
                    let asr = input.asr.clone();
                    let seq = self.utterance;
                    self.send(json!({"type":"speech.ended","utterance":seq,"samples":pcm.len()/2}))
                        .await?;
                    if matches!(asr, pcm::Asr::Vosk(_)) {
                        self.preview.end_input().await;
                        self.stream.offer(&pcm, true)?;
                    } else if !matches!(asr, pcm::Asr::Client) && self.speech.current(seq) {
                        self.recognizer.start(move |tx| async move {
                            let _ = tx.send((seq, asr.recognize(&pcm).await)).await;
                        });
                    }
                }
                Edge::More => (),
            }
        }
        if self.audio_options["progressive_asr"] == true
            && self.speech.current(self.utterance)
            && let Some(input) = self.pcm.as_ref().filter(|p| !p.ended)
        {
            self.progressive.offer(self.utterance, input);
        } else if let Some(input) = self
            .pcm
            .as_ref()
            .filter(|p| !p.ended && p.asr.stream().is_some())
            && let Err(error) = self.stream.offer(input.stream_prefix(), false)
        {
            if input.asr.hybrid() {
                return self.lost_prefix(self.utterance).await;
            }
            return Err(error);
        }
        Ok(())
    }
    async fn launch(&mut self, c: Value, spoken: bool, draft: Option<PreparedReply>) -> Result<()> {
        ensure!(!text(&c, "text").is_empty(), "empty message");
        let app = self.app.clone();
        let output = Output::parse(&app, &c, spoken && self.mic.active())?;
        let request = turn::request(&c, &self.sid, self.topics.pick(&c)?);
        let mut work = app.prepare(&request, Default::default())?;
        work.prepared_reply = draft;
        self.interrupt(!spoken).await?;
        self.discussion_turn = c["discussion_only"] == true && turn::plain_discussion(&work);
        self.turn_id += 1;
        self.playback = Default::default();
        let mute = self.playback.clone();
        self.turn
            .start(move |tx| turn::run(app, work, tx, output, mute));
        Ok(())
    }
    fn validate_input(&self, c: &Value) -> Result<()> {
        if c["schedule_voice"] == true {
            let scope = &self.app.config["scheduler"]["voice_tools"];
            ensure!(
                crate::store::schedule::capacity(&self.app.config)? > 0
                    && scope.as_array().is_some_and(|a| !a.is_empty()
                        && a.iter().all(|t| matches!(
                            t.as_str(),
                            Some(
                                "list_files"
                                    | "read_file"
                                    | "search_skills"
                                    | "load_skill"
                                    | "office_get_status"
                            )
                        )))
                    && c["type"] == "audio.start"
                    && c["source"] == "pcm"
                    && c["transcriber"] == "paraformer"
                    && c.get("steer_task_id").is_none()
                    && c["discussion_only"] != true
                    && c["speculative_reply"] != true,
                "voice scheduling requires host read-only voice_tools and local PCM Paraformer"
            );
        }
        if let Some(task) = c.get("steer_task_id") {
            self.delegate.check_target(task)?;
            ensure!(
                turn::request(c, "", None).as_object().unwrap().len() == 2
                    && c.get("context_topics").is_none(),
                "steering inherits delegate scope"
            );
        }
        ensure!(
            c.get("transcriber").is_none_or(Value::is_string),
            "transcriber must be a string"
        );
        ensure!(
            !matches!(text(c, "transcriber"), "vosk" | "hybrid")
                || (c["type"] == "audio.start" && c["source"] == "pcm"),
            "Vosk requires PCM audio.start"
        );
        turn::validate(c)?;
        preview::validate(c)?;
        progressive::validate(c)?;
        if c["output"] == "pcm" {
            Output::parse(&self.app, c, false)?;
        }
        Ok(())
    }

    async fn handle(&mut self, mut c: Value) -> Result<()> {
        let app = self.app.clone();
        match text(&c, "type") {
            "feedback.subscribe" | "feedback.defer" | "feedback.ack" => {
                self.feedback_command(&c).await?
            }
            "native.start" => self.native(c).await?,
            "ping" => self.send(json!({"type":"pong"})).await?,
            "stop" => self.stop_all().await?,
            "playback.stop" => {
                self.feedback.enabled = false;
                let active = self.turn.active() && !self.playback.is_cancelled();
                self.playback.cancel();
                self.send(json!({"type":"playback.stopped","active":active}))
                    .await?;
            }
            "steer" => {
                ensure!(self.turn.active(), "no active turn");
                app.threads.steer(
                    &app.db,
                    &self.sid,
                    text(&c, "task_id"),
                    text(&c, "text").to_owned(),
                )?;
            }
            "text" => self.launch(c, false, None).await?,
            "context.publish" => {
                let ack = self.topics.publish(&c)?;
                self.send(ack).await?;
            }
            "context.list" => {
                let topics = self.topics.list();
                self.send(topics).await?;
            }
            "context.clear" => {
                self.topics.clear();
                self.send(json!({"type":"context.cleared"})).await?;
            }
            "task.list" | "task.delegate" | "task.status" | "task.stop" | "task.steer" => {
                let context = self.topics.pick(&c)?;
                let result = self.delegate.command(app, &c, context).await?;
                self.send(result).await?;
            }
            "speech.start" => {
                self.validate_input(&c)?;
                ensure!(
                    !self.mic.active() && self.pcm.is_none(),
                    "another audio input is active"
                );
                if self.audio_options.get("steer_task_id") != c.get("steer_task_id") {
                    self.dates.reset();
                }
                self.audio_options = c;
                self.begin().await?;
            }
            kind @ ("speech.partial" | "speech.final") => {
                ensure!(
                    !self.mic.active()
                        && self
                            .pcm
                            .as_ref()
                            .is_none_or(|p| matches!(p.asr, pcm::Asr::Client)),
                    "transcriber already configured"
                );
                let seq = c["utterance"].as_u64().context("utterance required")?;
                ensure!(self.speech.current(seq), "stale utterance");
                let words = c["text"].as_str().context("transcript required")?;
                ensure!(words.len() <= 16384, "transcript too large");
                if kind == "speech.partial" {
                    self.partial(seq, words, None).await?;
                } else {
                    ensure!(
                        self.pcm.as_ref().is_none_or(|p| p.ended),
                        "still receiving speech"
                    );
                    self.finish(seq, words).await?;
                }
            }
            "audio.start" => {
                self.validate_input(&c)?;
                ensure!(
                    !self.mic.active() && self.pcm.is_none(),
                    "audio already active"
                );
                let reply = match text(&c, "source") {
                    "pcm" => {
                        if matches!(text(&c, "transcriber"), "vosk" | "hybrid") {
                            ensure!(
                                app.config["realtime"]["streaming_asr"] == true,
                                "streaming ASR disabled"
                            );
                        }
                        self.pcm = Some(pcm::Input::new(
                            &app.config["voice"],
                            &c,
                            &app.asr_pool,
                            &app.shutdown,
                        )?);
                        let mut reply = json!({"type":"audio.started","source":"pcm","format":"pcm16le","rate":16000,"channels":1});
                        if let Some(transcriber) = c.get("transcriber") {
                            reply["transcriber"] = transcriber.clone();
                        }
                        let streaming = self.pcm.as_ref().unwrap().asr.stream().is_some();
                        if streaming {
                            reply["streaming_asr"] = json!(true);
                        }
                        if matches!(text(&c, "transcriber"), "paraformer" | "hybrid")
                            && app.config["voice"]["paraformer"]["resident"] == true
                        {
                            reply["resident_asr"] = json!(true);
                        }
                        if self.hybrid() {
                            reply["partial_source"] = json!("vosk");
                            reply["final_source"] = json!("paraformer");
                        }
                        if c["progressive_asr"] == true {
                            c["progressive_asr"] =
                                json!(app.config["realtime"]["progressive_asr"] == true);
                            reply["progressive_asr"] = c["progressive_asr"].clone();
                        }
                        if c["early_wake"] == true {
                            c["early_wake"] = json!(
                                app.config["realtime"]["early_wake"] == true
                                    && (streaming || c["progressive_asr"] == true)
                            );
                            reply["early_wake"] = c["early_wake"].clone();
                        }
                        reply
                    }
                    "" | "mic" => {
                        ensure!(app.voice.enabled(), "voice disabled");
                        self.mic.start(move |tx| speech::capture(app, tx));
                        c["_offset"] = json!(self.utterance);
                        json!({"type":"audio.started","source":"mic"})
                    }
                    _ => bail!("unsupported audio source"),
                };
                self.speech.cancel();
                self.dates.reset();
                self.preview.stop().await;
                self.audio_options = c;
                self.send(reply).await?;
            }
            "audio.stop" => {
                self.mic.stop().await;
                self.pcm = None;
                self.audio_options = Value::Null;
                self.interrupt(true).await?;
                self.send(json!({"type":"audio.stopped"})).await?;
            }
            _ => bail!("unknown command"),
        }
        Ok(())
    }
}
#[tokio::test]
async fn stop_joins_worker_and_discards_queued_events() {
    let mut worker = Worker::default();
    let (armed, ready) = tokio::sync::oneshot::channel();
    worker.start(|tx| async move {
        tx.send(1).await.unwrap();
        armed.send(()).unwrap();
        std::future::pending::<()>().await;
    });
    ready.await.unwrap();
    worker.stop().await;
    assert!(!worker.active() && worker.tasks.is_empty());
    worker.start(|tx| async move { tx.send(2).await.unwrap() });
    assert_eq!(worker.next().await, 2);
    worker.stop().await;
}

#[test]
fn realtime_wake_configuration_fails_closed() {
    for cfg in [
        json!({"realtime":{"mandarin":1}}),
        json!({"realtime":{"confirm_dates":true}}),
        json!({"realtime":{"confirm_times":true}}),
        json!({"realtime":{"mandarin":true,"confirm_times":"yes"}}),
        json!({"realtime":{"mandarin":true,"confirm_dates":"yes"}}),
        json!({"realtime":{"early_wake":true}}),
        json!({"realtime":{"early_wake":"yes"}}),
        json!({"realtime":{"require_wake_word":"yes"}}),
        json!({"realtime":{"require_wake_word":true}}),
        json!({"realtime":{"require_wake_word":true},"voice":{"wake_word_enabled":true,"wake_word":"   "}}),
        json!({"realtime":{"require_wake_word":true},"voice":{"wake_word_enabled":true,"wake_word":"！！"}}),
    ] {
        assert!(validate_config(&cfg).is_err(), "{cfg}");
    }
    validate_config(&json!({"realtime":{"require_wake_word":true},"voice":{"wake_word_enabled":true,"wake_word":"你好 Clavis"}})).unwrap();
}
