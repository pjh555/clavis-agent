//! Inspect both sides of the socket. A speculative answer is private until
//! the exact final transcript has passed normal turn admission.
use super::*;

async fn start(ws: &mut Socket) -> Value {
    send(ws, json!({"type":"speech.start","discussion_only":true,"speculative_reply":true,"output":"client"})).await;
    expect(ws, "speech.started").await["utterance"].clone()
}

async fn done(ws: &mut Socket, seq: &Value, words: &str) -> Vec<Value> {
    send(ws, json!({"type":"speech.final","utterance":seq,"text":words,"allowed_tools":["write_file"],"discussion_only":false})).await;
    expect(ws, "speech.final").await;
    through(ws, "turn.done").await
}

fn answer(events: &[Value]) -> &str {
    let response = events
        .iter()
        .find(|e| e["type"] == "response.done")
        .unwrap();
    assert_eq!(response["status"], "succeeded", "{response}");
    response["text"].as_str().unwrap()
}

#[tokio::test]
async fn exact_final_uses_one_call_and_records_only_the_confirmed_turn() {
    let (f, mut ws, mut seen) = preview_server(true).await;
    let seq = start(&mut ws).await;
    let part = partial(&mut ws, &seq, "draft question").await;
    let notice = expect(&mut ws, "speech.draft").await;
    assert_eq!(notice["status"], "ready", "{notice}");
    assert_eq!(notice["revision"], part["revision"]);
    assert!(!notice.to_string().contains("answer"));
    let request = seen.try_recv().unwrap();
    assert!(request["tools"].is_null() || request["tools"] == json!([]));
    assert_eq!(request["messages"][1]["content"], "draft question");
    assert_eq!(f.get("/v1/aif/tasks").await["tasks"], json!([]));
    assert_eq!(f.get("/v1/aif/operations").await["operations"], json!([]));
    let events = done(&mut ws, &seq, "draft question").await;
    assert_eq!(answer(&events), "answer to draft question, context 2");
    assert!(
        events
            .iter()
            .any(|e| e["type"] == "playback.started" && e["text"] == answer(&events))
    );
    assert!(seen.try_recv().is_err());
    assert_eq!(
        f.get("/v1/aif/tasks").await["tasks"]
            .as_array()
            .unwrap()
            .len(),
        1
    );
    let seq = start(&mut ws).await;
    partial(&mut ws, &seq, "draft followup").await;
    expect(&mut ws, "speech.draft").await;
    let next = seen.try_recv().unwrap();
    assert_eq!(next["messages"][2]["content"], answer(&events));
    let events = done(&mut ws, &seq, "draft followup").await;
    assert_eq!(answer(&events), "answer to draft followup, context 4");
    assert!(seen.try_recv().is_err());
}

#[tokio::test]
async fn even_whitespace_changes_drop_the_reply_and_history_is_rechecked() {
    let (f, mut ws, mut seen) = preview_server(true).await;
    let seq = start(&mut ws).await;
    let ack = partial(&mut ws, &seq, "draft one ").await;
    expect(&mut ws, "speech.draft").await;
    seen.try_recv().unwrap();
    let _ = done(&mut ws, &seq, "draft one").await;
    seen.try_recv()
        .expect("trim-equivalent but distinct transcript must re-sample");
    let seq = start(&mut ws).await;
    partial(&mut ws, &seq, "draft two").await;
    expect(&mut ws, "speech.draft").await;
    seen.try_recv().unwrap();
    let r=f.send("/v1/chat",json!({"message":"intervening authenticated input","session_id":ack["session_id"],"discussion_only":true})).await;
    assert_eq!(r["status"], "succeeded", "{r}");
    seen.try_recv().unwrap();
    let events = done(&mut ws, &seq, "draft two").await;
    assert_eq!(answer(&events), "answer to draft two, context 6");
    let next = seen.try_recv().unwrap();
    assert!(
        next["messages"]
            .to_string()
            .contains("intervening authenticated input")
    );
}

#[tokio::test]
async fn speculative_mode_needs_both_opt_ins_and_no_attachments_or_actions() {
    for enabled in [false, true] {
        let (_f, mut ws, mut seen) = preview_server(enabled).await;
        for mut invalid in [
            json!({}),
            json!({"discussion_only":true,"planning":true}),
            json!({"discussion_only":true,"required_commands":["check"]}),
            json!({"discussion_only":true,"attachments":["a"]}),
            json!({"discussion_only":true,"context_topics":["private"]}),
            json!({"discussion_only":true,"preview":true}),
        ] {
            invalid["type"] = json!("speech.start");
            invalid["speculative_reply"] = json!(true);
            send(&mut ws, invalid).await;
            expect(&mut ws, "error").await;
        }
        send(
            &mut ws,
            json!({"type":"speech.start","discussion_only":true,"speculative_reply":!enabled}),
        )
        .await;
        let seq = expect(&mut ws, "speech.started").await["utterance"].clone();
        let part = partial(&mut ws, &seq, "draft private").await;
        assert!(part["revision"].is_null());
        let packets = done(&mut ws, &seq, "draft real").await;
        assert_eq!(answer(&packets), "answer to draft real, context 2");
        assert_eq!(
            seen.try_recv().unwrap()["messages"][1]["content"],
            "draft real"
        );
        assert!(seen.try_recv().is_err());
    }
}

