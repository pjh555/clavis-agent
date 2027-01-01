//! Re-query original, discarded local observations at each projection. Neither
//! a digest nor another model's choice is an evidence source. No extra text or
//! index is persisted, so edits, clipping and restart cannot leave stale hits.
use super::{ARCHIVED, Limits, Slot, Work, compact};
use crate::store::Store;
use anyhow::{Context, Result};
use serde_json::{Value, json};
use std::{cmp::Reverse, collections::HashMap, ops::Range};

const TERMS: usize = 32;
const QUOTE: usize = 240;
const COUNT: usize = 3;
const WIRE: usize = 1536;

fn clean(text: &str) -> bool {
    Store::validate_memory_input(&json!({"value":text})).is_ok()
}

// User messages can also contain review feedback, attachment data, injected
// skills or host metadata. Only use actual prompt text or its latest amendment.
fn intent(work: &Work) -> Option<(usize, &str)> {
    if !clean(&work.prompt) {
        return None;
    }
    work.messages.iter().enumerate().rev().find_map(|(i, m)| {
        if m["role"] != "user" || m[ARCHIVED] == true {
            return None;
        }
        let body = m["content"].as_str()?;
        if !work.prompt.is_empty() && body.starts_with(&work.prompt) {
            return Some((i, work.prompt.as_str()));
        }
        let text = body.split("\nAvailable skills (").next()?;
        (clean(text) && (work.prompt.is_empty() || work.prompt.strip_suffix(text)?.ends_with('\n')))
            .then_some((i, text))
    })
}

struct Source<'a> {
    ordinal: usize,
    id: &'a str,
    body: &'a str,
    fields: Vec<Range<usize>>,
}

// Locate the exact serialized fields, never the decoded text. Offsets are
// meaningful even for quotes, escaped newlines and parallel tool responses.
fn observation<'a>(
    work: &Work,
    ordinal: usize,
    calls: &[Value],
    reply: &'a Value,
    limits: &Limits,
) -> Option<Source<'a>> {
    let id = compact::label(&reply["tool_call_id"])?;
    let call = calls.iter().find(|c| c["id"] == id)?;
    let name = call["function"]["name"].as_str()?;
    let body = reply["content"].as_str()?;
    if body.len() > limits.tool_output_bytes || !clean(body) {
        return None;
    }
    let report: Value = serde_json::from_str(body).ok()?;
    let mut fields = Vec::new();
    let mut cursor = 0;
    let mut read = |tool: &str, v: &Value| -> Option<()> {
        if !work.scope.permits(tool) || v["truncated"] == true || !v["error"].is_null() {
            return None;
        }
        let key = match tool {
            "read_file" if clean(v["text"].as_str()?) => "text",
            "search_text"
                if v["matches"].as_array()?.iter().all(|hit| {
                    hit["snippet"].as_str().is_some_and(clean)
                        && hit["path"].as_str().is_some_and(clean)
                }) =>
            {
                "matches"
            }
            "search_files" | "list_files"
                if v["files"]
                    .as_array()?
                    .iter()
                    .all(|file| file["path"].as_str().is_some_and(clean)) =>
            {
                "files"
            }
            _ => return None,
        };
        let marker = format!("\"{key}\":");
        let start = cursor + body[cursor..].find(&marker)? + marker.len();
        let serialized = v[key].to_string();
        if !body[start..].starts_with(&serialized) {
            return None;
        }
        cursor = start + serialized.len();
        fields.push(start..cursor);
        Some(())
    };
    if name == "submit_plan" {
        if report["accepted"] == false || report["truncated"] == true {
            return None;
        }
        for step in report["results"].as_array()? {
            if step["state"] != "completed" {
                return None;
            }
            read(step["tool"].as_str()?, &step["output"])?;
        }
    } else {
        read(name, &report)?;
    }
    (!fields.is_empty()).then_some(Source {
        ordinal,
        id,
        body,
        fields,
    })
}

// Offsets refer to the original body. ASCII folding preserves length. Adjacent
// Han pairs work without a dictionary, including inside longer Chinese prompts.
fn words(text: &str, mut emit: impl FnMut(usize, &str)) {
    let lower = text.to_ascii_lowercase();
    let mut start = None;
    let mut han = None;
    let mut escaped = false;
    for (i, c) in lower.char_indices().chain([(text.len(), ' ')]) {
        if escaped {
            escaped = false;
            continue;
        }
        if c.is_ascii_alphanumeric() || matches!(c, '_' | '-') {
            start.get_or_insert(i);
            han = None;
            continue;
        }
        if let Some(from) = start.take() {
            let word = &lower[from..i];
            if (3..=64).contains(&word.len())
                && word.bytes().any(|b| b.is_ascii_alphabetic())
                && !matches!(
                    word,
                    "the"
                        | "and"
                        | "for"
                        | "from"
                        | "that"
                        | "this"
                        | "with"
                        | "read"
                        | "file"
                        | "files"
                        | "path"
                        | "snippet"
                        | "line"
                        | "column"
                        | "name"
                        | "kind"
                        | "bytes"
                        | "true"
                        | "false"
                        | "null"
                )
            {
                emit(from, word);
            }
        }
        escaped = c == '\\';
        if ('\u{3400}'..='\u{9fff}').contains(&c) {
            if let Some(from) = han.replace(i) {
                emit(from, &lower[from..i + c.len_utf8()]);
            }
        } else {
            han = None;
        }
    }
}

#[derive(Default)]
struct Query(HashMap<String, u8>);
impl Query {
    fn extend(&mut self, text: &str, priority: u8, cap: usize) {
        words(text, |_, word| {
            if self.0.len() < cap && !self.0.contains_key(word) {
                self.0.insert(word.to_owned(), priority);
            }
        });
    }
}

