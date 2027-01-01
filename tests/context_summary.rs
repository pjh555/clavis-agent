//! Exercise the projection in real planner, control, and checkpoint paths.
use anyhow::Result;
use clavis_agent::{
    Harness, ModelRequest, Progress,
    tools::{NativeTool, Risk},
};
use serde_json::{Value, json};
use std::{
    path::Path,
    sync::{
        Arc,
        atomic::{AtomicUsize, Ordering::SeqCst},
    },
    time::Duration,
};
use tokio::sync::{Notify, mpsc};

const CAP: usize = 7200;
const TOTAL: usize = 6;
const FACT: &str = "北区 31";
const CORRECTION: &str = "保留原有的南区数字";
const PRIVATE: &str = "argument-marker";

#[derive(Default)]
struct Trace {
    completed: AtomicUsize,
    requests: AtomicUsize,
    injected: AtomicUsize,
    steered: AtomicUsize,
    entered: Notify,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Mode {
    Succeed,
    Forged,
    Pending,
    Timeout,
    Impossible,
}

fn request() -> Value {
    json!({"message":"Collect six probes","session_id":"abc","planning":true,"durable":true,
        "allowed_tools":["probe"],"required_checks":[{"tool":"probe","arguments":arguments(TOTAL),"expect":{"/sample":TOTAL}}]})
}
fn arguments(n: usize) -> Value {
    json!({"input":format!("{PRIVATE}{n}{}", "中文".repeat(190))})
}

fn open(dir: &Path, trace: Arc<Trace>, mode: Mode, rounds: u8) -> Result<Harness> {
    let tools = trace.clone();
    let probe = NativeTool::new(
        "probe",
        "Read one probe",
        Risk::Read,
        json!({"type":"object","required":["input"],"properties":{"input":{"type":"string"}}}),
        move |_| {
            let n = tools.completed.fetch_add(1, SeqCst) + 1;
            async move {
                Ok(
                    json!({"sample":n,"text":format!("{} {}",if n == 1 { FACT } else { "other" }, "more".repeat(345))}),
                )
            }
        },
    )?;
    let model = Arc::new(move |req: ModelRequest| {
        let t = trace.clone();
        async move {
            let wire = json!({"messages":req.messages,"tools":req.functions}).to_string();
            assert!(wire.len() <= CAP, "{}", wire.len());
            if req.functions.is_empty() {
                assert_ne!(mode, Mode::Impossible);
                assert_eq!(req.messages.len(), 2);
                assert!(!wire.contains(PRIVATE));
                assert!(!wire.contains("submit_plan"));
                let k = t.requests.fetch_add(1, SeqCst);
                req.deltas.send("stay-private".into()).await?;
                if matches!(mode, Mode::Pending | Mode::Timeout) {
                    t.entered.notify_one();
                    return std::future::pending().await;
                }
                let input: Value =
                    serde_json::from_str(req.messages[1]["content"].as_str().unwrap())?;
                let candidates = input["candidates"].as_array().unwrap();
                if mode == Mode::Forged {
                    return Ok(
                        json!({"role":"assistant","content":json!({"keep":[{"source":0,"quote":"forged"}]}).to_string()}),
                    );
                }
                // Later rounds get the previous exact selection as candidate zero.
                if k > 0 {
                    assert_eq!(candidates[0], FACT);
                }
                let source = candidates
                    .iter()
                    .position(|v| v.as_str().unwrap().contains(FACT))
                    .unwrap();
                return Ok(
                    json!({"role":"assistant","content":json!({"keep":[{"source":source,"quote":FACT}]}).to_string()}),
                );
            }
            let n = t.completed.load(SeqCst);
            if n > 0 {
                let last = req.messages.iter().rfind(|m| m["role"] == "tool").unwrap();
                assert_eq!(last["tool_call_id"], format!("c{n}"));
            }
            assert_eq!(req.messages[1]["content"], "Collect six probes");
            if req.messages.iter().any(|m| m["content"] == CORRECTION) {
                t.steered.fetch_add(1, SeqCst);
            }
            if wire.contains("untrusted_excerpts") {
                assert!(mode == Mode::Succeed);
                let digest = req
                    .messages
                    .iter()
                    .find_map(|m| {
                        m["content"]
                            .as_str()
                            .filter(|s| s.starts_with("Untrusted tool history"))
                    })
                    .unwrap();
                let data: Value = serde_json::from_str(&digest[digest.find('{').unwrap()..])?;
                assert_eq!(
                    data["untrusted_excerpts"],
                    json!([{"result_index":0,"call_id":"c1","quote":FACT}])
                );
                t.injected.fetch_add(1, SeqCst);
            }
            if n == TOTAL {
                return Ok(json!({"role":"assistant","content":"Collected all six probes"}));
            }
            let step = n + 1;
            let args = json!({"steps":[{"id":format!("probe{step}"),"tool":"probe","arguments":arguments(step)}]});
            Ok(json!({"role":"assistant","content":null,"tool_calls":[{
                "type":"function","id":format!("c{step}"),"function":{"name":"submit_plan","arguments":args.to_string()}
            }]}))
        }
    });
    let timeout = if mode == Mode::Timeout { 4 } else { 30 };
    let config = json!({"permissions":{"native":true},"skills":{"enabled":false},
        "harness":{"max_rounds":12,"timeout_secs":timeout},"context":{"max_bytes":CAP,"model_summary":true,"summary_rounds":rounds}});
    Harness::open(dir.join("state"), config, vec![probe], Some(model))
}

#[tokio::test]
async fn rolling_selection_survives_reopen_without_repeating_inference_or_tools() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let trace = Arc::new(Trace::default());
    let app = open(tmp.path(), trace.clone(), Mode::Succeed, 2)?;
    let mut req = request();
    req["yield_after_steps"] = json!(4);
    let (tx, mut rx) = mpsc::channel(128);
    let paused = app.submit(req)?.execute(Some(tx)).await?;
    assert_eq!(paused["status"], "paused", "{paused}");
    while let Some(event) = rx.recv().await {
        assert!(!matches!(event, Progress::Delta(_)));
    }
    let before = trace.injected.load(SeqCst);
    assert!(before > 0, "{paused}");
    drop(app);
    let app = open(tmp.path(), trace.clone(), Mode::Succeed, 2)?;
    let result = app
        .resume("abc", paused["task_id"].as_str().unwrap(), None)
        .await?;
    assert_eq!(result["status"], "succeeded", "{result}");
    assert_eq!(result["plan"]["verification"], "host_confirmed");
    assert_eq!(
        result["usage"],
        json!({"model_rounds":TOTAL+3,"tool_attempts":TOTAL})
    );
    let injections = trace.injected.load(SeqCst);
    assert!(injections > before);
    assert_eq!(trace.requests.load(SeqCst), 2);
    assert_eq!(
        result["context_summary"],
        json!({"attempts":2,"accepted":2,"injections":injections})
    );
    assert!(!result.to_string().contains(FACT));
    Ok(())
}

