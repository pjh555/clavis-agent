//! Session-local arbitration for conflicting Mandarin relative days. Prefixes
//! can block dispatch, but can never supply text to a model or authorize work.
use super::{mandarin, turn};
use serde_json::{Value, json};
use std::collections::BTreeSet;
use tokio::time::{Duration, Instant, sleep_until};

const TTL: Duration = Duration::from_secs(45);
const DAYS: [&str; 7] = ["大前天", "前天", "昨天", "今天", "明天", "后天", "大后天"];
type Days = BTreeSet<&'static str>;

// Avoid counting “大后天” as both “大后天” and “后天”. All names above
// are unique at a given start position. Use a single pass for replacements
// so inserted text is never itself matched and rewritten.
fn scan(mut text: &str, mut found: impl FnMut(&'static str), replacement: Option<&str>) -> String {
    let mut output = String::new();
    while let Some(c) = text.chars().next() {
        if let Some(day) = DAYS.iter().find(|d| text.starts_with(**d)) {
            found(day);
            if let Some(value) = replacement {
                output.push_str(value);
            }
            text = &text[day.len()..];
        } else {
            if replacement.is_some() {
                output.push(c);
            }
            text = &text[c.len_utf8()..];
        }
    }
    output
}

fn collect(text: &str, days: &mut Days) {
    scan(
        &mandarin::compact(text),
        |d| {
            days.insert(d);
        },
        None,
    );
}

// Never reconstruct commands, paths, scoped context, code or a different
// agent's input from an abbreviated correction. A full restatement is safe
// because it is a fresh request with no data copied from the old one.
fn plain(options: &Value) -> bool {
    options.get("context_topics").is_none()
        && turn::request(options, "", None)
            == json!({"message":null,"session_id":"","discussion_only":true})
}

struct Pending {
    seq: u64,
    expiry: Instant,
    days: Days,
    // Only retained for a plain conversation eligible for short selections.
    original: Option<String>,
}

pub(super) enum Verdict {
    Proceed,
    Hold(Value),
    Ignore,
    Discard,
    Corrected {
        seq: u64,
        text: String,
        method: &'static str,
    },
}

#[derive(Default)]
pub(super) struct Guard {
    pub(super) enabled: bool,
    heard: Days,
    pending: Option<Pending>,
}

impl Guard {
    pub(super) fn new(enabled: bool) -> Self {
        Self {
            enabled,
            ..Self::default()
        }
    }
    pub(super) fn reset(&mut self) {
        self.pending = None;
        self.begin();
    }
    pub(super) fn begin(&mut self) {
        self.heard.clear();
    }
    pub(super) fn observe(&mut self, words: &str) {
        collect(words, &mut self.heard);
    }
    pub(super) fn conflicting_prefixes(&self) -> bool {
        self.heard.len() > 1
    }
    pub(super) async fn expiry(&self) {
        match &self.pending {
            Some(p) => sleep_until(p.expiry).await,
            None => std::future::pending().await,
        }
    }
    pub(super) fn expire(&mut self) {
        self.pending = None;
    }

    pub(super) fn finish(&mut self, seq: u64, words: &str, options: &Value) -> Verdict {
        if !self.enabled {
            return Verdict::Proceed;
        }
        let now = Instant::now();
        let previous = self.pending.take().filter(|p| p.expiry > now);
        let mut days = Days::new();
        collect(words, &mut days);
        let reason = if days.len() > 1 {
            Some("conflicting_days")
        } else if !self.heard.is_subset(&days) {
            Some("partial_mismatch")
        } else {
            None
        };
        let compact = mandarin::compact(words);
        let normalized = compact
            .trim()
            .trim_end_matches(['。', '！', '!', '，', ',', '.']);
        if normalized == "放弃日期确认" {
            return Verdict::Discard;
        }
        let selection = normalized
            .strip_prefix("改成")
            .or_else(|| normalized.strip_prefix("确认"))
            .filter(|s| DAYS.contains(s) || *s == "原文");
        if let Some(day) = selection {
            let Some(p) = previous else {
                return Verdict::Ignore;
            };
            let Some(original) = p.original else {
                return Verdict::Ignore;
            };
            if !plain(options) || reason.is_some() {
                return Verdict::Ignore;
            }
            if day == "原文" {
                return Verdict::Corrected {
                    seq: p.seq,
                    text: original,
                    method: "original",
                };
            }
            if !p.days.contains(day) {
                return Verdict::Ignore;
            }
            let fixed = scan(&original, |_| {}, Some(day));
            if fixed.len() > 16384 {
                return Verdict::Ignore;
            }
            return Verdict::Corrected {
                seq: p.seq,
                text: fixed,
                method: "selected",
            };
        }
        // A misheard "确认明天" can become e.g. "确认您先". Do not send
        // that failed selection as an unrelated instruction to a tool model.
        if previous.is_some() && (normalized.starts_with("确认") || normalized.starts_with("改成"))
        {
            return Verdict::Ignore;
        }
        if let Some(reason) = reason {
            let can_select = !days.is_empty()
                && plain(options)
                && words.len() <= 16384
                && words.chars().all(|ch| {
                    mandarin::han(ch) || ch.is_ascii_digit() || " ：。，！？、:!?".contains(ch)
                });
            days.append(&mut self.heard);
            let prompt = if can_select {
                "听到的日期不一致。说“改成”加日期可统一替换日期，或说“确认原文”保留原意。也可完整重说。"
            } else {
                "听到的日期不一致。请完整重说，并明确日期。"
            };
            let packet = json!({"type":"speech.date_required","utterance":seq,"text":words,
                "choices":DAYS.iter().filter(|d|days.contains(**d)).collect::<Vec<_>>(),
                "reason":reason,"can_select":can_select,"prompt":prompt,"expires_in_ms":TTL.as_millis()});
            self.pending = Some(Pending {
                seq,
                expiry: now + TTL,
                days,
                original: can_select.then(|| words.to_owned()),
            });
            return Verdict::Hold(packet);
        }
        if let Some(p) = previous
            && let Some(body) = words.trim_start().strip_prefix("更正为")
        {
            let body = body.trim_start_matches([' ', '，', ',', '：', ':']);
            if days.len() != 1
                || DAYS.contains(
                    &body
                        .trim()
                        .trim_end_matches(['。', '！', '!', '，', ',', '.']),
                )
            {
                return Verdict::Ignore;
            }
            return Verdict::Corrected {
                seq: p.seq,
                text: body.to_owned(),
                method: "restated",
            };
        }
        Verdict::Proceed
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn plain_chat() -> Value {
        json!({"discussion_only":true})
    }
    fn ambiguous(g: &mut Guard, options: &Value) -> Value {
        g.begin();
        let Verdict::Hold(v) = g.finish(1, "今天和明天的天气", options) else {
            panic!("must hold")
        };
        g.begin();
        v
    }
    #[test]
    fn longest_relative_day_wins_and_replacement_is_single_pass() {
        let mut guard = Guard::new(true);
        guard.observe("大 后 天 大 后 天");
        assert!(matches!(
            guard.finish(1, "大后天上午几点", &plain_chat()),
            Verdict::Proceed
        ));
        guard.begin();
        let Verdict::Hold(h) = guard.finish(2, "大前天后天和大后天", &plain_chat()) else {
            panic!()
        };
        assert_eq!(h["choices"], json!(["大前天", "后天", "大后天"]));
        guard.begin();
        let Verdict::Corrected { text, .. } = guard.finish(3, "改 成 大 后 天。", &plain_chat())
        else {
            panic!()
        };
        assert_eq!(text, "大后天大后天和大后天");
    }
    #[test]
    fn stale_selections_and_retracted_days_do_not_authorize_a_turn() {
        let mut guard = Guard::new(true);
        ambiguous(&mut guard, &plain_chat());
        assert!(matches!(
            guard.finish(2, "确认您先", &plain_chat()),
            Verdict::Ignore
        ));
        ambiguous(&mut guard, &plain_chat());
        guard.pending.as_mut().unwrap().expiry = Instant::now();
        assert!(matches!(
            guard.finish(2, "改成明天", &plain_chat()),
            Verdict::Ignore
        ));
        guard.observe("明天");
        let Verdict::Hold(h) = guard.finish(3, "查天气", &plain_chat()) else {
            panic!()
        };
        assert_eq!(h["can_select"], false);
        assert!(guard.pending.as_ref().unwrap().original.is_none());
        guard.begin();
        assert!(matches!(
            guard.finish(4, "确认明天", &plain_chat()),
            Verdict::Ignore
        ));
        ambiguous(&mut guard, &plain_chat());
        guard.observe("改成今天");
        assert!(matches!(
            guard.finish(5, "改成明天", &plain_chat()),
            Verdict::Ignore
        ));
        guard.begin();
        assert!(matches!(
            guard.finish(6, "改成明天", &plain_chat()),
            Verdict::Ignore
        ));
    }
    #[test]
    fn never_retain_scoped_or_command_text_for_short_selection() {
        for key in [
            "agent_id",
            "attachments",
            "context_topics",
            "memory_namespace",
            "planning",
            "allowed_tools",
            "options",
        ] {
            let mut guard = Guard::new(true);
            let opts = json!({"discussion_only":true,(key):"x"});
            assert_eq!(ambiguous(&mut guard, &opts)["can_select"], false);
            assert!(guard.pending.as_ref().unwrap().original.is_none());
            ambiguous(&mut guard, &plain_chat());
            assert!(matches!(
                guard.finish(2, "确认原文", &opts),
                Verdict::Ignore
            ));
        }
        for message in [
            "读取 /今天/明天.txt",
            "执行 `今天/明天`",
            "打开 https://x/今天/明天",
        ] {
            let mut guard = Guard::new(true);
            let Verdict::Hold(h) = guard.finish(1, message, &plain_chat()) else {
                panic!()
            };
            assert_eq!(h["can_select"], false);
        }
    }
}
