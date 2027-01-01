//! Opt-in Mandarin transcript and pronunciation rules. No acoustic model here.
use std::borrow::Cow;

pub(super) fn han(c: char) -> bool {
    matches!(c, '\u{3400}'..='\u{9fff}' | '\u{f900}'..='\u{faff}' | '\u{20000}'..='\u{323af}')
}

// Some ASR engines emit space-delimited Chinese word tokens. Keep Latin
// word boundaries, code spans and newlines, including in mixed-language input.
pub(super) fn compact(text: &str) -> Cow<'_, str> {
    if !text.contains([' ', '\t', '\u{3000}']) {
        return Cow::Borrowed(text);
    }
    let mut out = String::with_capacity(text.len());
    let mut prev = None;
    let mut code = false;
    let mut from = 0;
    for (i, c) in text.char_indices() {
        if matches!(c, ' ' | '\t' | '\u{3000}') {
            continue;
        }
        let punct = |ch| matches!(ch, '，' | '。' | '！' | '？' | '、' | '；' | '：');
        if code || !prev.is_some_and(|p| han(p) && (han(c) || punct(c)) || punct(p) && han(c)) {
            out.push_str(&text[from..i]);
        }
        if c == '`' {
            code = !code;
        }
        prev = Some(c);
        out.push(c);
        from = i + c.len_utf8();
    }
    out.push_str(&text[from..]);
    Cow::Owned(out)
}

// Match only the beginning of this utterance. In particular, don't turn
// quoted wake words in the middle of a conversation into instructions.
pub(super) fn directed<'a>(text: &'a str, phrase: &str) -> Option<&'a str> {
    let mut rest = text.trim_start();
    let mut last = None;
    for c in phrase.trim().chars() {
        if c.is_whitespace() {
            if last.is_some_and(|p: char| p.is_ascii_alphanumeric())
                && rest.starts_with(|p: char| p.is_ascii_alphanumeric())
            {
                return None;
            }
            rest = rest.trim_start();
            last = None;
            continue;
        }
        if last.is_some_and(|p| han(p) || han(c)) {
            rest = rest.trim_start();
        }
        let actual = rest.chars().next()?;
        if !actual.eq_ignore_ascii_case(&c) {
            return None;
        }
        rest = &rest[actual.len_utf8()..];
        last = Some(actual);
    }
    if last.is_some_and(|c| c.is_ascii_alphanumeric())
        && rest.starts_with(|c: char| c.is_ascii_alphanumeric() || c == '_')
    {
        return None;
    }
    // Preserve a leading dot or slash in relative paths, flags, and commands.
    let request = rest
        .trim_start()
        .trim_start_matches(['，', '。', '！', '？', '：', ',', '!', '?', ':'])
        .trim_start();
    (!request.trim().is_empty()).then_some(request)
}

const DIGITS: [char; 10] = ['零', '一', '二', '三', '四', '五', '六', '七', '八', '九'];

fn digits(s: &str) -> String {
    s.bytes().map(|d| DIGITS[(d - b'0') as usize]).collect()
}

fn integer(n: u16) -> String {
    let mut out = String::new();
    if n >= 100 {
        out.push(DIGITS[(n / 100) as usize]);
        out.push('百');
        if (1..10).contains(&(n % 100)) {
            out.push('零');
        }
    }
    if !(n / 10).is_multiple_of(10) {
        if !(10..20).contains(&n) {
            out.push(DIGITS[(n / 10 % 10) as usize]);
        }
        out.push('十');
    }
    if n == 0 || !n.is_multiple_of(10) {
        out.push(DIGITS[(n % 10) as usize]);
    }
    out
}