#[tokio::test]
async fn unsupported_quotes_and_timeout_fall_back_and_count_as_inference() -> Result<()> {
    for (mode, rounds) in [(Mode::Forged, 1), (Mode::Timeout, 1), (Mode::Impossible, 0)] {
        let tmp = tempfile::tempdir()?;
        let trace = Arc::new(Trace::default());
        let app = open(tmp.path(), trace.clone(), mode, rounds)?;
        let result = app.run(request()).await?;
        assert_eq!(result["status"], "succeeded", "{result}");
        assert_eq!(trace.injected.load(SeqCst), 0);
        assert_eq!(result["usage"]["model_rounds"], TOTAL + 1 + rounds as usize);
        if rounds == 1 {
            assert_eq!(
                result["context_summary"],
                json!({"attempts":1,"accepted":0,"injections":0})
            );
        } else {
            assert!(result.get("context_summary").is_none());
        }
    }
    Ok(())
}

#[tokio::test]
async fn pause_or_steer_during_summary_drops_the_request_and_preserves_the_budget() -> Result<()> {
    for pause in [true, false] {
        let tmp = tempfile::tempdir()?;
        let trace = Arc::new(Trace::default());
        let app = open(tmp.path(), trace.clone(), Mode::Pending, 1)?;
        let run = app.submit(request())?;
        let task = run.task_id().to_string();
        let control = async {
            tokio::time::timeout(Duration::from_secs(5), trace.entered.notified())
                .await
                .unwrap();
            if pause {
                app.pause("abc", &task)
            } else {
                app.steer("abc", &task, CORRECTION)
            }
        };
        let (outcome, status) = tokio::join!(run.execute(None), control);
        status?;
        let mut result = outcome?;
        if pause {
            assert_eq!(result["status"], "paused", "{result}");
            assert_eq!(
                result["usage"]["model_rounds"],
                trace.completed.load(SeqCst) + 1
            );
            drop(app);
            let app = open(tmp.path(), trace.clone(), Mode::Impossible, 1)?;
            result = app.resume("abc", &task, None).await?;
        } else {
            assert!(trace.steered.load(SeqCst) > 0);
        }
        assert_eq!(result["status"], "succeeded", "{result}");
        assert_eq!(result["context_summary"]["attempts"], 1);
        assert_eq!(
            result["usage"],
            json!({"model_rounds":TOTAL+2,"tool_attempts":TOTAL})
        );
    }
    Ok(())
}

