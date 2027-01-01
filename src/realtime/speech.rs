//! Match each final STT result to a live utterance before allowing a turn.
use super::mandarin;
use crate::{audio::Speech, runtime::App};
use std::collections::VecDeque;
use tokio::{
    sync::mpsc,
    time::{Duration, Instant},
};

pub(super) enum Hearing {
    Input(Speech),
    Ended(Option<String>),
}

pub(super) async fn capture(app: App, tx: mpsc::Sender<Hearing>) {
    let (send, mut receive) = mpsc::channel(8);
    let listen = app.voice.listen(send);
    tokio::pin!(listen);
    loop {
        let event = tokio::select! {
            result = &mut listen => {
                let _ = tx.send(Hearing::Ended(result.err().map(|e|e.to_string()))).await;
                break;
            }
            Some(speech) = receive.recv() => Hearing::Input(speech),
        };
        if tx.send(event).await.is_err() {
            break;
        }
    }
}

#[derive(Debug, PartialEq)]
pub(super) enum Intent {
    Stop,
    Request,
    Ignore,
}

#[derive(Default)]
pub(super) struct SpeechGate {
    mandarin: bool,
    pending: Option<(u64, Instant)>,
    wake_candidate: Option<(char, usize)>,
    // Keep normalized playback text only, never microphone samples.
    recent: VecDeque<(Instant, String)>,
}

fn normalized(s: &str) -> String {
    s.split(|c: char| !c.is_alphanumeric())
        .filter(|word| !word.is_empty())
        .collect::<Vec<_>>()
        .join(" ")
        .to_lowercase()
}
impl SpeechGate {
    pub(super) fn new(mandarin: bool) -> Self {
        Self {
            mandarin,
            ..Self::default()
        }
    }
    fn normalize(&self, phrase: &str) -> String {
        let words = normalized(phrase);
        if self.mandarin {
            mandarin::compact(&words).into_owned()
        } else {
            words
        }
    }
    pub(super) fn is_echo(&self, transcript: &str) -> bool {
        self.echo(&self.normalize(transcript))
    }
    pub(super) fn played(&mut self, phrase: &str) {
        let words = self.normalize(phrase);
        if !words.is_empty() {
            if self.recent.len() == 8 {
                self.recent.pop_front();
            }
            self.recent.push_back((Instant::now(), words));
        }
    }
    // Compare sample clocks, not network arrival times. Only an internally
    // recognized PCM prefix can enter this path. It never authorizes a turn.
    pub(super) fn stable_wake(&mut self, words: &str, wake: &str, samples: usize) -> bool {
        const MIN_NEW_SAMPLES: usize = 120 * 16;
        let first = mandarin::directed(words, wake)
            .filter(|body| !self.is_echo(words) && self.classify(body) != Intent::Ignore)
            .and_then(|body| body.chars().find(|c| c.is_alphanumeric()))
            .map(|c| c.to_ascii_lowercase());
        let Some(first) = first else {
            self.wake_candidate = None;
            return false;
        };
        if let Some((previous, since)) = self.wake_candidate
            && previous == first
            && samples >= since
        {
            return samples - since >= MIN_NEW_SAMPLES;
        }
        self.wake_candidate = Some((first, samples));
        false
    }
    pub(super) fn cancel(&mut self) {
        self.wake_candidate = None;
        self.pending = None;
    }
    pub(super) fn begin(&mut self, seq: u64) {
        self.wake_candidate = None;
        self.pending = Some((seq, Instant::now()));
        self.age();
    }
    pub(super) fn age(&mut self) {
        // Age at voice onset. A slow local recognizer can finish much later.
        self.recent
            .retain(|(at, _)| at.elapsed() <= Duration::from_secs(10));
    }
    pub(super) fn current(&self, seq: u64) -> bool {
        self.pending
            .is_some_and(|(id, start)| id == seq && start.elapsed() <= Duration::from_secs(70))
    }
    pub(super) fn finish(&mut self, seq: u64, transcript: &str) -> Option<Intent> {
        if !self.current(seq) {
            return None;
        }
        self.cancel();
        Some(self.classify(transcript))
    }
    pub(super) fn classify(&self, transcript: &str) -> Intent {
        let words = self.normalize(transcript);
        match words.as_str() {
            "停" | "停止" | "暂停" | "取消" | "停下" | "停 止" | "stop" | "stop now"
            | "stop stop" | "cancel" => Intent::Stop,
            "请停止" | "停一下" | "先停下" | "请停一下" | "停一停" | "别说了" | "暂停一下"
            | "请暂停" | "请取消" | "先暂停" | "停止回答" | "先别说了"
                if self.mandarin =>
            {
                Intent::Stop
            }
            "" => Intent::Ignore,
            _ if noise(transcript, self.mandarin) || self.echo(&words) => Intent::Ignore,
            _ => Intent::Request,
        }
    }
    fn echo(&self, words: &str) -> bool {
        // Exact recent phrase or adjacent phrases, never a substring. Short
        // confirmations and corrections must still reach the planner.
        if words.chars().filter(|c| c.is_alphanumeric()).count() < 4 {
            return false;
        }
        for start in 0..self.recent.len() {
            let mut rest = words;
            for (_, phrase) in self.recent.iter().skip(start) {
                if rest == phrase {
                    return true;
                }
                let Some(tail) = rest.strip_prefix(phrase) else {
                    break;
                };
                if let Some(tail) = tail.strip_prefix(' ') {
                    rest = tail;
                } else if self.mandarin
                    && phrase.ends_with(mandarin::han)
                    && tail.starts_with(mandarin::han)
                {
                    rest = tail;
                } else {
                    break;
                }
            }
        }
        false
    }
}

