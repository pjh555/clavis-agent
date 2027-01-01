//! The producer opens one provider response ahead of playback. It must
//! reserve a slot before HTTP and never reads the body on this side of
//! the queue. Dropping the turn drops both in-flight HTTP futures.
use super::{App, Output, Phrase, TurnEvent};
use crate::realtime::codec::MAX_PCM;
use serde_json::json;
use tokio::sync::mpsc;

impl Output {
    pub(super) async fn playback(
        &self,
        app: &App,
        tx: &mpsc::Sender<TurnEvent>,
        mut phrases: mpsc::Receiver<Phrase>,
    ) {
        let (ready, mut replies) = mpsc::channel(1);
        let prepare = async move {
            let normalize = app.config["realtime"]["mandarin"] == true
                && matches!(self, Self::Pcm(..) | Self::Local);
            let mut remaining = super::phrases::MAX_CHARS;
            while let Some(mut phrase) = phrases.recv().await {
                if normalize {
                    if remaining == 0 {
                        break;
                    }
                    let words = crate::realtime::mandarin::spoken(&phrase.words);
                    phrase.words = crate::domain::short(&words, remaining);
                    remaining -= phrase.words.chars().count();
                }
                let Ok(slot) = ready.reserve().await else {
                    break;
                };
                let response = if let Self::Pcm(endpoint, _) = self {
                    tokio::select! {
                        biased;
                        _=phrase.stop.cancelled()=>continue,
                        r=endpoint.synthesize(&phrase.words)=>Some(r)
                    }
                } else {
                    None
                };
                slot.send((phrase, response));
            }
        };
        let play = async move {
            let mut budget = MAX_PCM;
            while let Some((Phrase { words, stop }, response)) = replies.recv().await {
                if stop.is_cancelled() {
                    continue;
                }
                if tx
                    .send(TurnEvent::Speaking(
                        words.clone(),
                        self.format(),
                        stop.clone(),
                    ))
                    .await
                    .is_err()
                {
                    break;
                }
                let deliver = async {
                    if let Some(reply) = response {
                        reply?.forward(tx, stop.clone(), &mut budget).await?;
                    } else if matches!(self, Self::Local) {
                        app.voice.speak(&words).await?;
                    }
                    Ok::<_, anyhow::Error>(())
                };
                let result = tokio::select! {
                    biased;
                    _=stop.cancelled()=>continue,
                    result=deliver=>result,
                };
                if stop.is_cancelled() {
                    continue;
                }
                let failed = result.is_err();
                let packet = json!({"type":"playback.finished","ok":!failed,"error":result.err().map(|e|e.to_string())});
                if tx.send(TurnEvent::Wire(packet)).await.is_err() || failed {
                    break;
                }
            }
        };
        // Don't wait on stalled look-ahead after an output error.
        tokio::pin!(play);
        tokio::select! {
            _=&mut play=>(),
            _=prepare=>play.await,
        }
    }
}