#[tokio::test]
async fn replacement_and_stop_discard_in_flight_and_ready_answers() {
    let (f, mut ws, mut seen) = preview_server(true).await;
    let seq = start(&mut ws).await;
    partial(&mut ws, &seq, "draft slow").await;
    timeout(Duration::from_secs(2), seen.recv())
        .await
        .unwrap()
        .unwrap();
    send(&mut ws, json!({"type":"ping"})).await;
    expect(&mut ws, "pong").await;
    let changed = partial(&mut ws, &seq, "draft corrected").await;
    let ready = expect(&mut ws, "speech.draft").await;
    assert_eq!(ready["revision"], changed["revision"]);
    assert_eq!(ready["status"], "ready");
    seen.try_recv().unwrap();
    send(&mut ws, json!({"type":"stop"})).await;
    expect(&mut ws, "stopped").await;
    send(
        &mut ws,
        json!({"type":"speech.final","utterance":seq,"text":"draft corrected"}),
    )
    .await;
    expect(&mut ws, "error").await;
    assert_eq!(f.get("/v1/aif/tasks").await["tasks"], json!([]));
    let seq = start(&mut ws).await;
    let events = done(&mut ws, &seq, "draft corrected").await;
    assert_eq!(answer(&events), "answer to draft corrected, context 2");
    seen.try_recv()
        .expect("new utterance requires a new sample");
    sleep(Duration::from_millis(620)).await;
    send(&mut ws, json!({"type":"ping"})).await;
    expect(&mut ws, "pong").await;
}

#[tokio::test]
async fn tool_predictions_are_never_promoted_and_stops_do_not_create_turns() {
    let (f, mut ws, mut seen) = preview_server(true).await;
    let seq = start(&mut ws).await;
    partial(&mut ws, &seq, "draft invalid").await;
    let rejected = expect(&mut ws, "speech.draft").await;
    assert_eq!(rejected["status"], "unavailable", "{rejected}");
    assert!(!rejected.to_string().contains("forbidden"));
    seen.try_recv().unwrap();
    let stopped = partial(&mut ws, &seq, "停止").await;
    assert!(stopped["revision"].is_null());
    send(
        &mut ws,
        json!({"type":"speech.final","utterance":seq,"text":"停止"}),
    )
    .await;
    expect(&mut ws, "speech.final").await;
    expect(&mut ws, "stopped").await;
    assert!(seen.try_recv().is_err());
    assert_eq!(f.get("/v1/aif/tasks").await["tasks"], json!([]));
    assert_eq!(f.get("/v1/aif/operations").await["operations"], json!([]));
    assert_eq!(f.get("/v1/aif/approvals").await["approvals"], json!([]));
}

/// Manual timing probe. The assertion is on request count, not wall-clock
/// latency, so busy CI hosts do not need to meet a latency target.
#[tokio::test]
async fn matching_slow_reply_is_computed_before_final() {
    use std::time::Instant;
    let (_f, mut ws, mut seen) = preview_server(true).await;
    let seq = start(&mut ws).await;
    let begin = Instant::now();
    let baseline = done(&mut ws, &seq, "draft slow").await;
    let cold = begin.elapsed();
    assert_eq!(answer(&baseline), "answer to draft slow, context 2");
    seen.try_recv().unwrap();
    let seq = start(&mut ws).await;
    let lead = Instant::now();
    partial(&mut ws, &seq, "draft slow").await;
    let notice = expect(&mut ws, "speech.draft").await;
    assert_eq!(notice["status"], "ready");
    let precomputed = lead.elapsed();
    seen.try_recv().unwrap();
    let begin = Instant::now();
    let promoted = done(&mut ws, &seq, "draft slow").await;
    let hot = begin.elapsed();
    assert_eq!(answer(&promoted), "answer to draft slow, context 4");
    assert!(seen.try_recv().is_err());
    eprintln!(
        "speech.final to turn.done (600 ms loopback model): ordinary {cold:?}, precomputed {hot:?}, advance preparation {precomputed:?}"
    );
}
