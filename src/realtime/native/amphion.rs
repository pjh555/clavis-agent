//! Local AmphionLive-1.0 duplex protocol. PCM is never sent through an ASR
//! or synthesizer in this process. The planner only receives final speech.
use super::*;
use std::collections::VecDeque;
use tokio::time::Instant;

fn sample(pair: &[u8]) -> i32 {
    i16::from_le_bytes([pair[0], pair[1]]) as i32
}
/// Area resampling on exact integer boundaries. One mic frame is 80 ms.
fn mic_frame(input: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(2560);
    for p in input.as_chunks::<6>().0 {
        let (a, b, c) = (sample(p), sample(&p[2..]), sample(&p[4..]));
        for x in [2 * a + b, b + 2 * c] {
            out.extend(((x / 3) as i16).to_le_bytes());
        }
    }
    out
}
#[derive(Default)]
struct State {
    mic: Vec<u8>,
    tail: Option<i32>,
    play: Playback,
    speaking: bool,
    heard: Option<(String, Instant)>,
    last: Option<(u64, String, Instant)>,
    notices: VecDeque<Value>,
    quiet_since: Option<Instant>,
}
async fn connect_local(cfg: &Value, mode: &str) -> Result<transport::Socket> {
    let mut ws = endpoint(cfg)?.connect(512 * 1024).await?;
    write(&mut ws,json!({"type":"session.start","mode":mode,"voice":cfg["voice"]["native"]["voice"],"memories":[],"prompt_language":"zh","greeting":false,"playback_feedback":false})).await?;
    let ready = read(&mut ws).await?;
    ensure!(
        ready["type"] == "session.ready"
            && ready["mode"] == mode
            && ready["output_sample_rate"] == 48000
            && ready.get("input_sample_rate").is_none_or(|v| v == 16000)
            && ready.get("frame_ms").is_none_or(|v| v == 80),
        "incompatible AmphionLive session"
    );
    if mode == "delegation" {
        ensure!(
            ready["user_asr"] == true,
            "enable AmphionLive --user-asr for delegation"
        );
        if matches!(
            text(&cfg["voice"]["native"], "feedback"),
            "status" | "summary"
        ) {
            ensure!(
                ready["result_speech"] == true,
                "AmphionLive spoken results required"
            );
        }
    }
    Ok(ws)
}
pub(super) async fn run(s: &mut Session, routing: String) -> Result<()> {
    let mode = if routing == "off" { "qa" } else { "delegation" };
    let mut ws = timeout(Duration::from_secs(12), connect_local(&s.app.config, mode))
        .await
        .context("AmphionLive timeout")??;
    s.send(json!({"type":"native.started","protocol":"amphion_live","format":"pcm16le","rate":24000,"channels":1,"routing":routing})).await?;
    let mut state = State::default();
    let mut timer = tokio::time::interval(Duration::from_millis(100));
    timer.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    loop {
        tokio::select! {
            _=s.app.shutdown.cancelled()=>break,
            frame=s.socket.recv()=>match frame{
                Some(Ok(Message::Binary(pcm)))=>{
                    ensure!(!pcm.is_empty() && pcm.len()<=24000 && pcm.len()%2==0,"invalid native audio frame");
                    state.mic.extend_from_slice(&pcm);
                    let n=state.mic.len()/3840*3840;
                    for part in state.mic[..n].as_chunks::<3840>().0{
                        timeout(Duration::from_secs(3),ws.send(Up::Binary(mic_frame(part).into()))).await??;
                    }
                    state.mic.drain(..n);
                }
                Some(Ok(Message::Text(data)))=>{
                    let c:Value=serde_json::from_str(&data).unwrap_or_default();
                    match text(&c,"type"){
                        "native.stop"=>break,
                        "stop"=>{s.stop_all().await?;break},
                        "ping"=>s.send(json!({"type":"pong"})).await?,
                        "playback.stop"=>state.cut(s,"client").await?,
                        "native.played"=>if c["item_id"]==state.play.item && state.play.acknowledge(&c).is_err(){s.send(json!({"type":"error","error":"invalid playback position"})).await?},
                        "task.list"|"task.stop"|"task.status"|"task.steer"=>control(s,c).await?,
                        _=>s.send(json!({"type":"error","error":"unsupported native command"})).await?,
                    }
                }
                Some(Ok(Message::Ping(_)|Message::Pong(_)))=>{}
                _=>break,
            },
            frame=ws.next()=>match frame{
                Some(Ok(Up::Binary(pcm)))=>state.audio(s,&pcm).await?,
                Some(Ok(Up::Text(raw)))=>state.event(s,serde_json::from_str(&raw)?,&routing).await?,
                Some(Ok(Up::Ping(_)|Up::Pong(_)))=>{}
                _=>bail!("local voice disconnected"),
            },
            job=s.delegate.next()=>if let Some(event)=s.delegate.project(job).await{
                if routing!="off"{state.notice(&event,text(&s.app.config["voice"]["native"],"feedback"))}
                s.send(event).await?;
            },
            _=timer.tick(),if !state.notices.is_empty() && !state.speaking=>{
                if state.quiet_since.is_none_or(|t|t.elapsed()>=Duration::from_millis(700)){
                    let notice=state.notices.pop_front().unwrap();
                    let result=if notice["ok"]==true{"done"}else{"failed"};
                    write(&mut ws,json!({"type":"input.text","role":"tool",
                        "text":format!("result {result} {}",text(&notice,"text")),
                        "spoken":notice["text"],"agent_event":{"kind":"result","call_id":notice["task_id"]}})).await?;
                    state.quiet_since=Some(Instant::now());
                    s.send(notice).await?;
                }
            }
        }
    }
    write(&mut ws, json!({"type":"session.end"})).await
}
async fn control(s: &mut Session, c: Value) -> Result<()> {
    let response = s
        .delegate
        .command(s.app.clone(), &c, None)
        .await
        .unwrap_or_else(|_| json!({"type":"native.route_rejected","reason":"task unavailable"}));
    s.send(response).await
}
impl State {
    fn notice(&mut self, e: &Value, policy: &str) {
        let body = &e["event"];
        if !matches!(policy, "status" | "summary")
            || !matches!(text(body, "type"), "response.done" | "error")
        {
            return;
        }
        let status = match text(body, "status") {
            "succeeded" => "已完成",
            "paused" => "已暂停",
            "waiting_approval" => "等待审批",
            "cancelled" => "已取消",
            _ => "未完成",
        };
        let mut line = format!(
            "后台任务 {} {status}。",
            text(e, "task_id").chars().take(8).collect::<String>()
        );
        if policy == "summary" && body["status"] == "succeeded" {
            let summary: String = text(body, "text")
                .chars()
                .filter(|c| !c.is_control() && !matches!(c, '<' | '>'))
                .take(160)
                .collect();
            line.push_str(&summary);
        }
        if self.notices.len() == 40 {
            self.notices.pop_front();
        }
        self.notices
            .push_back(json!({"type":"native.feedback","task_id":e["task_id"],"ok":body["status"]=="succeeded","text":line}));
    }
    async fn cut(&mut self, s: &mut Session, reason: &str) -> Result<()> {
        self.tail = None;
        let old = std::mem::take(&mut self.play);
        s.send(json!({"type":"playback.stopped","active":!old.item.is_empty(),"reason":reason,"flush":true,"item_id":old.item})).await
    }
    async fn audio(&mut self, s: &mut Session, pcm: &[u8]) -> Result<()> {
        if self.play.item.is_empty() || self.play.done {
            return Ok(());
        }
        ensure!(
            !pcm.is_empty() && pcm.len().is_multiple_of(2) && pcm.len() <= 256 * 1024,
            "invalid AmphionLive PCM"
        );
        let mut out = Vec::with_capacity(pcm.len() / 2);
        for p in pcm.as_chunks::<2>().0 {
            if let Some(x) = self.tail.take() {
                out.extend((((x + sample(p)) / 2) as i16).to_le_bytes())
            } else {
                self.tail = Some(sample(p))
            }
        }
        if !out.is_empty() {
            self.play.sent += out.len() as u64 / 2;
            ensure!(self.play.sent <= 24000 * 600, "native reply too long");
            timeout(
                Duration::from_secs(5),
                s.socket.send(Message::Binary(out.into())),
            )
            .await??;
        }
        Ok(())
    }
    async fn event(&mut self, s: &mut Session, e: Value, routing: &str) -> Result<()> {
        let words = text(&e, "text").trim();
        ensure!(words.len() <= 16384, "native transcript too long");
        match text(&e, "type") {
            "user.text" => {
                self.quiet_since = Some(Instant::now());
                self.heard = None;
                if e["final"] == true && !words.is_empty() {
                    s.send(json!({"type":"native.transcript","text":words}))
                        .await?;
                    if routing != "off" {
                        match route::immediate(&s.speech, words, true) {
                            Some(Route::Delegate) if routing == "rules" => {
                                self.delegate(s, words, e["frame"].as_u64().unwrap_or(0))
                                    .await?
                            }
                            Some(Route::Continue | Route::Mute) => {}
                            _ => self.heard = Some((words.into(), Instant::now())),
                        }
                    }
                }
            }
            "tool_call" if routing == "model" && e["name"] == "delegate" => {
                let requested = text(&e["arguments"], "text").trim();
                let frame = e["frame"].as_u64().context("missing delegation frame")?;
                if !requested.is_empty()
                    && requested.len() <= 16384
                    && self.heard.as_ref().is_some_and(|(v, t)| {
                        v == requested && t.elapsed() < Duration::from_secs(10)
                    })
                {
                    let (transcript, _) = self.heard.take().unwrap();
                    self.delegate(s, &transcript, frame).await?;
                } else {
                    s.send(json!({"type":"native.route_rejected","reason":"unverified delegation"}))
                        .await?
                }
            }
            "reply.started" => {
                self.tail = None;
                self.speaking = true;
                self.play = Playback {
                    item: id(),
                    ..Default::default()
                };
                s.send(json!({"type":"playback.started","item_id":self.play.item,"format":"pcm16le","rate":24000,"channels":1})).await?;
            }
            "yield" => {
                self.speaking = false;
                self.quiet_since = Some(Instant::now());
                self.cut(s, "yield").await?
            }
            "reply.done" => {
                self.speaking = false;
                self.quiet_since = Some(Instant::now());
                if !self.play.item.is_empty() && !self.play.done {
                    self.play.done = true;
                    if !words.is_empty() {
                        s.speech.played(words);
                        s.send(
                            json!({"type":"native.reply","item_id":self.play.item,"text":words}),
                        )
                        .await?;
                    }
                    s.send(json!({"type":"native.response_done","samples":self.play.sent,"ok":e["reason"]=="eos"})).await?;
                }
            }
            "error" => bail!("local speech provider error"),
            _ => {}
        }
        Ok(())
    }
    async fn delegate(&mut self, s: &mut Session, words: &str, frame: u64) -> Result<()> {
        if self.last.as_ref().is_some_and(|(n, v, t)| {
            (frame > 0 && frame <= *n) || (v == words && t.elapsed() < Duration::from_secs(5))
        }) {
            return Ok(());
        }
        self.last = Some((frame, words.into(), Instant::now()));
        control(s,json!({"type":"task.delegate","planning":true,"force_model":true,"allowed_tools":s.app.config["voice"]["native"]["allowed_tools"],"text":words})).await
    }
}
