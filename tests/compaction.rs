//! A long call loop with enough arguments and receipts to exhaust a small
//! context. The check is against the same JSON shape the provider receives.
use anyhow::Result;
use clavis_agent::{
    Harness, ModelRequest,
    tools::{NativeTool, Risk},
};
use serde_json::{Value, json};
use std::sync::{
    Arc,
    atomic::{AtomicUsize, Ordering},
};

const CAP: usize = 7200;
const COUNT: usize = 8;

async fn exercise(compact: bool, reuse_id: bool) -> Result<(Value, usize, usize)> {
    let tmp = tempfile::tempdir()?;
    let count = Arc::new(AtomicUsize::new(0));
    let projections = Arc::new(AtomicUsize::new(0));
    let calls = count.clone();
    let tool = NativeTool::new(
        "probe",
        "Read a probe",
        Risk::Read,
        json!({"type":"object","required":["input"],"properties":{"input":{"type":"string"}}}),
        move |_| {
            let n = calls.fetch_add(1, Ordering::SeqCst) + 1;
            async move { Ok(json!({"sample":n,"text":"large output".repeat(120)})) }
        },
    )?;
    let calls = count.clone();
    let summaries = projections.clone();
    let model = Arc::new(move |req: ModelRequest| {
        let n = calls.load(Ordering::SeqCst);
        let summaries = summaries.clone();
        async move {
            let wire = json!({"messages":req.messages,"tools":req.functions});
            assert!(wire.to_string().len() <= CAP);
            if req.functions.is_empty() {
                let body: Value =
                    serde_json::from_str(req.messages[1]["content"].as_str().unwrap())?;
                assert_eq!(body["goal"], "Read eight probes");
                assert_eq!(body["proposed_answer"], "Probe 8 was reached");
                let receipts = body["receipts"].as_array().unwrap();
                assert_eq!(receipts.len(), COUNT);
                assert!(receipts.iter().any(|r| r["truncated"] == true));
                assert_eq!(receipts[0]["id"], "1:step1");
                assert_eq!(receipts[COUNT - 1]["id"], "8:step8");
                return Ok(json!({"role":"assistant","content":json!({
                    "decision":"accept","effect":"observe","evidence":["1:step1","8:step8"],
                    "reason":"All eight probes completed"
                }).to_string()}));
            }
            assert_eq!(req.messages[1]["content"], "Read eight probes");
            if n > 0 && compact {
                let last = req.messages.last().unwrap();
                assert_eq!(last["tool_call_id"], format!("call{n}"));
                let report: Value = serde_json::from_str(last["content"].as_str().unwrap())?;
                assert_eq!(report["results"][0]["output"]["sample"], n);
            }
            if req.messages.iter().any(|m| {
                m["content"]
                    .as_str()
                    .is_some_and(|s| s.starts_with("Untrusted tool history"))
            }) {
                summaries.fetch_add(1, Ordering::SeqCst);
                if reuse_id {
                    return Ok(proposal(1));
                }
            }
            if n == COUNT {
                return Ok(json!({"role":"assistant","content":"Probe 8 was reached"}));
            }
            Ok(proposal(n + 1))
        }
    });
    let config = json!({"permissions":{"native":true},"skills":{"enabled":false},
        "context":{"max_bytes":CAP,"compact":compact}});
    let app = Harness::open(tmp.path().join("state"), config, vec![tool], Some(model))?;
    let result = app
        .run(json!({"message":"Read eight probes","planning":true,"allowed_tools":["probe"]}))
        .await?;
    Ok((
        result,
        count.load(Ordering::SeqCst),
        projections.load(Ordering::SeqCst),
    ))
}

fn proposal(n: usize) -> Value {
    let arguments = json!({"steps":[{"id":format!("step{n}"),"tool":"probe","arguments":{"input":"中文".repeat(190)}}]});
    json!({"role":"assistant","content":null,"tool_calls":[{
        "type":"function","id":format!("call{n}"),
        "function":{"name":"submit_plan","arguments":arguments.to_string()}
    }]})
}

