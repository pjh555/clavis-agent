//! Both typed and spoken requests go through the shared runtime's policy,
//! approval and execution path. Inference and playback share one task lifetime.
mod phrases;
mod playback;

use super::codec::Synthesizer;
use crate::{
    domain::{Work, text},
    protocol::Progress,
    runtime::App,
};
use anyhow::{Result, bail, ensure};
use phrases::{Phrase, Phrases};
use serde_json::{Value, json};
use tokio::sync::mpsc;
use tokio_util::sync::CancellationToken;

pub(super) enum TurnEvent {
    Wire(Value),
    Speaking(String, &'static str, CancellationToken),
    Pcm(Vec<u8>, CancellationToken),
    Done,
}

#[derive(Clone)]
pub(super) enum Output {
    None,
    Local,
    Client,
    Pcm(Synthesizer, bool),
}
impl Output {
    pub(super) fn parse(app: &App, c: &Value, mic: bool) -> Result<Self> {
        validate(c)?;
        Ok(match text(c, "output") {
            "" if mic && app.voice.auto() => Self::Local,
            "" | "none" => Self::None,
            "client" => Self::Client,
            "pcm" => Self::Pcm(
                Synthesizer::load(&app.config["voice"])?,
                c["streaming_tts"] == true && app.config["realtime"]["streaming_tts"] == true,
            ),
            _ => bail!("unsupported output"),
        })
    }
    fn format(&self) -> &'static str {
        match self {
            Self::None => "none",
            Self::Local => "local",
            Self::Client => "text",
            Self::Pcm(..) => "pcm16le",
        }
    }
    fn incremental(&self, work: &Work) -> bool {
        // Use the effective, intersected scope. A partially streamed tool
        // answer cannot be recalled after a provider has spoken it.
        plain_discussion(work) && !matches!(self, Self::None | Self::Pcm(_, false))
    }
}

pub(super) fn plain_discussion(work: &Work) -> bool {
    work.use_model
        && work.workflow.is_none()
        && work.actions.is_empty()
        && work.scope.allowed.as_ref().is_some_and(Vec::is_empty)
}

pub(super) fn validate(c: &Value) -> Result<()> {
    ensure!(
        c.get("streaming_tts").is_none_or(Value::is_boolean),
        "streaming_tts must be boolean"
    );
    ensure!(
        c["streaming_tts"] != true || c["output"] == "pcm",
        "streaming_tts requires PCM output"
    );
    Ok(())
}

pub(super) fn request(command: &Value, session: &str, context: Option<Value>) -> Value {
    let mut body = json!({"message":command["text"],"session_id":session});
    if let Some(value) = context {
        body["context"] = value;
    }
    for key in [
        "agent_id",
        "memory_namespace",
        "attachments",
        "planning",
        "required_checks",
        "required_commands",
        "required_changes",
        "allowed_commands",
        "allowed_write_paths",
        "force_model",
        "options",
        "disabled_tools",
        "denied_tools",
        "discussion_only",
        "allowed_tools",
        "tool_allowlist",
    ] {
        if let Some(value) = command.get(key) {
            body[key] = value.clone();
        }
    }
    body
}

pub(super) async fn run(
    app: App,
    work: Work,
    tx: mpsc::Sender<TurnEvent>,
    output: Output,
    mute: tokio_util::sync::CancellationToken,
) {
    let speak = work.use_model && !matches!(output, Output::None);
    let incremental = output.incremental(&work);
    let (events, mut rx) = mpsc::channel(32);
    let (audio, phrases) = mpsc::channel::<Phrase>(8);
    let inference = async {
        let answer = app.start(work, Some(events));
        let mut draft = Phrases::new(matches!(output, Output::Pcm(_, true)));
        let gather = async {
            loop {
                let event = tokio::select! {
                    event=rx.recv()=>match event {Some(v)=>v,None=>break},
                    _=draft.wait()=>{draft.flush(&audio);continue}
                };
                match &event {
                    Progress::Superseded => draft.interrupt(),
                    Progress::Delta(chunk) if incremental => draft.push(chunk, &audio),
                    _ => (),
                }
                if tx.send(TurnEvent::Wire(event.legacy())).await.is_err() {
                    break;
                }
            }
        };
        let (answer, ()) = tokio::join!(answer, gather);
        if draft.audible() && !matches!(&answer,Ok(v) if v["status"]=="succeeded") {
            // The client may have buffered PCM even if synthesis has already completed.
            draft.interrupt();
            let _ = tx
                .send(TurnEvent::Wire(Progress::Superseded.legacy()))
                .await;
        }
        match answer {
            Ok(v) => {
                // Cancel queued and prefetched speech before exposing a failed result.
                let last = draft.finish(&v);
                let packet = json!({
                    "type":"response.done","text":v["reply"],"status":v["status"],
                    "task_id":v["task_id"],"approval_id":v["approval_id"],
                    "preview":v["preview"],"error":v["error"]
                });
                let _ = tx.send(TurnEvent::Wire(packet)).await;
                if speak && let Some(last) = last {
                    let _ = audio.send(last).await;
                }
            }
            Err(e) => {
                draft.interrupt();
                let _ = tx
                    .send(TurnEvent::Wire(
                        json!({"type":"error","error":e.to_string()}),
                    ))
                    .await;
            }
        }
        drop(audio);
    };
    // Drop the receiver on mute so inference can never block on a full audio queue.
    let playback = async {
        tokio::select! { biased;
            _=mute.cancelled()=>{},
            _=output.playback(&app, &tx, phrases)=>{},
        }
    };
    tokio::join!(inference, playback);
    let _ = tx.send(TurnEvent::Done).await;
}

#[test]
fn client_cannot_supply_a_session_or_inline_context() {
    let command = json!({"text":"go","session_id":"other","context":{"evil":true},"allowed_tools":[],"allowed_write_paths":["test"],"agent_id":"a","memory_namespace":"note"});
    let body = request(&command, "real", None);
    assert_eq!(body["session_id"], "real");
    assert_eq!(body["agent_id"], "a");
    assert_eq!(body["memory_namespace"], "note");
    assert_eq!(body["allowed_tools"], json!([]));
    assert_eq!(body["allowed_write_paths"], json!(["test"]));
    assert!(body["context"].is_null());
}
#[test]
fn a_full_audio_queue_coalesces_without_losing_text_or_replaying_the_answer() {
    let (tx, mut rx) = mpsc::channel(1);
    let mut draft = Phrases::default();
    draft.push("第一段。", &tx);
    draft.push("第二段。", &tx);
    draft.push("第三段。", &tx);
    assert_eq!(rx.try_recv().unwrap().words, "第一段。");
    let last = draft.finish(&json!({"status":"succeeded","reply":"full answer"}));
    assert_eq!(last.unwrap().words, "第二段。第三段。");
}

#[test]
fn correction_stops_playing_and_queued_speech_and_resets_the_draft() {
    let (tx, mut rx) = mpsc::channel(4);
    let mut draft = Phrases::default();
    draft.push("旧回复。", &tx);
    let playing = rx.try_recv().unwrap();
    draft.push("继续。", &tx);
    draft.push("旧草稿", &tx);
    draft.interrupt();
    assert!(playing.stop.is_cancelled());
    assert!(rx.try_recv().unwrap().stop.is_cancelled());
    let replacement = draft
        .finish(&json!({"status":"succeeded","reply":"新回复"}))
        .unwrap();
    assert_eq!(replacement.words, "新回复");
    assert!(!replacement.stop.is_cancelled());
}
