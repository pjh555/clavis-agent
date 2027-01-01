//! Bounded provider projections and a separate durable checkpoint cap.
//! Treat each batch of tool calls and replies as one conversation unit.
mod compact;
mod recall;
mod summary;
use crate::domain::{Action, Work, valid_key};
use anyhow::{Context, Result, bail, ensure};
pub(crate) use compact::{compact_checkpoint, for_review};
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::HashSet;
use summary::Slot;
pub(crate) use summary::Summary;

pub(crate) const ARCHIVED: &str = "__clavis_history";
pub(crate) const HISTORY_LIMIT: usize = 32;
const MIN_OUTPUT: usize = 128;

#[derive(Deserialize)]
#[serde(default, deny_unknown_fields)]
struct Limits {
    max_bytes: usize,
    history_turns: usize,
    tool_output_bytes: usize,
    compact: bool,
    evidence_recall: bool,
    model_summary: bool,
    summary_rounds: u8,
}
impl Default for Limits {
    fn default() -> Self {
        Self {
            max_bytes: 131_072,
            history_turns: 8,
            tool_output_bytes: 16_384,
            compact: true,
            evidence_recall: false,
            model_summary: false,
            summary_rounds: 2,
        }
    }
}
impl Limits {
    fn read(config: &Value) -> Result<Self> {
        let options: Self = match config.get("context") {
            Some(v) => {
                serde_json::from_value(v.clone()).context("invalid context configuration")?
            }
            None => Self::default(),
        };
        ensure!(
            (1024..=1_048_576).contains(&options.max_bytes)
                && options.history_turns <= HISTORY_LIMIT
                && options.summary_rounds <= 8
                && (MIN_OUTPUT..=1_048_576).contains(&options.tool_output_bytes),
            "context budget outside supported range"
        );
        Ok(options)
    }
}

/// Validate an operator's settings at startup, before performing any tool work.
pub fn validate_config(config: &Value) -> Result<()> {
    Limits::read(config).map(|_| ())
}

/// Check the wire protocol, including *all* results of a parallel tool batch.
/// Results may arrive in any order, but none may leak into the next batch.
fn validate(messages: &[Value]) -> Result<usize> {
    let first = messages.first().context("missing system message")?;
    ensure!(
        first["role"] == "system" && first["content"].is_string(),
        "invalid system message"
    );
    let mut seen = HashSet::new();
    let mut pending = HashSet::new();
    let mut history_end = 1;
    for (index, message) in messages.iter().enumerate() {
        let role = message["role"].as_str().context("invalid message role")?;
        if message[ARCHIVED] == true {
            let expected = if index % 2 == 1 { "user" } else { "assistant" };
            ensure!(
                index == history_end && role == expected && message.get("tool_calls").is_none(),
                "invalid history pair"
            );
            history_end += 1;
        }
        ensure!(
            role == "tool" || message.get("tool_call_id").is_none(),
            "unexpected tool result id"
        );
        ensure!(
            role == "assistant" || message.get("tool_calls").is_none(),
            "unexpected tool declaration"
        );
        if role == "tool" {
            let key = message["tool_call_id"]
                .as_str()
                .context("missing tool result id")?;
            ensure!(
                pending.remove(key) && message["content"].is_string(),
                "unknown or repeated tool result"
            );
            continue;
        }
        ensure!(
            pending.is_empty(),
            "missing tool result before next message"
        );
        match role {
            "system" if index == 0 => {}
            "user" => ensure!(message["content"].is_string(), "invalid user content"),
            "assistant" => {
                if let Some(raw) = message.get("tool_calls") {
                    let calls = raw.as_array().context("invalid tool batch")?;
                    ensure!(!calls.is_empty(), "empty tool batch");
                    for call in calls {
                        let action = Action::from_model(call)?;
                        let key = call["id"].as_str().context("missing tool id")?;
                        ensure!(
                            valid_key(key) && action.call_id == key && seen.insert(key),
                            "invalid or reused tool id"
                        );
                        pending.insert(key);
                    }
                } else {
                    ensure!(message["content"].is_string(), "invalid assistant content");
                }
            }
            _ => bail!("invalid or misplaced message role"),
        }
    }
    ensure!(pending.is_empty(), "missing final tool result");
    ensure!(
        history_end % 2 == 1
            && messages
                .get(history_end)
                .is_some_and(|m| m["role"] == "user"),
        "missing current user message or incomplete history"
    );
    Ok(history_end)
}

/// Return an explicit JSON envelope, not a broken fragment of tool JSON.
/// Keep both ends, since tools often put their outcome on the final line.
fn excerpt(original: &str, budget: usize) -> String {
    measured_excerpt(original, budget, str::len)
}