struct Hit<'a> {
    source: &'a Source<'a>,
    span: Range<usize>,
    priority: u8,
    term: &'a str,
}

impl<'a> Hit<'a> {
    fn quote(&self) -> &'a str {
        &self.source.body[self.span.clone()]
    }
    fn record(&self) -> Value {
        json!({"result_index": self.source.ordinal, "call_id": self.source.id,
            "start_byte": self.span.start, "end_byte": self.span.end, "quote":self.quote()})
    }
}

// One vote per term per observation. Repetition cannot inflate a document's
// rank. Prefer user terms, then rare shared identifiers, then newer replies.
fn rank<'a>(sources: &'a [Source<'a>], query: &'a Query) -> Vec<Hit<'a>> {
    let mut counts = HashMap::new();
    let mut hits = Vec::new();
    for source in sources {
        let mut seen = std::collections::HashSet::new();
        for field in &source.fields {
            words(&source.body[field.clone()], |pos, word| {
                let Some((term, &priority)) = query.0.get_key_value(word) else {
                    return;
                };
                if !seen.insert(term.as_str()) {
                    return;
                }
                *counts.entry(term.as_str()).or_insert(0usize) += 1;
                let center = field.start + pos + term.len() / 2;
                let start = source.body.ceil_char_boundary(
                    center
                        .saturating_sub(QUOTE / 2)
                        .min(field.end.saturating_sub(QUOTE))
                        .max(field.start),
                );
                let end = source
                    .body
                    .floor_char_boundary((start + QUOTE).min(field.end));
                hits.push(Hit {
                    source,
                    span: start..end,
                    priority,
                    term,
                });
            });
        }
    }
    hits.retain(|h| counts[h.term] <= 2 || counts[h.term] * 2 <= sources.len());
    hits.sort_by_key(|h| {
        (
            Reverse(h.priority),
            counts[h.term],
            Reverse(h.term.len()),
            Reverse(h.source.ordinal),
        )
    });
    let mut seen = std::collections::HashSet::new();
    hits.retain(|h| seen.insert(h.source.ordinal));
    hits
}

pub(super) fn inject(
    work: &Work,
    limits: &Limits,
    slot: &mut Slot,
    messages: &mut [Value],
) -> Result<()> {
    let Some((user, goal)) = intent(work) else {
        return Ok(());
    };
    let mut query = Query::default();
    query.extend(goal, 2, TERMS);
    let mut sources = Vec::new();
    let mut calls = &[][..];
    let mut ordinal = 0;
    let last_batch = work
        .messages
        .iter()
        .rposition(|m| m["tool_calls"].is_array())
        .unwrap_or_default();
    for (i, m) in work.messages.iter().enumerate() {
        if let Some(batch) = m["tool_calls"].as_array() {
            calls = batch;
        } else if m["role"] == "tool" {
            // Only projected, intact replies may introduce related terms. A
            // tighter wire cap can clip even the most recent batch.
            let recent = i > last_batch.max(user) && messages.contains(m);
            if (ordinal < slot.discarded || recent)
                && let Some(source) = observation(work, ordinal, calls, m, limits)
            {
                if recent {
                    for field in source.fields {
                        query.extend(&source.body[field], 1, TERMS * 2);
                    }
                } else {
                    sources.push(source);
                }
            }
            ordinal += 1;
        }
    }
    let direct = rank(&sources, &query);
    let Some(first) = direct.first() else {
        return Ok(());
    };
    // A first hit can point to another old result, e.g. order -> shipment
    // code -> delivery date. Follow only one hop and only novel terms.
    let mut link = Query::default();
    link.extend(first.quote(), 1, TERMS);
    link.0.retain(|word, _| !query.0.contains_key(word));
    let linked = if link.0.is_empty() {
        vec![]
    } else {
        rank(&sources, &link)
    };
    let mut selected = Vec::<Value>::new();
    for hit in direct
        .iter()
        .take(1)
        .chain(&linked)
        .chain(direct.iter().skip(1))
    {
        if !selected
            .iter()
            .any(|v| v["result_index"] == hit.source.ordinal || v["quote"] == hit.quote())
        {
            selected.push(hit.record());
            if selected.len() == COUNT {
                break;
            }
        }
    }
    attach(&mut messages[slot.index]["content"], slot, selected)
}

// At most three quotes and 24 metadata entries. Prefer the most useful
// evidence, preserving the most recent metadata and every real message.
fn attach(content: &mut Value, slot: &mut Slot, mut selected: Vec<Value>) -> Result<()> {
    let original = serde_json::to_vec(&*content)?.len();
    let capacity = original + slot.available;
    let prefix = compact::DIGEST_PREFIX;
    let raw = content
        .as_str()
        .and_then(|s| s.strip_prefix(prefix))
        .context("missing digest")?;
    let data: Value = serde_json::from_str(raw)?;
    while !selected.is_empty() {
        let mut next = data.clone();
        next["untrusted_recall"] = json!(selected);
        let mut candidate = format!("{prefix}{next}");
        let mut size = serde_json::to_vec(&candidate)?.len();
        // Removing metadata cannot change the wire cost of the recall field.
        if size <= original + WIRE {
            while size > capacity {
                let recent = next["recent"]
                    .as_array_mut()
                    .context("missing recent metadata")?;
                if recent.len() <= 1 {
                    break;
                }
                recent.remove(0);
                next["omitted"] = json!(slot.discarded - recent.len());
                candidate = format!("{prefix}{next}");
                size = serde_json::to_vec(&candidate)?.len();
            }
            if size <= capacity {
                *content = Value::String(candidate);
                slot.available = capacity - size;
                break;
            }
        }
        selected.pop();
    }

    Ok(())
}

#[cfg(test)]
mod tests;
