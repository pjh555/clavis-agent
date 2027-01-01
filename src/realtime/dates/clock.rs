//! Conservative clock tokens. Only a complete, explicit local time can
//! become a choice. Keep byte spans in the final transcript, never a prefix.
use std::{collections::BTreeSet, ops::Range};

pub(super) type Minutes = BTreeSet<u16>;
pub(super) const LIMIT: usize = 8;

#[derive(Default)]
pub(super) struct Times {
    pub(super) values: Minutes,
    // Includes ambiguous tokens such as 九点 so a range like 上午九点到十点
    // cannot be edited as if the first end were the sole time.
    count: usize,
    invalid: bool,
    span: Range<usize>,
}

pub(super) fn display(m: u16) -> String {
    format!("{:02}:{:02}", m / 60, m % 60)
}

fn digits(s: &str) -> (&str, &str) {
    let rest = s.trim_start_matches(|c: char| {
        c.is_ascii_digit() || "零〇一二两三四五六七八九十".contains(c)
    });
    (&s[..s.len() - rest.len()], rest)
}

fn number(s: &str) -> Option<u16> {
    let digit = |ch| {
        "零一二三四五六七八九"
            .chars()
            .position(|c| c == ch)
            .map(|n| n as u16)
    };
    if s.len() <= 2 && s.is_ascii() {
        return s.parse().ok();
    }
    if s == "两" {
        return Some(2);
    }
    if s == "〇" {
        return Some(0);
    }
    if let Some((tens, units)) = s.split_once('十') {
        let tens = match tens {
            "" | "一" => 1,
            "二" => 2,
            "三" => 3,
            "四" => 4,
            "五" => 5,
            _ => return None,
        };
        let units = if units.is_empty() {
            0
        } else if units.chars().count() == 1 {
            digit(units.chars().next()?).filter(|&x| x > 0)?
        } else {
            return None;
        };
        return Some(tens * 10 + units);
    }
    let s = s
        .strip_prefix(['零', '〇'])
        .filter(|x| !x.is_empty())
        .unwrap_or(s);
    let mut chars = s.chars();
    let d = digit(chars.next()?)?;
    chars.next().is_none().then_some(d)
}

fn clock(hour: &str, period: &str, colon: bool, minute: Option<u16>) -> Option<u16> {
    let h = number(hour)?;
    let h = match (period, h) {
        ("凌晨", 0..=5) | ("上午" | "早上", 1..=11) | ("中午", 12) => h,
        ("下午" | "晚上", 1..=11) => h + 12,
        ("", 0 | 13..=23) => h,
        ("", 1..=12) if colon => h,
        _ => return None,
    };
    Some(h * 60 + minute.filter(|&m| m < 60)?)
}

fn parse_minutes(s: &str, colon: bool) -> (Option<u16>, &str) {
    if !colon {
        if let Some(t) = s.strip_prefix('半') {
            return (Some(30), t);
        }
        if let Some(t) = s.strip_prefix('整') {
            return (Some(0), t);
        }
    }
    let (num, tail) = digits(s);
    if colon {
        let valid = num.len() == 2 && num.is_ascii();
        return (if valid { number(num) } else { None }, tail);
    }
    if num.is_empty() {
        return (Some(0), tail);
    }
    match tail.strip_prefix('分') {
        Some(rest) => (number(num), rest),
        None => (None, tail),
    }
}

impl Times {
    pub(super) fn scan(text: &str) -> Self {
        let mut result = Self::default();
        let mut s = text;
        while let Some(c) = s.chars().next() {
            let start = text.len() - s.len();
            let period = ["上午", "下午", "早上", "晚上", "凌晨", "中午"]
                .into_iter()
                .find(|p| s.starts_with(p))
                .unwrap_or("");
            let body = if period.is_empty() {
                s
            } else {
                s[period.len()..].trim_start()
            };
            let (hour, tail) = digits(body);
            if hour.is_empty() {
                s = &s[c.len_utf8()..];
                continue;
            }
            // Consume the entire numeric run even on malformed input.
            s = tail;
            let marker = tail.trim_start();
            let colon = marker.starts_with([':', '：']);
            if !colon && !marker.starts_with('点') {
                continue;
            }
            let rest = &marker[marker.chars().next().unwrap().len_utf8()..];
            let (minute, suffix) = parse_minutes(rest, colon);
            s = suffix;
            result.count += 1;
            result.span = start..text.len() - s.len();
            // Do not shorten an approximate time, decimal, second-bearing
            // timestamp or unsupported minute expression to a valid hour.
            let extra = suffix.starts_with(|ch: char| {
                ch.is_ascii_alphanumeric() || "分秒刻多半整左右:：".contains(ch)
            }) || !digits(suffix).0.is_empty();
            if let Some(m) = clock(hour, period, colon, minute).filter(|_| !extra) {
                result.values.insert(m);
            } else if !period.is_empty() || colon || number(hour).is_some_and(|h| h > 12) {
                result.invalid = true;
            }
        }
        result
    }

    pub(super) fn conflict(&self, heard: &Minutes) -> Option<&'static str> {
        if self.invalid {
            Some("ambiguous_time")
        } else if self.count > 1 && !self.values.is_empty() {
            Some("multiple_times")
        } else if !heard.is_subset(&self.values) {
            Some("partial_mismatch")
        } else {
            None
        }
    }

    pub(super) fn single(&self) -> Option<Range<usize>> {
        (self.count == 1 && self.values.len() == 1 && !self.invalid).then(|| self.span.clone())
    }

    pub(super) fn bare(&self, s: &str) -> bool {
        self.count == 1 && self.span == (0..s.len())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn exact_minute_and_source_range_survive_mixed_scripts() {
        for (spoken, expected) in [
            ("上午九点", "09:00"),
            ("晚上九点半", "21:30"),
            ("下午两点整", "14:00"),
            ("下午 2 点", "14:00"),
            ("中午十二点", "12:00"),
            ("0:05", "00:05"),
            ("09：05", "09:05"),
            ("凌晨三点零五分", "03:05"),
            ("二十三点五十九分", "23:59"),
        ] {
            let s = format!("明天{spoken}开会");
            let t = Times::scan(&s);
            assert_eq!(&s[t.single().unwrap()], spoken);
            assert_eq!(display(*t.values.first().unwrap()), expected);
        }
    }
    #[test]
    fn never_silently_choose_a_side_of_an_ambiguous_or_invalid_time() {
        for s in [
            "九点",
            "一点",
            "上午十二点",
            "下午十三点",
            "上午九点一刻",
            "上午九点多",
            "凌晨九点",
            "25:00",
            "09:0",
            "1:61",
            "13:10:22",
            "120:00",
            "上午九点半左右",
            "九点到上午十点",
            "上午九点或09:00",
        ] {
            assert!(Times::scan(s).single().is_none(), "{s}");
        }
        assert_eq!(Times::scan("我想喝一点水").conflict(&Minutes::new()), None);
        assert_eq!(
            Times::scan("上午九点到十点").conflict(&Minutes::new()),
            Some("multiple_times")
        );
    }
}