fn measured_excerpt(original: &str, budget: usize, measure: impl Fn(&str) -> usize) -> String {
    if original.len() <= budget && measure(original) <= budget {
        return original.to_owned();
    }
    let build = |half: usize| {
        let prefix = &original[..original.floor_char_boundary(half)];
        let suffix = &original[original.ceil_char_boundary(original.len() - half)..];
        json!({
            "truncated":true,
            "original_bytes":original.len(),
            "prefix":prefix,
            "suffix":suffix
        })
        .to_string()
    };
    // Escaping can expand input. Select the largest safe symmetric excerpt
    // in at most 20 probes, even for a body made entirely of control bytes.
    let (mut low, mut high) = (0, original.len().min(budget) / 2);
    while low < high {
        let half = (low + high).div_ceil(2);
        if measure(&build(half)) <= budget {
            low = half;
        } else {
            high = half - 1;
        }
    }
    build(low)
}

/// Retain valid JSON even when the record must fit in a checkpoint.
pub fn tool_content(value: &Value, config: &Value) -> Result<String> {
    let budget = Limits::read(config)?.tool_output_bytes;
    Ok(excerpt(&serde_json::to_string(value)?, budget))
}

/// The cap applies to the UTF-8 JSON bytes of {"messages":[...],"tools":[...]}.
/// Provider-specific framing and generated tokens are separate. No model-
/// specific token count is inferred from user text.
pub fn for_request(work: &Work, config: &Value, tools: &[Value]) -> Result<Vec<Value>> {
    Ok(project(work, config, tools)?.messages)
}

pub(crate) struct Projection {
    pub(crate) messages: Vec<Value>,
    slot: Option<Slot>,
}

