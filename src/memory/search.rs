//! Lexical ranking for small, local stores. No embeddings, network or tokenizer service.
use crate::domain::text;
use serde_json::Value;
use std::collections::BTreeSet;

fn cjk(c: char) -> bool {
    matches!(c, '\u{3400}'..='\u{9fff}' | '\u{3040}'..='\u{30ff}' |
        '\u{ac00}'..='\u{d7af}' | '\u{20000}'..='\u{323af}')
}

pub(crate) struct Query {
    phrase: String,
    terms: BTreeSet<String>,
}

impl Query {
    pub fn new(query: &str) -> Self {
        let phrase = query.trim().to_lowercase();
        let mut terms = BTreeSet::new();
        for word in phrase.split(|c: char| !c.is_alphanumeric() || cjk(c)) {
            if word.chars().count() > 1
                && !matches!(
                    word,
                    "what"
                        | "is"
                        | "it"
                        | "in"
                        | "the"
                        | "to"
                        | "my"
                        | "for"
                        | "of"
                        | "and"
                        | "me"
                        | "please"
                        | "do"
                        | "you"
                        | "how"
                        | "are"
                )
            {
                terms.insert(word.to_string());
            }
            if terms.len() >= 32 {
                break;
            }
        }
        // Adjacent pairs match words embedded in unsegmented Chinese text.
        let mut prev = None;
        for c in phrase.chars() {
            if terms.len() >= 64 {
                break;
            }
            if !cjk(c) {
                prev = None;
                continue;
            }
            if let Some(first) = prev {
                let pair = format!("{first}{c}");
                if !matches!(
                    pair.as_str(),
                    "什么"
                        | "我的"
                        | "你的"
                        | "如何"
                        | "请问"
                        | "这个"
                        | "一下"
                        | "可以"
                        | "怎么"
                        | "的是"
                ) {
                    terms.insert(pair);
                }
            }
            prev = Some(c);
        }
        Self { phrase, terms }
    }

    pub fn rank(&self, item: &Value) -> Option<u32> {
        let mut score = 0;
        if !self.phrase.is_empty() {
            let key = text(item, "key").to_lowercase();
            let value = text(item, "value").to_lowercase();
            if key == self.phrase {
                score += 10_000;
            } else if key.contains(&self.phrase) {
                score += 5_000;
            } else if value.contains(&self.phrase) {
                score += 3_000;
            }
            // Explicit queries retain substring matching. For individual Latin
            // terms in longer prompts require a whole word ("go" vs. "logo").
            let in_text = |s: &str, term: &str| {
                if term.starts_with(cjk) {
                    s.contains(term)
                } else {
                    s.match_indices(term).any(|(i, _)| {
                        let boundary = |c: char| !c.is_alphanumeric() || cjk(c);
                        s[..i].chars().next_back().is_none_or(boundary)
                            && s[i + term.len()..].chars().next().is_none_or(boundary)
                    })
                }
            };
            for term in &self.terms {
                if in_text(&key, term) {
                    score += 40;
                } else if in_text(&value, term) {
                    score += 20;
                }
            }
            if score == 0 {
                return None;
            }
        }
        if item["pinned"] == true {
            score += 12;
        }
        Some(
            score + (item["confidence"].as_f64().unwrap_or(0.7).clamp(0., 1.) * 10.).round() as u32,
        )
    }
}

pub(crate) fn normalized(s: &str) -> String {
    s.trim()
        .trim_end_matches(['.', '。', '!', '！'])
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .to_lowercase()
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn multilingual_terms_and_relevance_before_pin() {
        let query = Query::new("我想知道 Rust 项目的构建命令是什么？");
        let rank =
            |key, value, pinned| query.rank(&json!({"key":key,"value":value,"pinned":pinned}));
        assert!(rank("构建命令", "cargo build", false) > rank("项目", "Beta", true));
        assert!(rank("logo", "rUsT", false).is_some());
        assert!(rank("logo", "unrelated", true).is_none());
        assert!(
            Query::new("Go project")
                .rank(&json!({"value":"logo"}))
                .is_none()
        );
        assert!(Query::new("café").rank(&json!({"value":"CAFÉ"})).is_some());
    }
}
