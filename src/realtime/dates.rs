//! Session-local arbitration for conflicting Mandarin days and times. Prefixes
//! can block dispatch, but can never supply text to a model or authorize work.
mod clock;
use super::{mandarin, turn};
use clock::{Minutes, Times};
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
    options.get("steer_task_id").is_none()
        && options.get("context_topics").is_none()
        && turn::request(options, "", None)
            == json!({"message":null,"session_id":"","discussion_only":true})
}

fn selectable(words: &str, options: &Value) -> bool {
    plain(options)
        && words.len() <= 16384
        && words
            .chars()
            .all(|ch| mandarin::han(ch) || ch.is_ascii_digit() || " ：。，！？、:!?".contains(ch))
}

// There is exactly one outstanding question per session. Never allow a
// correction for one dimension to bypass a conflict in the other.
enum Target {
    Day(Days),
    Time {
        choices: Minutes,
        span: Option<std::ops::Range<usize>>,
        require_day: bool,
    },
}

struct Pending {
    seq: u64,
    expiry: Instant,
    target: Target,
    // Only retained for a plain conversation eligible for short selections.
    original: Option<String>,
}

pub(super) enum Verdict {
    Proceed,
    Hold(Value),
    Ignore(&'static str),
    Corrected {
        seq: u64,
        text: String,
        method: &'static str,
        field: &'static str,
    },
}

const INVALID_DATE: Verdict = Verdict::Ignore("invalid_date_selection");
const INVALID_TIME: Verdict = Verdict::Ignore("invalid_time_selection");

impl Pending {
    fn select(self, value: &str, valid: bool) -> Verdict {
        let seq = self.seq;
        let original = self.original.filter(|_| valid);
        match self.target {
            Target::Day(days) => {
                let Some(original) = original else {
                    return INVALID_DATE;
                };
                let (text, method) = if value == "原文" {
                    (original, "original")
                } else if days.contains(value) {
                    (scan(&original, |_| {}, Some(value)), "selected")
                } else {
                    return INVALID_DATE;
                };
                if text.len() > 16384 {
                    return INVALID_DATE;
                }
                Verdict::Corrected {
                    seq,
                    text,
                    method,
                    field: "date_resolution",
                }
            }
            Target::Time { choices, span, .. } => {
                let (Some(mut text), Some(span)) = (original, span) else {
                    return INVALID_TIME;
                };
                let selection = Times::scan(value);
                if selection.single() != Some(0..value.len())
                    || !selection.values.is_subset(&choices)
                {
                    return INVALID_TIME;
                }
                text.replace_range(span, value);
                if text.len() > 16384 {
                    return INVALID_TIME;
                }
                Verdict::Corrected {
                    seq,
                    text,
                    method: "selected",
                    field: "time_resolution",
                }
            }
        }
    }