fn noise(transcript: &str, mandarin: bool) -> bool {
    let s = transcript.trim();
    [
        ('[', ']'),
        ('(', ')'),
        ('【', '】'),
        ('（', '）'),
        ('*', '*'),
    ]
    .iter()
    .any(|&(l, r)| {
        s.strip_prefix(l)
            .and_then(|s| s.strip_suffix(r))
            .is_some_and(|tag| {
                let words = normalized(tag);
                (mandarin
                    && matches!(
                        mandarin::compact(&words).as_ref(),
                        "音乐" | "噪声" | "噪音" | "静音" | "杂音" | "无声"
                    ))
                    || matches!(
                        words.as_str(),
                        "blank audio"
                            | "music"
                            | "noise"
                            | "silence"
                            | "applause"
                            | "音乐"
                            | "噪音"
                            | "静音"
                    )
            })
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn wake_confirmation_needs_new_audio_and_a_consistent_non_echo_prefix() {
        let mut gate = SpeechGate::new(true);
        gate.played("小羽，今天几号");
        gate.begin(1);
        for (samples, text) in [
            (2000, "小羽"),
            (4000, "小羽 取消"),
            (4000, "小羽 取消"),
            (5000, "小羽 取消"),
            (6000, "小羽 今天几号"),
            (8000, "小羽 今天几点"),
            (10000, "小羽 昨天"),
            (12000, ""),
            (14000, "小羽 昨天"),
        ] {
            assert!(!gate.stable_wake(text, "小羽", samples), "{text}");
        }
        assert!(gate.stable_wake("小 羽，昨天几点", "小羽", 16000));
        gate.begin(2);
        assert!(!gate.stable_wake("小羽 昨天", "小羽", 20000));
        assert!(gate.stable_wake("小羽 昨天", "小羽", 22000));
    }
    #[test]
    fn mandarin_control_and_echo_require_full_match() {
        let mut gate = SpeechGate::new(true);
        gate.played("好的，今天");
        gate.played("天气晴朗。");
        for (s, want) in [
            ("好 的 今 天 天 气 晴 朗", Intent::Ignore),
            ("今天 天 气 晴 朗", Intent::Request),
            ("好的，今天 天 气 晴 吗", Intent::Request),
            ("请 停 一 下！", Intent::Stop),
            ("请不要停止", Intent::Request),
            ("停止播放音乐", Intent::Request),
            ("【 噪 声 】", Intent::Ignore),
            ("噪 声", Intent::Request),
        ] {
            assert_eq!(gate.classify(s), want, "{s}");
        }
    }
    #[test]
    fn final_is_single_use_and_must_match_latest_uninterrupted_speech() {
        let mut gate = SpeechGate::default();
        gate.begin(1);
        gate.begin(2);
        assert_eq!(gate.finish(1, "停止"), None);
        assert_eq!(gate.finish(2, "搜索"), Some(Intent::Request));
        assert_eq!(gate.finish(2, "搜索"), None);
        gate.begin(3);
        gate.pending.as_mut().unwrap().1 -= Duration::from_secs(71);
        assert_eq!(gate.finish(3, "迟到输入"), None);
        gate.begin(3);
        gate.cancel();
        assert_eq!(gate.finish(3, "打开网页"), None);
    }
    #[test]
    fn stop_is_a_whole_utterance_and_noise_never_acts() {
        let mut gate = SpeechGate::default();
        for (s, want) in [
            (" STOP！", Intent::Stop),
            ("停止。", Intent::Stop),
            ("stop the timer", Intent::Request),
            ("停止播放音乐", Intent::Request),
            ("[BLANK_AUDIO]", Intent::Ignore),
            ("♪", Intent::Ignore),
            ("搜索 (2024)", Intent::Request),
        ] {
            gate.begin(1);
            assert_eq!(gate.finish(1, s), Some(want));
        }
    }
    #[test]
    fn echo_filter_only_matches_recent_playback_and_preserves_corrections() {
        let mut gate = SpeechGate::default();
        gate.played("打开下载目录。");
        gate.played("Please check your task.");
        gate.played("你好，Clavis");
        for (s, want) in [
            ("打开下载目录!", Intent::Ignore),
            ("你好，Clavis！", Intent::Ignore),
            ("打开下载目录。 Please check your task", Intent::Ignore),
            ("打开下载目录里的文件", Intent::Request),
            ("check your task", Intent::Request),
            ("停止", Intent::Stop),
        ] {
            gate.begin(1);
            assert_eq!(gate.finish(1, s), Some(want));
        }
        gate.recent[0].0 -= Duration::from_secs(11);
        gate.begin(2);
        assert_eq!(gate.finish(2, "打开下载目录"), Some(Intent::Request));
    }
}