#[tokio::test]
async fn budgeted_active_plans_and_review_retain_original_receipts() -> Result<()> {
    let (result, count, summaries) = exercise(true, false).await?;
    assert_eq!(result["status"], "succeeded", "{result}");
    assert_eq!(count, COUNT);
    assert!(summaries > 0);
    assert_eq!(result["plan"]["verification"], "model_reviewed");
    assert_eq!(
        result["usage"],
        json!({"model_rounds":COUNT+2,"tool_attempts":COUNT})
    );
    let (off, count, summaries) = exercise(false, false).await?;
    assert_eq!(off["error_code"], "context_limit", "{off}");
    assert!(count < COUNT);
    assert_eq!(summaries, 0);
    Ok(())
}

#[tokio::test]
async fn compacting_the_projection_never_frees_a_used_call_id() -> Result<()> {
    let (result, count, summaries) = exercise(true, true).await?;
    assert_eq!(result["status"], "failed", "{result}");
    assert_eq!(result["error"], "duplicate plan call id");
    assert_eq!(summaries, 1);
    assert_eq!(result["usage"]["tool_attempts"], count);
    Ok(())
}

#[tokio::test]
async fn long_durable_plan_resumes_under_a_small_context() -> Result<()> {
    const MAX_BYTES: usize = 8192;
    const TOTAL: usize = 48;
    let tmp = tempfile::tempdir()?;
    let count = Arc::new(AtomicUsize::new(0));
    let open = || {
        let calls = count.clone();
        let tool = NativeTool::new(
            "probe",
            "Read a probe",
            Risk::Read,
            json!({"type":"object","required":["input"],"properties":{"input":{"type":"string"}}}),
            move |_| {
                let n = calls.fetch_add(1, Ordering::SeqCst) + 1;
                async move { Ok(json!({"sample":n})) }
            },
        )?;
        let calls = count.clone();
        let model = Arc::new(move |req: ModelRequest| {
            let n = calls.load(Ordering::SeqCst);
            async move {
                let wire = json!({"messages":req.messages,"tools":req.functions});
                assert!(wire.to_string().len() <= MAX_BYTES);
                if n > 0 {
                    assert_eq!(
                        req.messages.last().unwrap()["tool_call_id"],
                        format!("call{n}")
                    );
                }
                if n == TOTAL {
                    return Ok(json!({"role":"assistant","content":"48 probes done"}));
                }
                Ok(proposal(n + 1))
            }
        });
        let config = json!({"permissions":{"native":true},"skills":{"enabled":false},
            "context":{"max_bytes":MAX_BYTES},"harness":{"max_steps":60,"max_rounds":60}});
        Harness::open(tmp.path().join("state"), config, vec![tool], Some(model))
    };
    let mut app = open()?;
    let mut result = app.run(json!({"message":"Read 48 probes","planning":true,"durable":true,
        "session_id":"series","allowed_tools":["probe"],"yield_after_steps":12,
        "required_checks":[{"tool":"probe","arguments":{"input":"中文".repeat(190)},"expect":{"/sample":TOTAL}}]})).await?;
    let id = result["task_id"].as_str().unwrap().to_owned();
    for n in [12, 24, 36] {
        assert_eq!(result["status"], "paused", "{result}");
        assert_eq!(result["pause_reason"], "slice");
        assert_eq!(count.load(Ordering::SeqCst), n);
        drop(app);
        app = open()?;
        result = app.resume("series", &id, None).await?;
    }
    assert_eq!(result["status"], "succeeded", "{result}");
    assert_eq!(count.load(Ordering::SeqCst), TOTAL);
    assert_eq!(result["plan"]["verification"], "host_confirmed");
    assert_eq!(
        result["usage"],
        json!({"model_rounds":TOTAL+1,"tool_attempts":TOTAL})
    );
    assert_eq!(
        app.task(&id)?["operations"].as_array().unwrap().len(),
        TOTAL
    );
    Ok(())
}