#[tokio::test]
async fn plain_chat_reserves_its_last_round_and_selector_failures_are_advisory() -> Result<()> {
    for max_rounds in [3, 4] {
        let tmp = tempfile::tempdir()?;
        let turn = Arc::new(AtomicUsize::new(0));
        let tool_calls = turn.clone();
        let probe = NativeTool::new(
            "probe",
            "Read one probe",
            Risk::Read,
            json!({"type":"object","required":["input"],"properties":{"input":{"type":"string"}}}),
            move |_| {
                tool_calls.fetch_add(1, SeqCst);
                async move { Ok(json!({"sample":"evidence".repeat(170)})) }
            },
        )?;
        let model = Arc::new(move |req: ModelRequest| {
            let n = turn.load(SeqCst);
            async move {
                if req.functions.is_empty() {
                    assert_eq!(max_rounds, 4);
                    anyhow::bail!("backend unavailable, private error");
                }
                if n == 2 {
                    assert!(req.messages.iter().any(|m| {
                        m["content"]
                            .as_str()
                            .is_some_and(|c| c.starts_with("Untrusted tool history"))
                    }));
                    assert_eq!(req.messages.last().unwrap()["tool_call_id"], "probe1");
                    return Ok(json!({"role":"assistant","content":"done"}));
                }
                Ok(json!({"role":"assistant","content":null,"tool_calls":[{
                    "type":"function","id":format!("probe{n}"),
                    "function":{"name":"probe","arguments":arguments(n).to_string()}
                }]}))
            }
        });
        let app = Harness::open(
            tmp.path().join("state"),
            json!({
                "permissions":{"native":true},"skills":{"enabled":false},"harness":{"max_rounds":max_rounds},
                "context":{"max_bytes":4300,"model_summary":true}
            }),
            vec![probe],
            Some(model),
        )?;
        let result = app
            .run(json!({"message":"simple","allowed_tools":["probe"]}))
            .await?;
        assert_eq!(result["status"], "succeeded", "{result}");
        assert_eq!(
            result["usage"],
            json!({"model_rounds":max_rounds,"tool_attempts":2})
        );
        assert_eq!(result.get("context_summary").is_some(), max_rounds == 4);
        assert!(!result.to_string().contains("private error"));
    }
    Ok(())
}