fn read_number(s: &str) -> Option<(usize, String)> {
    let head = s.trim_start_matches(|c: char| c.is_ascii_digit());
    let whole = &s[..s.len() - head.len()];
    if whole.len() == 4 && head.starts_with('年') {
        return Some((4, digits(whole)));
    }
    let n = whole.parse::<u16>().ok()?;
    if head.starts_with([':', '：']) && whole.len() <= 2 && n < 24 {
        let separator = head.chars().next()?.len_utf8();
        let mins = head.get(separator..separator + 2)?;
        let suffix = &head[separator + 2..];
        if !mins.bytes().all(|d| d.is_ascii_digit())
            || mins.parse::<u8>().ok()? >= 60
            || suffix
                .starts_with(|c: char| c.is_ascii_alphanumeric() || matches!(c, ':' | '：' | '分'))
        {
            return None;
        }
        let m = if mins == "00" {
            "整".to_string()
        } else if mins.starts_with('0') {
            format!("{}分", digits(mins))
        } else {
            format!("{}分", integer(mins.parse().ok()?))
        };
        return Some((whole.len() + separator + 2, format!("{}点{m}", integer(n))));
    }
    if n > 999 || whole.len() > 1 && whole.starts_with('0') {
        return None;
    }
    let mut number = integer(n);
    let mut tail = head;
    if let Some(after) = head.strip_prefix('.') {
        tail = after.trim_start_matches(|c: char| c.is_ascii_digit());
        let fraction = &after[..after.len() - tail.len()];
        if fraction.is_empty() || fraction.len() > 6 {
            return None;
        }
        number.push('点');
        number.push_str(&digits(fraction));
    }
    let consumed = s.len() - tail.len();
    for unit in ["%", "％", "℃", "°C"] {
        if let Some(after) = tail.strip_prefix(unit) {
            if after.starts_with(|c: char| c.is_ascii_alphanumeric()) {
                return None;
            }
            let spoken = match unit {
                "%" | "％" => format!("百分之{number}"),
                _ => format!("{number}摄氏度"),
            };
            return Some((consumed + unit.len(), spoken));
        }
    }
    None
}

// Conservative, speech-only substitutions. Avoid interpreting fragments of
// URLs, identifiers, IPs, signed numbers, version strings or code as quantities.
pub(super) fn spoken(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    let mut prev: Option<char> = None;
    let mut code = false;
    while let Some(c) = rest.chars().next() {
        if c == '`' {
            code = !code;
        }
        if !code
            && c.is_ascii_digit()
            && !prev.is_some_and(|p| {
                p.is_ascii_alphanumeric()
                    || matches!(
                        p,
                        '.' | ',' | '/' | ':' | '：' | '_' | '-' | '+' | '=' | '%' | '−'
                    )
            })
            && let Some((len, replacement)) = read_number(rest)
        {
            out.push_str(&replacement);
            prev = rest[..len].chars().next_back();
            rest = &rest[len..];
        } else {
            out.push(c);
            prev = Some(c);
            rest = &rest[c.len_utf8()..];
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn transcript_keeps_latin_spacing_and_line_breaks() {
        assert_eq!(
            compact("查 一 下 Rust crate 文 档 ， 请 保 留\n这 行"),
            "查一下 Rust crate 文档，请保留\n这行"
        );
        assert_eq!(compact("路 径 `甲 乙` 你 好"), "路径 `甲 乙` 你好");
    }

    #[test]
    fn wake_is_an_anchored_prefix_and_preserves_request_symbols() {
        assert_eq!(
            directed(" 你 好 clavis， /tool x", "你好 Clavis"),
            Some("/tool x")
        );
        assert_eq!(directed("小 羽，-3°C", "小羽"), Some("-3°C"));
        assert_eq!(
            directed("小羽， ../甲 乙.txt", "小羽"),
            Some("../甲 乙.txt")
        );
        assert_eq!(directed("你好ClavisX", "你好 Clavis"), None);
        assert_eq!(directed("小 羽！", "小羽"), None);
        assert_eq!(directed("叫你小羽，停一下", "小羽"), None);
    }

    #[test]
    fn pronunciation_is_limited_to_unambiguous_forms() {
        assert_eq!(
            spoken("2027年，09:05 开会，12:30 午饭，18:00 到家。"),
            "二零二七年，九点零五分 开会，十二点三十分 午饭，十八点整 到家。"
        );
        assert_eq!(
            spoken("25°C 或 10.1℃，占比12.50%和100％。"),
            "二十五摄氏度 或 十点一摄氏度，占比百分之十二点五零和百分之一百。"
        );
        assert_eq!(
            spoken("增加205%，接近999℃。"),
            "增加百分之二百零五，接近九百九十九摄氏度。"
        );
        let untouched = "v12.2 192.168.0.1 12:99 12:30:11 12:30PM -3°C /2027年 25:00 01% `10%`";
        assert_eq!(spoken(untouched), untouched);
    }
}
