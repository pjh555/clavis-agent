//! Authenticated realtime controls, with the model's requests independently observed.
use super::*;

fn gated(c: &mut Value) {
    c["voice"]["wake_word_enabled"] = json!(true);
    c["voice"]["wake_word"] = json!("小羽");
    c["realtime"]["require_wake_word"] = json!(true);
    c["realtime"]["mandarin"] = json!(true);
}

async fn detect(ws: &mut Socket, draft: bool) -> Value {
    send(
        ws,
        json!({"type":"speech.start","discussion_only":true,"preview":!draft,
        "speculative_reply":draft,"require_wake_word":false}),
    )
    .await;
    expect(ws, "speech.detected").await["utterance"].clone()
}

async fn finish(ws: &mut Socket, seq: &Value, text: &str) {
    send(
        ws,
        json!({"type":"speech.final","utterance":seq,"text":text}),
    )
    .await;
}

fn last(request: &Value) -> &Value {
    &request["messages"].as_array().unwrap().last().unwrap()["content"]
}

#[tokio::test]
async fn wake_gates_partial_inference_and_never_falls_back_to_a_previous_wake() {
    let (f, mut ws, mut seen) = configured_preview_server(true, gated).await;
    for (draft, final_text) in [(true, "同事，停止"), (false, "小 羽！")] {
        let seq = detect(&mut ws, draft).await;
        send(
            &mut ws,
            json!({"type":"speech.partial","utterance":seq,"text":"小 羽，请 打 开 密 码 本"}),
        )
        .await;
        // A plausible wake in a provisional result may later be withdrawn.
        assert!(
            timeout(Duration::from_millis(350), seen.recv())
                .await
                .is_err()
        );
        finish(&mut ws, &seq, final_text).await;
        let ignored = expect(&mut ws, "speech.ignored").await;
        assert!(ignored.get("text").is_none());
        finish(&mut ws, &seq, "小羽，迟到的内容").await;
        expect(&mut ws, "error").await;
    }
    assert_eq!(f.get("/v1/aif/tasks").await["tasks"], json!([]));
    let seq = detect(&mut ws, true).await;
    finish(&mut ws, &seq, "小 羽， 请 不 要 停 止，解 释 Rust crate").await;
    assert_eq!(expect(&mut ws, "speech.started").await["utterance"], seq);
    let clean = "请不要停止，解释 Rust crate";
    assert_eq!(expect(&mut ws, "speech.final").await["text"], clean);
    through(&mut ws, "turn.done").await;
    assert_eq!(last(&seen.try_recv().unwrap()), clean);
    let seq = detect(&mut ws, false).await;
    finish(&mut ws, &seq, "再 试 一 次").await;
    expect(&mut ws, "speech.ignored").await;
    assert!(seen.try_recv().is_err());
}

#[tokio::test]
async fn only_directed_speech_interrupts_an_active_turn() {
    let (_f, mut ws, mut seen) = configured_preview_server(true, gated).await;
    for directed in [false, true] {
        send(
            &mut ws,
            json!({"type":"text","text":"draft slow","discussion_only":true}),
        )
        .await;
        expect(&mut ws, "turn.started").await;
        assert_eq!(
            last(
                &timeout(Duration::from_secs(3), seen.recv())
                    .await
                    .unwrap()
                    .unwrap()
            ),
            "draft slow"
        );
        let seq = detect(&mut ws, true).await;
        if directed {
            finish(&mut ws, &seq, "小 羽，请 停 一 下！").await;
            expect(&mut ws, "turn.cancelled").await;
            expect(&mut ws, "speech.started").await;
            assert_eq!(expect(&mut ws, "speech.final").await["text"], "请停一下！");
            expect(&mut ws, "stopped").await;
        } else {
            finish(&mut ws, &seq, "停止！").await;
            expect(&mut ws, "speech.ignored").await;
            let events = through(&mut ws, "turn.done").await;
            assert!(
                events
                    .iter()
                    .any(|e| e["type"] == "response.done" && e["status"] == "succeeded")
            );
        }
        assert!(seen.try_recv().is_err());
    }
}

#[tokio::test]
async fn compact_draft_still_requires_byte_exact_final_and_tools_keep_original_spaces() {
    let (_f, mut ws, mut seen) =
        configured_preview_server(true, |c| c["realtime"]["mandarin"] = json!(true)).await;
    for final_text in ["查 文 档", "查文档"] {
        send(
            &mut ws,
            json!({"type":"speech.start","discussion_only":true,"speculative_reply":true}),
        )
        .await;
        let seq = expect(&mut ws, "speech.started").await["utterance"].clone();
        let packet = partial(&mut ws, &seq, "查 文 档").await;
        assert_eq!(packet["text"], "查文档");
        assert_eq!(expect(&mut ws, "speech.draft").await["status"], "ready");
        assert_eq!(last(&seen.try_recv().unwrap()), "查文档");
        finish(&mut ws, &seq, final_text).await;
        assert_eq!(expect(&mut ws, "speech.final").await["text"], "查文档");
        through(&mut ws, "turn.done").await;
        if final_text == "查文档" {
            assert_eq!(last(&seen.try_recv().unwrap()), "查文档");
        }
        assert!(seen.try_recv().is_err());
    }
    send(&mut ws, json!({"type":"speech.start"})).await;
    let seq = expect(&mut ws, "speech.started").await["utterance"].clone();
    finish(&mut ws, &seq, "打开 甲 乙.txt").await;
    assert_eq!(
        expect(&mut ws, "speech.final").await["text"],
        "打开 甲 乙.txt"
    );
    through(&mut ws, "turn.done").await;
}