    fn restate(self, body: &str, days: &Days) -> Verdict {
        let field = match self.target {
            Target::Day(_) => {
                if days.len() != 1 || DAYS.contains(&normalize(body)) {
                    return INVALID_DATE;
                }
                "date_resolution"
            }
            Target::Time { require_day, .. } => {
                let compact = mandarin::compact(body);
                let Some(span) = Times::scan(&compact).single() else {
                    return INVALID_TIME;
                };
                let mut remainder = compact.into_owned();
                remainder.replace_range(span, "");
                if (require_day && days.len() != 1)
                    || !scan(&remainder, |_| {}, Some(""))
                        .chars()
                        .any(char::is_alphanumeric)
                {
                    return INVALID_TIME;
                }
                "time_resolution"
            }
        };
        Verdict::Corrected {
            seq: self.seq,
            text: body.to_owned(),
            method: "restated",
            field,
        }
    }
}

fn normalize(s: &str) -> &str {
    s.trim().trim_end_matches(['。', '！', '!', '，', ',', '.'])
}

#[derive(Default)]
pub(super) struct Guard {
    pub(super) confirm_dates: bool,
    pub(super) confirm_times: bool,
    heard: Days,
    heard_times: Minutes,
    pending: Option<Pending>,
}

impl Guard {
    pub(super) fn new(confirm_dates: bool, confirm_times: bool) -> Self {
        Self {
            confirm_dates,
            confirm_times,
            ..Self::default()
        }
    }
    pub(super) fn enabled(&self) -> bool {
        self.confirm_dates || self.confirm_times
    }
    pub(super) fn reset(&mut self) {
        self.pending = None;
        self.begin();
    }
    pub(super) fn begin(&mut self) {
        self.heard.clear();
        self.heard_times.clear();
    }
    pub(super) fn observe(&mut self, words: &str) {
        if self.confirm_dates {
            collect(words, &mut self.heard);
        }
        if self.confirm_times {
            self.heard_times
                .extend(Times::scan(&mandarin::compact(words)).values);
        }
    }
    pub(super) fn conflicting_prefixes(&self) -> bool {
        self.heard.len() > 1
    }
    pub(super) fn conflicting_times(&self) -> bool {
        self.heard_times.len() > 1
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
        if !self.enabled() {
            return Verdict::Proceed;
        }
        let now = Instant::now();
        let previous = self.pending.take().filter(|p| p.expiry > now);
        let mut days = Days::new();
        if self.confirm_dates {
            collect(words, &mut days);
        }
        let reason = if days.len() > 1 {
            Some("conflicting_days")
        } else if !self.heard.is_subset(&days) {
            Some("partial_mismatch")
        } else {
            None
        };
        let compact = mandarin::compact(words);
        let normalized = normalize(&compact);
        let times = if self.confirm_times {
            Times::scan(&compact)
        } else {
            Times::default()
        };
        let time_reason = times.conflict(&self.heard_times);
        if self.confirm_dates && normalized == "放弃日期确认" {
            return Verdict::Ignore("date_discarded");
        }
        if self.confirm_times && normalized == "放弃时间确认" {
            return Verdict::Ignore("time_discarded");
        }
        if let Some(value) = normalized
            .strip_prefix("改成")
            .or_else(|| normalized.strip_prefix("确认"))
        {
            // Misheard selections must not become new tool-enabled instructions.
            if let Some(p) = previous {
                return p.select(
                    value.trim(),
                    selectable(value, options) && reason.is_none() && time_reason.is_none(),
                );
            }
            if self.confirm_dates && (DAYS.contains(&value) || value == "原文") {
                return INVALID_DATE;
            }
            if self.confirm_times
                && (Times::scan(value.trim()).bare(value.trim()) || value == "原文")
            {
                return INVALID_TIME;
            }
        }
        let mut restatement = words.trim_start().strip_prefix("更正为");
        if let Some(Pending {
            target: Target::Time { .. },
            ..
        }) = &previous
        {
            // A bare time is not a fresh instruction, especially if the new
            // turn has tools. Require an explicit selection or a new request.
            let body = scan(normalized, |_| {}, Some(""));
            let body = body.trim();
            if Times::scan(body).bare(body) {
                return INVALID_TIME;
            }
            restatement = restatement.or_else(|| words.trim_start().strip_prefix("重新说"));
            // A recognizer can distort a correction prefix while preserving
            // the exact time. Never dispatch it as a fresh tool-enabled turn.
            // Give the user another chance without extending the original TTL.
            if restatement.is_none() && time_reason.is_none() && !times.values.is_empty() {
                self.pending = previous;
                return Verdict::Ignore("explicit_time_restatement_required");
            }
        }
        if let Some(time_reason) = time_reason {
            let span = times.single();
            let mut choices = times.values;
            choices.append(&mut self.heard_times);
            let require_day = reason.is_some();
            let truncated = choices.len() > clock::LIMIT;
            let can_select =
                !require_day && !truncated && span.is_some() && selectable(&compact, options);
            let prompt = if can_select {
                "听到的时间不一致。说“改成”加候选钟点，或以“重新说”开头完整重述。"
            } else if require_day {
                "日期和时间都需要确认。请以“重新说”开头，明确一个日期和一个钟点。"
            } else {
                "请以“重新说”开头完整重述，明确一个钟点。"
            };
            let packet = json!({"type":"speech.time_required","utterance":seq,"text":words,
                "choices":choices.iter().take(clock::LIMIT).map(|m|clock::display(*m)).collect::<Vec<_>>(),
                "reason":time_reason,"date_conflict":require_day,"truncated":truncated,
                "can_select":can_select,"prompt":prompt,"expires_in_ms":TTL.as_millis()});
            self.pending = Some(Pending {
                seq,
                expiry: now + TTL,
                target: Target::Time {
                    choices,
                    span,
                    require_day,
                },
                original: can_select.then(|| compact.into_owned()),
            });
            return Verdict::Hold(packet);
        }
        if let Some(reason) = reason {
            let can_select = !days.is_empty() && selectable(words, options);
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
                target: Target::Day(days),
                original: can_select.then(|| words.to_owned()),
            });
            return Verdict::Hold(packet);
        }
        if let Some(p) = previous
            && let Some(body) = restatement
        {
            let body = body.trim_start_matches([' ', '，', ',', '：', ':']);
            return p.restate(body, &days);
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
        let mut guard = Guard::new(true, false);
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
        let mut guard = Guard::new(true, false);
        ambiguous(&mut guard, &plain_chat());
        assert!(matches!(
            guard.finish(2, "确认您先", &plain_chat()),
            Verdict::Ignore(_)
        ));
        ambiguous(&mut guard, &plain_chat());
        guard.pending.as_mut().unwrap().expiry = Instant::now();
        assert!(matches!(
            guard.finish(2, "改成明天", &plain_chat()),
            Verdict::Ignore(_)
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
            Verdict::Ignore(_)
        ));
        ambiguous(&mut guard, &plain_chat());
        guard.observe("改成今天");
        assert!(matches!(
            guard.finish(5, "改成明天", &plain_chat()),
            Verdict::Ignore(_)
        ));
        guard.begin();
        assert!(matches!(
            guard.finish(6, "改成明天", &plain_chat()),
            Verdict::Ignore(_)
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
            let mut guard = Guard::new(true, false);
            let opts = json!({"discussion_only":true,(key):"x"});
            assert_eq!(ambiguous(&mut guard, &opts)["can_select"], false);
            assert!(guard.pending.as_ref().unwrap().original.is_none());
            ambiguous(&mut guard, &plain_chat());
            assert!(matches!(
                guard.finish(2, "确认原文", &opts),
                Verdict::Ignore(_)
            ));
        }
        for message in [
            "读取 /今天/明天.txt",
            "执行 `今天/明天`",
            "打开 https://x/今天/明天",
        ] {
            let mut guard = Guard::new(true, false);
            let Verdict::Hold(h) = guard.finish(1, message, &plain_chat()) else {
                panic!()
            };
            assert_eq!(h["can_select"], false);
        }
    }

    fn clock_hold(g: &mut Guard, options: &Value) -> Value {
        g.begin();
        g.observe("明天上午九点");
        let Verdict::Hold(v) = g.finish(1, "明天上午十点开会", options) else {
            panic!("must hold")
        };
        g.begin();
        v
    }

    #[test]
    fn clocks_require_matching_candidates_freshness_and_scope() {
        let mut g = Guard::new(false, true);
        for selection in [
            "改成九点",
            "九点",
            "明天上午九点",
            "确认原文",
            "改成晚上九点",
            "改成上午九点后取消",
            "改成上午九点和上午十点",
            "更正为明天上午九点",
        ] {
            assert_eq!(clock_hold(&mut g, &plain_chat())["can_select"], true);
            assert!(
                matches!(g.finish(2, selection, &plain_chat()), Verdict::Ignore(_)),
                "{selection}"
            );
            assert!(g.pending.is_none());
        }
        clock_hold(&mut g, &plain_chat());
        g.observe("确认上午十点");
        assert!(matches!(
            g.finish(2, "确认上午九点", &plain_chat()),
            Verdict::Ignore(_)
        ));
        clock_hold(&mut g, &plain_chat());
        g.pending.as_mut().unwrap().expiry = Instant::now();
        assert!(matches!(
            g.finish(2, "改成09:00", &plain_chat()),
            Verdict::Ignore(_)
        ));
        for options in [
            json!({"discussion_only":false}),
            json!({"discussion_only":true,"context_topics":["events"]}),
        ] {
            assert_eq!(clock_hold(&mut g, &options)["can_select"], false);
            assert!(g.pending.as_ref().unwrap().original.is_none());
            clock_hold(&mut g, &plain_chat());
            assert!(matches!(
                g.finish(2, "改成09:00", &options),
                Verdict::Ignore(_)
            ));
        }
    }

    #[test]
    fn clocks_are_opt_in_bounded_and_compare_normalized_minutes() {
        let mut dates_only = Guard::new(true, false);
        dates_only.observe("上午九点");
        assert!(matches!(
            dates_only.finish(1, "上午十点开会", &plain_chat()),
            Verdict::Proceed
        ));
        let mut g = Guard::new(false, true);
        g.observe("晚上九点半");
        assert!(matches!(
            g.finish(1, "21:30开会", &plain_chat()),
            Verdict::Proceed
        ));
        g.begin();
        for h in 0..10 {
            g.observe(&format!("{h:02}:00"));
        }
        let Verdict::Hold(v) = g.finish(2, "上午十点开会", &plain_chat()) else {
            panic!()
        };
        assert_eq!(v["choices"].as_array().unwrap().len(), clock::LIMIT);
        assert_eq!(v["truncated"], true);
        assert_eq!(v["can_select"], false);
        g.begin();
        assert!(matches!(
            g.finish(3, "放弃时间确认", &plain_chat()),
            Verdict::Ignore("time_discarded")
        ));
        assert!(g.pending.is_none());
    }
}