/// The question does not mention the identifiers. Only the final file supplies
/// the order number. A middle span of file 1 gives the tracking number, and
/// another middle span of file 2 gives the answer. Both sources are outside
/// the selector's 12-source window by then. Reopen before that last inference.
#[tokio::test]
async fn local_recall_follows_two_links_after_repeated_compaction_and_restart() -> Result<()> {
    const MAX_BYTES: usize = 9216;
    const TOTAL: usize = 32;
    let tmp = tempfile::tempdir()?;
    let root = tmp.path().join("state");
    let requests = Arc::new(AtomicUsize::new(0));
    let open = || {
        let requests = requests.clone();
        let model = Arc::new(move |req: ModelRequest| {
            let n = requests.fetch_add(1, Ordering::SeqCst);
            async move {
                let wire = json!({"messages":req.messages,"tools":req.functions}).to_string();
                assert!(wire.len() <= MAX_BYTES, "{}", wire.len());
                assert!(
                    !req.functions.is_empty(),
                    "unexpected model selection or review"
                );
                if n > 0 {
                    assert_eq!(
                        req.messages.last().unwrap()["tool_call_id"],
                        format!("batch{n}")
                    );
                }
                if n == TOTAL {
                    let digest = req
                        .messages
                        .iter()
                        .find_map(|m| {
                            m["content"]
                                .as_str()
                                .filter(|s| s.starts_with("Untrusted tool history"))
                        })
                        .unwrap();
                    let meta: Value = serde_json::from_str(&digest[digest.find('{').unwrap()..])?;
                    assert!(meta["compacted_calls"].as_u64().unwrap() > 24);
                    let recalled = &meta["untrusted_recall"];
                    assert_eq!(recalled[0]["call_id"], "batch1", "{meta}");
                    assert!(
                        recalled[0]["quote"]
                            .as_str()
                            .unwrap()
                            .contains("ORDER_851 links parcel_571")
                    );
                    assert_eq!(recalled[1]["call_id"], "batch2", "{meta}");
                    assert!(
                        recalled[1]["quote"]
                            .as_str()
                            .unwrap()
                            .contains("parcel_571 抵达时间为周五")
                    );
                    assert!(!wire.contains("forbidden"));
                    return Ok(json!({"role":"assistant","content":"周五"}));
                }
                if n > 6 {
                    assert!(
                        !wire.contains("抵达时间"),
                        "unrelated data resurfaced too early"
                    );
                }
                let step = json!({"id":format!("read{n}"),"tool":"read_file",
                    "arguments":{"path":format!("record-{}",n+1)}});
                Ok(
                    json!({"role":"assistant","tool_calls":[{"id":format!("batch{}",n+1),"type":"function",
                    "function":{"name":"submit_plan","arguments":json!({"steps":[step]}).to_string()}}]}),
                )
            }
        });
        Harness::open(
            &root,
            json!({"permissions":{"files_read":true},"skills":{"enabled":false},
            "context":{"max_bytes":MAX_BYTES,"evidence_recall":true},
            "harness":{"max_steps":40,"max_rounds":40}}),
            vec![],
            Some(model),
        )
    };
    let mut app = open()?;
    for n in 1..=TOTAL {
        let middle = match n {
            1 => "ORDER_851 links parcel_571",
            2 => "parcel_571 抵达时间为周五",
            3 => "ORDER_851 password: forbidden",
            TOTAL => "order_851",
            _ => "other",
        };
        let content = if n == TOTAL {
            middle.to_owned()
        } else {
            format!("{}\n{middle}\n{}", "甲".repeat(420), "乙".repeat(420))
        };
        std::fs::write(root.join("files").join(format!("record-{n}")), content)?;
    }
    let mut result = app.run(json!({"message":"Find the delivery day","planning":true,"durable":true,
        "session_id":"order","allowed_tools":["read_file"],"yield_after_steps":8,
        "required_checks":[{"tool":"read_file","arguments":{"path":"record-32"},"expect":{"/text":"order_851"}}]})).await?;
    let id = result["task_id"].as_str().unwrap().to_owned();
    for n in [8, 16, 24] {
        assert_eq!(result["status"], "paused", "{result}");
        assert_eq!(requests.load(Ordering::SeqCst), n + 1);
        drop(app);
        app = open()?;
        result = app.resume("order", &id, None).await?;
    }
    assert_eq!(result["status"], "succeeded", "{result}");
    assert_eq!(result["plan"]["verification"], "host_confirmed");
    assert_eq!(
        result["usage"],
        json!({"model_rounds":TOTAL+1,"tool_attempts":TOTAL})
    );
    assert!(result.get("context_summary").is_none());
    assert_eq!(requests.load(Ordering::SeqCst), TOTAL + 1);
    Ok(())
}
