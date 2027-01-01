//! Optional provider or local Paraformer snapshots. The VAD owns the original PCM until the
//! final request, independently of partial failures, timeouts and quotas.
use super::{Worker, pcm, preview::Quota};
use crate::domain::text;
use anyhow::{Result, ensure};
use serde_json::Value;
use tokio::time::{Duration, Instant, timeout};

const INTERVAL: usize = 40 * 640; // 800 ms of mono 16 kHz PCM16
const MAX_BYTES: usize = 8 * 32_000;
const PROVIDER_DEADLINE: Duration = Duration::from_millis(1500);
// A local one-shot recognizer reloads the model for each bounded snapshot.
// End-of-speech and interruption still cancel it immediately.
const LOCAL_DEADLINE: Duration = Duration::from_secs(5);

pub(super) fn validate(options: &Value) -> Result<()> {
    if let Some(value) = options.get("progressive_asr") {
        ensure!(value.is_boolean(), "progressive_asr must be a boolean");
        ensure!(
            value == false
                || (text(options, "type") == "audio.start"
                    && text(options, "source") == "pcm"
                    && matches!(text(options, "transcriber"), "provider" | "paraformer")),
            "progressive_asr requires PCM and provider or paraformer transcription"
        );
    }
    if let Some(value) = options.get("early_wake") {
        ensure!(value.is_boolean(), "early_wake must be a boolean");
        ensure!(
            value == false
                || (options["type"] == "audio.start"
                    && options["source"] == "pcm"
                    && options["discussion_only"] == true
                    && (matches!(text(options, "transcriber"), "vosk" | "hybrid")
                        || options["progressive_asr"] == true)),
            "early_wake requires discussion-only PCM with Vosk or progressive ASR"
        );
    }
    Ok(())
}

#[derive(Default)]
pub(super) struct Progressive {
    worker: Worker<(u64, usize, Option<String>)>,
    quota: Quota,
    last_bytes: usize,
    last_words: String,
}

impl Progressive {
    pub(super) async fn cancel(&mut self) {
        self.worker.stop().await;
        self.last_bytes = 0;
        self.last_words.clear();
        // Keep the rolling quota across interruptions and audio restarts.
    }

    pub(super) fn offer(&mut self, seq: u64, input: &pcm::Input) {
        let deadline = match input.asr {
            pcm::Asr::Paraformer(_) => LOCAL_DEADLINE,
            pcm::Asr::Provider(_) => PROVIDER_DEADLINE,
            _ => return,
        };
        let bytes = input.voiced_prefix();
        if self.worker.active()
            || bytes.len() < self.last_bytes + INTERVAL
            || bytes.len() > MAX_BYTES
            || !self.quota.admit(seq, Instant::now())
        {
            return;
        }
        self.last_bytes = bytes.len();
        let recognizer = input.asr.clone();
        let snapshot = bytes.to_vec();
        self.worker.start(move |tx| async move {
            let words = timeout(deadline, recognizer.recognize(&snapshot))
                .await
                .ok()
                .and_then(Result::ok);
            let _ = tx.send((seq, snapshot.len() / 2, words)).await;
        });
    }

    pub(super) async fn next(&mut self) -> (u64, usize, Option<String>) {
        self.worker.next().await
    }

    pub(super) async fn accept(
        &mut self,
        words: Option<String>,
        early_wake: bool,
    ) -> Option<String> {
        self.worker.stop().await;
        // Repetition is evidence for interrupt-only wake detection. A failed
        // snapshot must break the streak just like an empty hypothesis.
        if early_wake {
            return Some(words.unwrap_or_default());
        }
        let words = words.filter(|s| !s.is_empty() && *s != self.last_words)?;
        self.last_words.clone_from(&words);
        Some(words)
    }
}
