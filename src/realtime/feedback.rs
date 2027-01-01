//! One authenticated playback owner. A disconnected or interrupted receiver
//! cannot consume an inbox entry merely by starting synthesis.
use super::*;
use tokio_util::sync::CancellationToken;

#[derive(Default)]
pub(super) struct Feedback {
    pub(super) enabled: bool,
    pending: Option<(i64, String)>,
}
impl Session {
    pub(super) async fn feedback_command(&mut self, c: &Value) -> Result<()> {
        if c["type"] == "feedback.subscribe" {
            ensure!(
                matches!(
                    self.app.config["voice"]["tts"]["engine"].as_str(),
                    Some("vits" | "flite")
                ),
                "local speech required"
            );
            codec::Synthesizer::load(&self.app.config["voice"])?;
            self.feedback.enabled = true;
            return self.send(json!({"type":"feedback.subscribed"})).await;
        }
        let (seq, task) = self
            .feedback
            .pending
            .as_ref()
            .context("no feedback awaiting acknowledgement")?;
        ensure!(
            c["notification_id"] == *seq && c["task_id"] == *task,
            "stale feedback acknowledgement"
        );
        if c["type"] == "feedback.defer" {
            self.feedback.pending = None;
            return self.send(json!({"type":"feedback.deferred"})).await;
        }
        self.app.db.acknowledge(*seq, task)?;
        self.feedback.pending = None;
        self.send(json!({"type":"feedback.acknowledged","notification_id":c["notification_id"]}))
            .await
    }
    pub(super) async fn offer_feedback(&mut self) -> Result<()> {
        if self.feedback.pending.is_some()
            || self.turn.active()
            || self.recognizer.active()
            || self.speech.current(self.utterance)
        {
            return Ok(());
        }
        let Some(note) = self.app.db.notification()? else {
            return Ok(());
        };
        let engine = codec::Synthesizer::load(&self.app.config["voice"])?;
        let status = match text(&note, "status") {
            "succeeded" => "已完成",
            "cancelled" => "已取消",
            "interrupted" => "已中断",
            "expired" => "审批已过期",
            _ => "未完成",
        };
        let words = format!("第{}条通知，任务{status}。", note["seq"]);
        self.turn_id += 1;
        self.playback = CancellationToken::new();
        self.discussion_turn = false;
        let stop = self.playback.clone();
        self.turn.start(move|tx|async move{
            let result=async{
                let audio=engine.synthesize(&words).await?;
                tx.send(TurnEvent::Speaking(words,"pcm16le",stop.clone())).await?;
                let mut budget=codec::MAX_PCM;
                audio.forward(&tx,stop.clone(),&mut budget).await?;
                tx.send(TurnEvent::Wire(json!({"type":"playback.finished"}))).await?;
                tx.send(TurnEvent::Wire(json!({"type":"feedback.ready","notification_id":note["seq"],"task_id":note["task_id"],"status":note["status"]}))).await?;
                Ok::<_,anyhow::Error>(())
            };
            tokio::select!{
                _=stop.cancelled()=>{},
                r=result=>if r.is_err(){let _=tx.send(TurnEvent::Wire(json!({"type":"feedback.failed"}))).await;},
            }
            let _=tx.send(TurnEvent::Done).await;
        });
        Ok(())
    }
    pub(super) fn feedback_packet(&mut self, v: &Value) -> Result<()> {
        match text(v, "type") {
            "feedback.failed" => self.feedback.enabled = false,
            "feedback.ready" => {
                self.feedback.pending = Some((
                    v["notification_id"]
                        .as_i64()
                        .context("invalid notification")?,
                    text(v, "task_id").to_owned(),
                ))
            }
            _ => {}
        }
        Ok(())
    }
}
