//! Decode complete JSON replies and incremental SSE into a single public shape.
//! Provider metadata, hidden model reasoning and untrusted error strings stay out.
use std::collections::{BTreeMap, BTreeSet};

use super::{Style, network_error};
use anyhow::{Result, anyhow, bail, ensure};
use reqwest::Response;
use serde_json::{Value, json};
use tokio::sync::mpsc::Sender;

const MAX_REPLY: usize = 8 * 1024 * 1024;
const MAX_CALLS: usize = 128;

pub(super) async fn read(
    mut res: Response,
    style: Style,
    tx: &Sender<String>,
    started: &mut bool,
) -> Result<Value> {
    let sse = res
        .headers()
        .get("content-type")
        .and_then(|v| v.to_str().ok())
        .is_some_and(|t| {
            t.split(';')
                .next()
                .unwrap_or("")
                .trim()
                .eq_ignore_ascii_case("text/event-stream")
        });
    let mut reply = Reply::default();
    let mut buf = Vec::new();
    let mut event = Vec::new();
    let mut seen = 0;
    while let Some(chunk) = res.chunk().await.map_err(network_error)? {
        seen += chunk.len();
        ensure!(seen <= MAX_REPLY, "model reply exceeds size limit");
        let mut scan = buf.len();
        buf.extend_from_slice(&chunk);
        if !sse {
            continue;
        }
        // Retain bytes up to LF, including any split UTF-8 codepoint, across chunks.
        let mut offset = 0;
        while let Some(end) = buf[scan..].iter().position(|b| *b == b'\n') {
            let line = &buf[offset..scan + end];
            scan += end + 1;
            offset = scan;
            if let Some(frame) = sse_line(line, &mut event)? {
                if frame.is_null() {
                    return reply.finish();
                }
                ensure!(frame["error"].is_null(), "model stream error");
                *started = true;
                let old_len = reply.text.len();
                let done = reply.ingest(style, &frame, true)?;
                emit(tx, &reply.text[old_len..]).await?;
                if done {
                    return reply.finish();
                }
            }
        }
        buf.drain(..offset);
    }
    ensure!(!sse, "model stream closed without completion");
    let doc: Value = serde_json::from_slice(&buf).map_err(|_| anyhow!("invalid model response"))?;
    ensure!(doc["error"].is_null(), "model returned an error");
    *started = true;
    reply.ingest(style, &doc, false)?;
    let message = reply.finish()?;
    emit(tx, message["content"].as_str().unwrap_or_default()).await?;
    Ok(message)
}

// The null sentinel denotes [DONE]. Handle consecutive one-line data frames
// (some compatible servers omit the blank separator) and multiline SSE data.
fn sse_line(line: &[u8], event: &mut Vec<u8>) -> Result<Option<Value>> {
    let line = line.strip_suffix(b"\r").unwrap_or(line);
    if let Some(data) = line.strip_prefix(b"data:") {
        let data = data.trim_ascii();
        if event.is_empty() {
            if data == b"[DONE]" {
                return Ok(Some(Value::Null));
            }
            match serde_json::from_slice::<Value>(data) {
                Ok(value) if value.is_object() => return Ok(Some(value)),
                Err(e) if e.is_eof() => (),
                _ => bail!("invalid model event"),
            }
        }
        event.extend_from_slice(data);
        event.push(b'\n');
    } else if line.is_empty() && !event.is_empty() {
        let value: Value =
            serde_json::from_slice(event).map_err(|_| anyhow!("invalid model event"))?;
        ensure!(value.is_object(), "malformed model event");
        event.clear();
        return Ok(Some(value));
    }
    Ok(None)
}

async fn emit(tx: &Sender<String>, text: &str) -> Result<()> {
    if !text.is_empty() {
        tx.send(text.to_owned())
            .await
            .map_err(|_| anyhow!("model request cancelled"))?;
    }
    Ok(())
}

#[derive(Default)]
struct Call {
    id: String,
    name: String,
    args: String,
}

#[derive(Default)]
struct Reply {
    text: String,
    calls: BTreeMap<usize, Call>,
}

impl Reply {
    fn call(&mut self, index: usize) -> Result<&mut Call> {
        ensure!(
            self.calls.len() < MAX_CALLS || self.calls.contains_key(&index),
            "too many model tool calls"
        );
        Ok(self.calls.entry(index).or_default())
    }

    fn ingest(&mut self, style: Style, v: &Value, streaming: bool) -> Result<bool> {
        match style {
            Style::Chat => self.chat(v, streaming),
            Style::Responses => self.responses(v, streaming),
            Style::Messages => self.messages(v, streaming),
        }
    }

    fn chat(&mut self, v: &Value, streaming: bool) -> Result<bool> {
        let choice = &v["choices"][0];
        if choice.is_null() && streaming && v["usage"].is_object() {
            return Ok(false);
        }
        ensure!(choice.is_object(), "missing model choice");
        let part = &choice[if streaming { "delta" } else { "message" }];
        if let Some(text) = part["content"]
            .as_str()
            .or_else(|| part["refusal"].as_str())
        {
            self.text.push_str(text);
        }
        if let Some(calls) = part["tool_calls"].as_array() {
            for (i, item) in calls.iter().enumerate() {
                let index = item["index"].as_u64().unwrap_or(i as u64) as usize;
                let call = self.call(index)?;
                if let Some(id) = item["id"].as_str() {
                    ensure!(call.id.is_empty() || call.id == id, "inconsistent tool id");
                    call.id = id.to_owned();
                }
                let function = &item["function"];
                if let Some(name) = function["name"].as_str() {
                    call.name.push_str(name);
                }
                if let Some(args) = function["arguments"].as_str() {
                    call.args.push_str(args);
                }
            }
        }
        match choice["finish_reason"].as_str() {
            Some("stop" | "tool_calls") => Ok(true),
            None => Ok(!streaming),
            _ => bail!("model reply incomplete"),
        }
    }

