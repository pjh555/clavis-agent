//! Segment a growing answer without waiting for the next model delta. The
//! queue never blocks the model; slow speakers coalesce unsent text.
use crate::domain::{short, text};
use serde_json::Value;
use tokio::{
    sync::mpsc,
    time::{Duration, Instant, sleep_until},
};
use tokio_util::sync::CancellationToken;

pub(super) struct Phrase {
    pub(super) words: String,
    pub(super) stop: CancellationToken,
}

const LATENCY: Duration = Duration::from_millis(220);
const MAX_REQUESTS: usize = 16;
pub(super) const MAX_CHARS: usize = 2048;

#[derive(Default)]
pub(super) struct Phrases {
    stop: CancellationToken,
    draft: String,
    streamed: bool,
    low_latency: bool,
    audible: bool,
    deadline: Option<Instant>,
    // Steering can supersede audio but cannot reset the turn's TTS budget.
    sent: usize,
    requests: usize,
}

impl Phrases {
    pub(super) fn new(low_latency: bool) -> Self {
        Self {
            low_latency,
            ..Default::default()
        }
    }
    pub(super) fn audible(&self) -> bool {
        self.audible
    }

    pub(super) fn interrupt(&mut self) {
        self.stop.cancel();
        self.stop = CancellationToken::new();
        self.draft.clear();
        self.deadline = None;
        self.streamed = false;
        self.audible = false;
    }
    pub(super) async fn wait(&self) {
        match self.deadline {
            Some(d) => sleep_until(d).await,
            None => std::future::pending().await,
        }
    }
    fn queue(&mut self, end: usize, audio: &mpsc::Sender<Phrase>) -> bool {
        if self.requests >= MAX_REQUESTS - 1 || self.draft[..end].trim().is_empty() {
            return false;
        }
        let Ok(slot) = audio.try_reserve() else {
            return false;
        };
        let words: String = self.draft.drain(..end).collect();
        self.audible = true;
        self.requests += 1;
        self.sent += words.chars().count();
        self.deadline = None;
        slot.send(Phrase {
            words,
            stop: self.stop.clone(),
        });
        true
    }
    pub(super) fn flush(&mut self, audio: &mpsc::Sender<Phrase>) {
        self.deadline = None;
        if let Some(end) = boundary(&self.draft, true) {
            self.queue(end, audio);
        }
    }
    pub(super) fn push(&mut self, delta: &str, audio: &mpsc::Sender<Phrase>) {
        if delta.is_empty() {
            return;
        }
        self.streamed = true;
        let remaining = MAX_CHARS - self.sent - self.draft.chars().count();
        if remaining == 0 {
            return;
        }
        self.draft.push_str(&short(delta, remaining));
        if !self.low_latency {
            // Local and text-only players retain the existing utterance boundaries.
            if self
                .draft
                .ends_with(['。', '！', '？', '!', '?', '\n', '.'])
                || self.draft.len() >= 256
            {
                self.queue(self.draft.len(), audio);
            }
            return;
        }
        while let Some(end) = boundary(&self.draft, false) {
            if !self.queue(end, audio) {
                break;
            }
        }
        if self.requests < MAX_REQUESTS - 1
            && self.deadline.is_none()
            && !self.draft.trim().is_empty()
        {
            self.deadline = Some(Instant::now() + LATENCY);
        }
    }
    pub(super) fn finish(self, answer: &Value) -> Option<Phrase> {
        if answer["status"] != "succeeded" {
            self.stop.cancel();
            return None;
        }
        let words = if self.streamed {
            self.draft
        } else {
            short(text(answer, "reply"), MAX_CHARS - self.sent)
        };
        (!words.trim().is_empty()).then_some(Phrase {
            words,
            stop: self.stop,
        })
    }
}

// Use byte offsets only for slicing. Count actual Unicode characters when
// choosing where to break. Keep decimal and thousands separators together.
fn boundary(s: &str, expired: bool) -> Option<usize> {
    let mut chars = s.char_indices().peekable();
    let mut len = 0;
    let mut word = None;
    let mut digit = false;
    while let Some((i, c)) = chars.next() {
        if !c.is_whitespace() {
            len += 1;
        }
        let end = i + c.len_utf8();
        let numeric = matches!(c, '.' | ',' | '：')
            && digit
            && chars.peek().is_none_or(|(_, next)| next.is_ascii_digit());
        if len > 0
            && !numeric
            && (matches!(c, '。' | '！' | '？' | '!' | '?' | '\n' | '.')
                || len >= 8 && matches!(c, '，' | '；' | ',' | ';' | '：' | '、'))
        {
            // Keep a Chinese closing quotation mark in the phrase it closes.
            return Some(match chars.peek() {
                Some((_, next @ ('”' | '’' | '」' | '』' | '）'))) => end + next.len_utf8(),
                _ => end,
            });
        }
        if c.is_whitespace()
            || matches!(c,'\u{3400}'..='\u{9fff}'|'\u{3040}'..='\u{30ff}'|'\u{ac00}'..='\u{d7af}')
        {
            word = Some(end);
        }
        if len >= 80 {
            return Some(word.filter(|&at| at > i / 2).unwrap_or(end));
        }
        digit = c.is_ascii_digit();
    }
    if expired && len >= 8 {
        word.filter(|&at| at >= s.len() / 2)
    } else {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn splits_unicode_and_honors_decimal_and_thousands_separators() {
        let (tx, mut rx) = mpsc::channel(8);
        let mut p = Phrases::new(true);
        p.push("今日的人民币余额为 1,245.", &tx);
        assert!(rx.try_recv().is_err());
        p.push("33 元，第二句。第三句", &tx);
        assert_eq!(
            rx.try_recv().unwrap().words,
            "今日的人民币余额为 1,245.33 元，"
        );
        assert_eq!(rx.try_recv().unwrap().words, "第二句。");
        assert_eq!(
            p.finish(&json!({"status":"succeeded"})).unwrap().words,
            "第三句"
        );
    }

    #[test]
    fn punctuation_flood_cannot_expand_request_or_character_allowances() {
        let (tx, mut rx) = mpsc::channel(64);
        let mut p = Phrases::new(true);
        let input = "小。".repeat(2000);
        p.push(&input, &tx);
        let mut spoken = String::new();
        assert_eq!(rx.len(), MAX_REQUESTS - 1);
        while let Ok(phrase) = rx.try_recv() {
            spoken += &phrase.words;
        }
        spoken += &p.finish(&json!({"status":"succeeded"})).unwrap().words;
        assert_eq!(spoken, short(&input, MAX_CHARS));
    }
}
