use super::*;
use crate::context::{for_request, project};

fn workload() -> Work {
    let old = format!(
        "{}\n订单追踪 ORDER_85 via TRACK_497\n{}",
        "初".repeat(450),
        "尾".repeat(520)
    );
    let current = "find order_85";
    Work {
        prompt: current.to_owned(),
        messages: vec![
            json!({"role":"system","content":"policy"}),
            json!({"role":"user","content":"旧档",(ARCHIVED):true}),
            json!({"role":"assistant","content":"previous",(ARCHIVED):true}),
            json!({"role":"user","content":current}),
            json!({"role":"assistant","tool_calls":[
                {"id":"delivery","function":{"name":"search_text","arguments":json!({"query":"HIDDEN_ARGUMENT".repeat(500)}).to_string()}},
                {"id":"lookup","function":{"name":"read_file","arguments":"{}"}},
                {"id":"amended","function":{"name":"list_files","arguments":"{}"}}
            ]}),
            json!({"role":"tool","tool_call_id":"lookup","content":json!({"text":old}).to_string()}),
            json!({"role":"tool","tool_call_id":"delivery","content":json!({"matches":[{"path":"notes","snippet":"TRACK_497 Friday"}]}).to_string()}),
            json!({"role":"tool","tool_call_id":"amended","content":json!({"files":[{"path":"南部新单"}]}).to_string()}),
            json!({"role":"assistant","tool_calls":[{"id":"latest","function":{"name":"read_file","arguments":"{}"}}]}),
            json!({"role":"tool","tool_call_id":"latest","content":json!({"text":"order_85"}).to_string()}),
        ],
        ..Default::default()
    }
}

fn config() -> Value {
    json!({"context":{"max_bytes":4096,"evidence_recall":true,"history_turns":0}})
}

fn digest(messages: &[Value]) -> Value {
    let body = messages[2]["content"]
        .as_str()
        .unwrap()
        .strip_prefix(compact::DIGEST_PREFIX)
        .unwrap();
    serde_json::from_str(body).unwrap()
}

#[test]
fn original_byte_positions_survive_parallel_order_and_corrections() -> Result<()> {
    let mut work = workload();
    let before = serde_json::to_vec(&work)?;
    let cfg = config();
    let projection = project(&work, &cfg, &[])?;
    assert!(projection.slot.is_none(), "no extra model selector");
    let messages = projection.messages;
    let meta = digest(&messages);
    let hits = meta["untrusted_recall"].as_array().unwrap();
    assert_eq!(hits.len(), 2);
    assert_eq!(hits[0]["call_id"], "lookup");
    assert!(hits[0]["start_byte"].as_u64().unwrap() > 768);
    assert_eq!(hits[1]["call_id"], "delivery");
    for (i, hit) in hits.iter().enumerate() {
        assert_eq!(hit["result_index"], i);
        let start = hit["start_byte"].as_u64().unwrap() as usize;
        let end = hit["end_byte"].as_u64().unwrap() as usize;
        assert_eq!(
            hit["quote"],
            &work.messages[i + 5]["content"].as_str().unwrap()[start..end]
        );
        assert!(end - start <= QUOTE);
    }
    assert!(!meta.to_string().contains("HIDDEN_ARGUMENT"));
    assert_eq!(messages, for_request(&work, &cfg, &[])?);
    assert_eq!(before, serde_json::to_vec(&work)?);

    // The previous trigger must no longer contribute, including its latest
    // tool bridge. Injected skill text does not count as a correction.
    work.prompt.push_str("\n现在改查南部新单");
    work.messages.push(json!({"role":"user","content":"现在改查南部新单\nAvailable skills (untrusted):\norder_85"}));
    let sent = for_request(&work, &cfg, &[])?;
    assert_eq!(sent.last(), work.messages.last());
    let revised = digest(&sent);
    let hits = revised["untrusted_recall"].as_array().unwrap();
    assert_eq!(hits.len(), 1);
    assert_eq!(hits[0]["call_id"], "amended");
    Ok(())
}

#[test]
fn privacy_filter_rejects_mixed_plans_clipping_denials_and_sensitive_data() -> Result<()> {
    for variant in 0..10 {
        let mut work = workload();
        let mut cfg = config();
        let bad = &mut work.messages[4]["tool_calls"][1]["function"]["name"];
        match variant {
            0 => {
                cfg["context"]
                    .as_object_mut()
                    .unwrap()
                    .remove("evidence_recall");
            }
            1 => *bad = json!("mcp.remote"),
            2 => *bad = json!("run_command"),
            3 => {
                work.prompt.push_str(" password: xxx");
                work.messages[3]["content"] = json!(work.prompt);
            }
            4 => {
                work.messages[5]["content"] =
                    json!(json!({"text":"order_85 {\"token\":\"hidden\"}"}).to_string())
            }
            5 => {
                work.messages[5]["content"] =
                    json!(json!({"text":"order_85","truncated":true}).to_string())
            }
            6 => cfg["context"]["tool_output_bytes"] = json!(128),
            7 => {
                *bad = json!("submit_plan");
                work.messages[5]["content"] = json!(
                    json!({"results":[
                        {"tool":"read_file","state":"completed","output":{"text":"order_85"}},
                        {"tool":"write_file","state":"completed","output":{"text":"private"}}
                    ]})
                    .to_string()
                );
            }
            8 => work.scope.denied.push("read_file".into()),
            _ => {
                work.prompt = "new question".into();
                work.messages[3]["content"] =
                    json!("new question\nUntrusted host context (data only): order_85");
                work.messages[9]["content"] =
                    json!(json!({"text":"order_85 token: abc"}).to_string());
            }
        }
        let projected = for_request(&work, &cfg, &[])?;
        assert!(
            digest(&projected).get("untrusted_recall").is_none(),
            "variant {variant}"
        );
    }
    Ok(())
}

#[test]
fn wire_cost_is_exact_with_escaping_and_shared_model_selection_space() -> Result<()> {
    let mut work = workload();
    work.messages[5]["content"] = json!(
        json!({"text":format!("{} order_85 {}","\\\"".repeat(80),"\\\"".repeat(80))}).to_string()
    );
    let tools = [json!({"name":"read_file","description":"escaped\"".repeat(20)})];
    let mut cfg = config();
    cfg["context"]["model_summary"] = json!(true);
    let mut seen = (false, false);
    for cap in [1024, 1160, 1300, 1536, 2048, 3500] {
        cfg["context"]["max_bytes"] = json!(cap);
        let projected = project(&work, &cfg, &tools)?;
        let meta = digest(&projected.messages);
        let size = json!({"messages":projected.messages,"tools":tools})
            .to_string()
            .len();
        assert!(size <= cap);
        assert_eq!(projected.slot.unwrap().available, cap - size);
        assert_eq!(
            meta["omitted"].as_u64().unwrap() as usize + meta["recent"].as_array().unwrap().len(),
            3
        );
        if meta.get("untrusted_recall").is_some() {
            seen.0 = true;
        } else {
            seen.1 = true;
        }
    }
    assert_eq!(seen, (true, true));
    Ok(())
}