pub(crate) fn project(work: &Work, config: &Value, tools: &[Value]) -> Result<Projection> {
    let limits = Limits::read(config)?;
    let source = &work.messages;
    let history_end = validate(source)?;
    let mut bytes = br#"{"messages":[],"tools":}"#.len() + serde_json::to_vec(tools)?.len();
    let mut active = Vec::with_capacity(source.len() - history_end + 1);
    for message in source[..1].iter().chain(source[history_end..].iter()) {
        let mut item = message.clone();
        if message["role"] == "tool" {
            let body = message["content"]
                .as_str()
                .context("missing tool content")?;
            item["content"] = Value::String(excerpt(body, limits.tool_output_bytes));
        }
        bytes += serde_json::to_vec(&item)?.len() + usize::from(!active.is_empty());
        active.push(item);
    }

    let mut slot = None;
    if bytes > limits.max_bytes {
        (bytes, slot) = compact::fit_active(&mut active, bytes, &limits)?;
    }
    ensure!(
        bytes <= limits.max_bytes,
        "active context exceeds context.max_bytes ({} > {})",
        bytes,
        limits.max_bytes
    );

    let mut newest = Vec::new();
    for pair in source[1..history_end]
        .as_chunks::<2>()
        .0
        .iter()
        .rev()
        .take(limits.history_turns)
    {
        let user = json!({"role":"user","content":pair[0]["content"]});
        let assistant = json!({"role":"assistant","content":pair[1]["content"]});
        let size = serde_json::to_vec(&user)?.len() + serde_json::to_vec(&assistant)?.len() + 2;
        if bytes + size > limits.max_bytes {
            break;
        }
        bytes += size;
        newest.push([user, assistant]);
    }
    if let Some(slot) = slot.as_mut() {
        slot.index += newest.len() * 2;
        slot.available = limits.max_bytes - bytes;
    }
    active.splice(1..1, newest.into_iter().rev().flatten());
    if limits.evidence_recall
        && let Some(slot) = &mut slot
    {
        recall::inject(work, &limits, slot, &mut active)?;
    }
    Ok(Projection {
        messages: active,
        slot: slot.filter(|_| limits.model_summary && limits.summary_rounds > 0),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    fn sample() -> Work {
        Work {
            messages: vec![
                json!({"role":"system","content":"policies"}),
                json!({"role":"user","content":"old",(ARCHIVED):true}),
                json!({"role":"assistant","content":"old reply",(ARCHIVED):true}),
                json!({"role":"user","content":"recent",(ARCHIVED):true}),
                json!({"role":"assistant","content":"recent reply",(ARCHIVED):true}),
                json!({"role":"user","content":"current request"}),
                json!({"role":"assistant","content":null,"tool_calls":[
                    {"type":"function","id":"first","function":{"name":"read_file","arguments":"{}"}},
                    {"type":"function","id":"second","function":{"name":"read_file","arguments":"{}"}}
                ]}),
                json!({"role":"tool","tool_call_id":"second","content":"long\n文档".repeat(600)}),
                json!({"role":"tool","tool_call_id":"first","content":"original outcome"}),
                json!({"role":"user","content":"correction"}),
            ],
            ..Default::default()
        }
    }

    #[test]
    fn complete_groups_and_utf8_excerpts_preserve_the_live_turn() -> Result<()> {
        let w = sample();
        let original = w.messages.clone();
        let config =
            json!({"context":{"max_bytes":1024,"tool_output_bytes":188,"history_turns":1}});
        let tools = [json!({"name":"read_file","parameters":"escaped \"text\""})];
        let sent = for_request(&w, &config, &tools)?;
        assert_eq!(sent.len(), 8);
        assert_eq!(sent[0], original[0]);
        assert_eq!(sent[1]["content"], "recent");
        assert_eq!(sent[2]["content"], "recent reply");
        assert_eq!(sent[3], original[5]);
        assert_eq!(sent[4], original[6]);
        assert_eq!(sent[5]["tool_call_id"], "second");
        let truncated: Value = serde_json::from_str(sent[5]["content"].as_str().unwrap())?;
        assert_eq!(truncated["truncated"], true);
        assert_eq!(sent[6], original[8]);
        assert_eq!(sent[7], original[9]);
        assert!(!json!(sent).to_string().contains(ARCHIVED));
        assert!(json!({"messages":sent,"tools":tools}).to_string().len() <= 1024);
        assert_eq!(w.messages, original);
        Ok(())
    }

    #[test]
    fn byte_cap_includes_json_escaping_and_tool_declarations() -> Result<()> {
        let mut w = sample();
        w.messages[7]["content"] = json!("small");
        let config = json!({"context":{"max_bytes":1024}});
        let mut tools = [json!({"description":"\n".repeat(10)})];
        let no_history = json!({"context":{"max_bytes":1024,"history_turns":0}});
        let projected = for_request(&w, &no_history, &tools)?;
        let room = 1024
            - json!({"messages":projected,"tools":tools})
                .to_string()
                .len();
        tools[0]["description"] = json!(format!("{}{}", "\n".repeat(10), "z".repeat(room)));
        let exact = for_request(&w, &config, &tools)?;
        assert_eq!(projected, exact);
        assert_eq!(
            json!({"messages":exact,"tools":tools}).to_string().len(),
            1024
        );
        tools[0]["description"] = json!(format!("{}+ ", tools[0]["description"].as_str().unwrap()));
        assert!(for_request(&w, &config, &tools).is_err());
        Ok(())
    }

    #[test]
    fn reject_orphan_missing_duplicate_and_injected_roles() {
        for variant in 0..7 {
            let mut w = sample();
            match variant {
                0 => {
                    w.messages.remove(8);
                }
                1 => w.messages[8]["tool_call_id"] = json!("second"),
                2 => w.messages[9]["role"] = json!("system"),
                3 => w.messages[6]["tool_calls"][1]["id"] = json!("first"),
                4 => w.messages[8]["tool_call_id"] = json!("not-declared"),
                5 => w.messages[5]["tool_calls"] = json!([]),
                _ => w.messages[9][ARCHIVED] = json!(true),
            }
            assert!(
                for_request(&w, &Value::Null, &[]).is_err(),
                "variant {variant}"
            );
        }
    }

    #[test]
    fn config_and_required_policy_are_never_silently_relaxed() {
        for options in [
            json!({"max_bytes":1023}),
            json!({"history_turns":33}),
            json!({"tool_output_bytes":4}),
            json!({"history_count":8}),
            json!({"summary_rounds":9}),
            json!({"model_summary":"yes"}),
            json!({"evidence_recall":"yes"}),
        ] {
            assert!(validate_config(&json!({"context":options})).is_err());
        }
        let mut w = sample();
        w.messages[0]["content"] = json!("policy".repeat(500));
        assert!(for_request(&w, &json!({"context":{"max_bytes":1024}}), &[]).is_err());
    }

    #[test]
    fn checkpoint_clipping_is_valid_json_even_for_control_characters() -> Result<()> {
        let input = json!({"value":"\u{0000} 漢字\n🌲\"".repeat(2048)});
        let body = tool_content(&input, &json!({"context":{"tool_output_bytes":128}}))?;
        assert!(body.len() <= 128);
        let record: Value = serde_json::from_str(&body)?;
        assert_eq!(record["truncated"], true);
        assert!(!record["prefix"].as_str().unwrap().is_empty());
        assert!(!record["suffix"].as_str().unwrap().is_empty());
        assert_eq!(record["original_bytes"], input.to_string().len());
        Ok(())
    }
}