    fn responses(&mut self, v: &Value, streaming: bool) -> Result<bool> {
        let response = if streaming {
            match v["type"].as_str() {
                Some("response.output_text.delta" | "response.refusal.delta") => {
                    self.text.push_str(v["delta"].as_str().unwrap_or_default());
                    return Ok(false);
                }
                Some("response.completed") => &v["response"],
                Some("response.failed" | "response.incomplete" | "error") => {
                    bail!("model response failed")
                }
                _ => return Ok(false),
            }
        } else {
            v
        };
        ensure!(
            response["status"].is_null() || response["status"] == "completed",
            "model response incomplete"
        );
        let mut text = String::new();
        for (i, item) in response["output"]
            .as_array()
            .into_iter()
            .flatten()
            .enumerate()
        {
            match item["type"].as_str() {
                Some("message") => {
                    for block in item["content"].as_array().into_iter().flatten() {
                        if matches!(block["type"].as_str(), Some("output_text" | "refusal")) {
                            text.push_str(
                                block["text"]
                                    .as_str()
                                    .or_else(|| block["refusal"].as_str())
                                    .unwrap_or_default(),
                            );
                        }
                    }
                }
                Some("function_call") => {
                    let call = self.call(i)?;
                    call.id = item["call_id"].as_str().unwrap_or_default().to_owned();
                    call.name = item["name"].as_str().unwrap_or_default().to_owned();
                    call.args = item["arguments"].as_str().unwrap_or_default().to_owned();
                }
                _ => (),
            }
        }
        if !text.is_empty() {
            ensure!(text.starts_with(&self.text), "inconsistent model stream");
            self.text = text;
        }
        Ok(true)
    }

    fn messages(&mut self, v: &Value, streaming: bool) -> Result<bool> {
        let reason = if streaming {
            &v["delta"]["stop_reason"]
        } else {
            &v["stop_reason"]
        };
        ensure!(
            !matches!(reason.as_str(), Some("max_tokens" | "pause_turn")),
            "model response incomplete"
        );
        if !streaming {
            for (i, b) in v["content"].as_array().into_iter().flatten().enumerate() {
                self.block(i, b, false)?;
            }
            return Ok(true);
        }
        let idx = v["index"].as_u64().unwrap_or_default() as usize;
        match v["type"].as_str() {
            Some("content_block_start") => self.block(idx, &v["content_block"], true)?,
            Some("content_block_delta") => {
                let delta = &v["delta"];
                match delta["type"].as_str() {
                    Some("text_delta") => self
                        .text
                        .push_str(delta["text"].as_str().unwrap_or_default()),
                    Some("input_json_delta") => self
                        .call(idx)?
                        .args
                        .push_str(delta["partial_json"].as_str().unwrap_or_default()),
                    _ => (),
                }
            }
            Some("content_block_stop") => {
                if let Some(call) = self.calls.get_mut(&idx)
                    && call.args.is_empty()
                {
                    call.args = "{}".to_owned();
                }
            }
            Some("message_stop") => return Ok(true),
            Some("error") => bail!("model message failed"),
            _ => (),
        }
        Ok(false)
    }

    fn block(&mut self, index: usize, block: &Value, streaming: bool) -> Result<()> {
        match block["type"].as_str() {
            Some("text") => self
                .text
                .push_str(block["text"].as_str().unwrap_or_default()),
            Some("tool_use") => {
                let call = self.call(index)?;
                call.id = block["id"].as_str().unwrap_or_default().to_owned();
                call.name = block["name"].as_str().unwrap_or_default().to_owned();
                if !streaming || block["input"].as_object().is_some_and(|m| !m.is_empty()) {
                    call.args = block["input"].to_string();
                }
            }
            _ => (),
        }
        Ok(())
    }

    fn finish(self) -> Result<Value> {
        ensure!(
            !self.text.is_empty() || !self.calls.is_empty(),
            "empty model reply"
        );
        let mut out = json!({"role":"assistant","content":self.text});
        if !self.calls.is_empty() {
            let mut calls = Vec::new();
            let mut ids = BTreeSet::new();
            for c in self.calls.into_values() {
                ensure!(
                    !c.name.is_empty() && !c.id.is_empty() && ids.insert(c.id.clone()),
                    "invalid model tool call"
                );
                ensure!(
                    serde_json::from_str::<Value>(&c.args).is_ok_and(|v| v.is_object()),
                    "invalid model tool arguments"
                );
                calls.push(json!({"id":c.id,"type":"function","function":{"name":c.name,"arguments":c.args}}));
            }
            out["tool_calls"] = Value::Array(calls);
        }
        Ok(out)
    }
}
