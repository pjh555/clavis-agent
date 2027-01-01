//! Translate one tool loop into a provider's wire format.
use super::{Provider, Style};
use anyhow::{Result, anyhow, ensure};
use serde_json::{Value, json};

impl Provider {
    pub(super) fn body(&self, messages: &[Value], tools: &[Value]) -> Result<Value> {
        let cfg = &self.settings;
        let mut body = json!({"model":cfg.model, "stream":cfg.stream.unwrap_or(true)});
        if let Some(temp) = cfg.temperature {
            body["temperature"] = json!(temp);
        }
        if let Some(tokens) = cfg.max_tokens {
            body[if cfg.api_style == Style::Responses {
                "max_output_tokens"
            } else {
                "max_tokens"
            }] = json!(tokens);
        }
        match cfg.api_style {
            Style::Chat => body["messages"] = json!(messages),
            Style::Responses | Style::Messages => {
                let (instructions, inputs): (Vec<_>, Vec<_>) = messages
                    .iter()
                    .partition(|m| matches!(m["role"].as_str(), Some("system" | "developer")));
                let system = instructions
                    .iter()
                    .filter_map(|m| m["content"].as_str())
                    .collect::<Vec<_>>()
                    .join("\n");
                if cfg.api_style == Style::Responses {
                    body["input"] = json!(response_items(inputs));
                    body["store"] = json!(false);
                    if !system.is_empty() {
                        body["instructions"] = json!(system);
                    }
                } else {
                    body["messages"] = json!(message_blocks(inputs)?);
                    body["max_tokens"] = json!(cfg.max_tokens.unwrap_or(2048));
                    if !system.is_empty() {
                        body["system"] = json!(system);
                    }
                }
            }
        }
        if !tools.is_empty() {
            let converted: Vec<_> = tools
                .iter()
                .map(|tool| {
                    let func = &tool["function"];
                    match cfg.api_style {
                        Style::Chat => tool.clone(),
                        Style::Responses => json!({"type":"function","name":func["name"],
                        "description":func["description"],"parameters":func["parameters"]}),
                        Style::Messages => {
                            json!({"name":func["name"],"description":func["description"],
                        "input_schema":func["parameters"]})
                        }
                    }
                })
                .collect();
            body["tools"] = Value::Array(converted);
        }
        // Never add provider-hosted tools behind the permission registry's back.
        if self.deepseek {
            let opts = &cfg.deepseek;
            let mode = opts["thinking"].as_str().unwrap_or("auto");
            let effort = opts["reasoning_effort"].as_str();
            match cfg.api_style {
                Style::Responses => {
                    if mode == "disabled" {
                        body["reasoning"] = json!({"effort":"none"});
                    } else if let Some(e) = effort {
                        body["reasoning"] = json!({"effort":e});
                    }
                }
                style => {
                    if matches!(mode, "enabled" | "disabled") || mode == "auto" && effort.is_some()
                    {
                        body["thinking"] =
                            json!({"type":if mode=="disabled" {"disabled"} else {"enabled"}});
                    }
                    if let Some(e) = effort.filter(|_| mode != "disabled") {
                        if style == Style::Messages {
                            body["output_config"] = json!({"effort":e});
                        } else {
                            body["reasoning_effort"] = json!(e);
                        }
                    }
                }
            }
        }
        Ok(body)
    }
}

fn calls(m: &Value) -> impl Iterator<Item = &Value> {
    m["tool_calls"].as_array().into_iter().flatten()
}

fn response_items(messages: Vec<&Value>) -> Vec<Value> {
    let mut out = Vec::new();
    for m in messages {
        if m["role"] == "tool" {
            out.push(json!({"type":"function_call_output","call_id":m["tool_call_id"],"output":m["content"]}));
            continue;
        }
        if !m["content"].is_null() && m["content"] != "" {
            out.push(json!({"role":m["role"],"content":m["content"]}));
        }
        for c in calls(m) {
            out.push(json!({"type":"function_call","call_id":c["id"],
                "name":c["function"]["name"],"arguments":c["function"]["arguments"]}));
        }
    }
    out
}

fn message_blocks(messages: Vec<&Value>) -> Result<Vec<Value>> {
    let mut out = Vec::new();
    let mut results = Vec::new();
    for m in messages {
        if m["role"] == "tool" {
            results.push(json!({"type":"tool_result","tool_use_id":m["tool_call_id"],"content":m["content"]}));
            continue;
        }
        if !results.is_empty() {
            out.push(json!({"role":"user","content":results}));
            results.clear();
        }
        let mut blocks = Vec::new();
        if let Some(text) = m["content"].as_str().filter(|text| !text.is_empty()) {
            blocks.push(json!({"type":"text","text":text}));
        }
        ensure!(
            m["content"].is_null() || m["content"].is_string(),
            "messages API requires text input"
        );
        for call in calls(m) {
            let args: Value =
                serde_json::from_str(call["function"]["arguments"].as_str().unwrap_or(""))
                    .map_err(|_| anyhow!("invalid tool arguments in conversation"))?;
            blocks.push(json!({"type":"tool_use","id":call["id"],"name":call["function"]["name"],"input":args}));
        }
        out.push(json!({"role":m["role"],"content":blocks}));
    }
    if !results.is_empty() {
        out.push(json!({"role":"user","content":results}));
    }
    Ok(out)
}
