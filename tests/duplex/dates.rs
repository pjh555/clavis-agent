//! Exercise the actual socket and observe every provider request.
use super::*;
fn enable(c: &mut Value) {
    c["realtime"]["mandarin"] = json!(true);
    c["realtime"]["confirm_dates"] = json!(true);
}
async fn start(ws: &mut Socket, chat: bool) -> Value {
    send(ws,json!({"type":"speech.start","discussion_only":chat,"speculative_reply":chat,"confirm_dates":false})).await;
    expect(ws, "speech.started").await["utterance"].clone()
}
async fn finish(ws: &mut Socket, id: &Value, body: &str) {
    send(
        ws,
        json!({"type":"speech.final","utterance":id,"text":body}),
    )
    .await;
}
fn last(request: &Value) -> &Value {
    &request["messages"].as_array().unwrap().last().unwrap()["content"]
}

#[tokio::test]
async fn conflicting_final_is_not_inferred_until_explicit_selection() {
    let (f, mut ws, mut seen) = configured_preview_server(true, enable).await;
    let first = start(&mut ws, true).await;
    let part = partial(&mut ws, &first, "您今天几点开会").await;
    assert!(part.get("revision").is_none());
    let next = partial(&mut ws, &first, "您明天几点开会").await;
    assert_eq!(next["date_conflict"], true);
    assert!(
        timeout(Duration::from_millis(320), seen.recv())
            .await
            .is_err()
    );
    let suspect = "您今天几点开会请帮我查一下明天上午的会议时间以后告诉我应该提前多长时间出发";
    finish(&mut ws, &first, suspect).await;
    let blocked = expect(&mut ws, "speech.date_required").await;
    assert_eq!(blocked["reason"], "conflicting_days");
    assert_eq!(blocked["text"], suspect);
    assert_eq!(blocked["choices"], json!(["今天", "明天"]));
    assert_eq!(blocked["can_select"], true);
    assert_eq!(f.get("/v1/aif/tasks").await["tasks"], json!([]));
    assert!(seen.try_recv().is_err());
    finish(&mut ws, &first, "改成明天").await;
    expect(&mut ws, "error").await;
    let second = start(&mut ws, true).await;
    finish(&mut ws, &second, "改 成 明 天。").await;
    let fixed = expect(&mut ws, "speech.final").await;
    assert_eq!(fixed["corrects"], first);
    assert_eq!(fixed["date_resolution"], "selected");
    assert_eq!(fixed["text"], suspect.replace("今天", "明天"));
    through(&mut ws, "turn.done").await;
    let request = seen.try_recv().unwrap();
    assert_eq!(*last(&request), fixed["text"]);
    assert!(request["tools"].as_array().is_none_or(Vec::is_empty));
    assert!(!request.to_string().contains(suspect));
    assert!(seen.try_recv().is_err());
    let third = start(&mut ws, true).await;
    finish(&mut ws, &third, "改成今天").await;
    expect(&mut ws, "speech.ignored").await;
    assert!(seen.try_recv().is_err());
}

#[tokio::test]
async fn tool_enabled_audio_requires_fresh_request_not_abbreviated_date() {
    let (f, mut ws, mut seen) = configured_preview_server(true, enable).await;
    for short in [true, false] {
        let first = start(&mut ws, false).await;
        partial(&mut ws, &first, "明 天 删 除").await;
        finish(&mut ws, &first, "今天删除草稿").await;
        let blocked = expect(&mut ws, "speech.date_required").await;
        assert_eq!(blocked["reason"], "partial_mismatch");
        assert_eq!(blocked["can_select"], false);
        assert!(seen.try_recv().is_err());
        let id = start(&mut ws, true).await;
        if short {
            finish(&mut ws, &id, "确认明天").await;
            expect(&mut ws, "speech.ignored").await;
            assert_eq!(f.get("/v1/aif/tasks").await["tasks"], json!([]));
        } else {
            finish(&mut ws, &id, "更正为明天上午几点开会").await;
            let fixed = expect(&mut ws, "speech.final").await;
            assert_eq!(fixed["corrects"], first);
            assert_eq!(fixed["date_resolution"], "restated");
            through(&mut ws, "turn.done").await;
            let request = seen.try_recv().unwrap();
            assert_eq!(last(&request), "明天上午几点开会");
            assert!(!request.to_string().contains("删除"));
        }
    }
    assert_eq!(f.get("/v1/aif/operations").await["operations"], json!([]));
}

#[tokio::test]
async fn stop_and_text_never_replay_held_audio() {
    let (_f, mut ws, mut seen) = configured_preview_server(true, enable).await;
    for event in ["stop", "text", "cancel"] {
        let id = start(&mut ws, true).await;
        finish(&mut ws, &id, "今天明天").await;
        expect(&mut ws, "speech.date_required").await;
        match event {
            "text" => {
                send(
                    &mut ws,
                    json!({"type":"text","text":"重来","discussion_only":true}),
                )
                .await;
                through(&mut ws, "turn.done").await;
                assert_eq!(last(&seen.try_recv().unwrap()), "重来");
            }
            "cancel" => {
                let id = start(&mut ws, true).await;
                finish(&mut ws, &id, "取消").await;
                expect(&mut ws, "speech.final").await;
                expect(&mut ws, "stopped").await;
            }
            _ => {
                send(&mut ws, json!({"type":"stop"})).await;
                expect(&mut ws, "stopped").await;
            }
        }
        let id = start(&mut ws, true).await;
        finish(&mut ws, &id, "确认明天").await;
        expect(&mut ws, "speech.ignored").await;
        assert!(seen.try_recv().is_err());
    }
}

#[tokio::test]
async fn correction_needs_an_independent_wake_and_never_exposes_ambient_dates() {
    let (_f, mut ws, mut seen) = configured_preview_server(true, |c| {
        enable(c);
        c["voice"]["wake_word_enabled"] = json!(true);
        c["voice"]["wake_word"] = json!("小羽");
        c["realtime"]["require_wake_word"] = json!(true);
    })
    .await;
    for words in ["小羽今天明天", "确认明天", "小羽确认明天"] {
        send(
            &mut ws,
            json!({"type":"speech.start","discussion_only":true}),
        )
        .await;
        let id = expect(&mut ws, "speech.detected").await["utterance"].clone();
        send(
            &mut ws,
            json!({"type":"speech.partial","utterance":id,"text":"同事，后天"}),
        )
        .await;
        finish(&mut ws, &id, words).await;
        match words {
            "小羽今天明天" => {
                expect(&mut ws, "speech.started").await;
                assert_eq!(
                    expect(&mut ws, "speech.date_required").await["choices"],
                    json!(["今天", "明天"])
                );
            }
            "确认明天" => {
                expect(&mut ws, "speech.ignored").await;
            }
            _ => {
                expect(&mut ws, "speech.started").await;
                assert_eq!(expect(&mut ws, "speech.final").await["text"], "明天明天");
                through(&mut ws, "turn.done").await;
                assert_eq!(last(&seen.try_recv().unwrap()), "明天明天");
            }
        }
        assert!(seen.try_recv().is_err());
    }
}

fn times(c: &mut Value) {
    c["realtime"]["mandarin"] = json!(true);
    c["realtime"]["confirm_times"] = json!(true);
}

#[tokio::test]
async fn clock_correction_is_the_only_turn_even_with_speculation_requested() {
    let (f, mut ws, mut seen) = configured_preview_server(true, times).await;
    send(
        &mut ws,
        json!({"type":"speech.start","discussion_only":true,
                "speculative_reply":true,"confirm_times":false}),
    )
    .await;
    let first = expect(&mut ws, "speech.started").await["utterance"].clone();
    let p = partial(&mut ws, &first, "明天 上 午 九 点 开会").await;
    assert!(p.get("revision").is_none());
    let p = partial(&mut ws, &first, "明天下午九点开会").await;
    assert_eq!(p["time_conflict"], true);
    assert!(
        timeout(Duration::from_millis(320), seen.recv())
            .await
            .is_err()
    );
    finish(&mut ws, &first, "明天下午九点开会吗").await;
    let hold = expect(&mut ws, "speech.time_required").await;
    assert_eq!(hold["reason"], "partial_mismatch");
    assert_eq!(hold["choices"], json!(["09:00", "21:00"]));
    assert_eq!(hold["can_select"], true);
    assert_eq!(f.get("/v1/aif/tasks").await["tasks"], json!([]));
    assert!(seen.try_recv().is_err());
    let second = start(&mut ws, true).await;
    finish(&mut ws, &second, "改 成 上 午 九 点。").await;
    let fixed = expect(&mut ws, "speech.final").await;
    assert_eq!(fixed["corrects"], first);
    assert_eq!(fixed["time_resolution"], "selected");
    assert_eq!(fixed["text"], "明天上午九点开会吗");
    through(&mut ws, "turn.done").await;
    let request = seen.try_recv().unwrap();
    assert_eq!(*last(&request), fixed["text"]);
    assert!(!request.to_string().contains("下午九点"));
    assert!(seen.try_recv().is_err());
}

#[tokio::test]
async fn simultaneous_day_and_clock_conflict_requires_a_complete_new_request() {
    let (f, mut ws, mut seen) = configured_preview_server(true, |c| {
        enable(c);
        times(c);
    })
    .await;
    for (chat, answer) in [
        (true, "改成明天"),
        (true, "确认上午九点"),
        (false, "更正为上午九点开会"),
        (false, "更正为明天上午九点开会吗"),
    ] {
        let first = start(&mut ws, chat).await;
        partial(&mut ws, &first, "明天上午九点删除草稿").await;
        finish(&mut ws, &first, "今天上午十点删除草稿").await;
        let hold = expect(&mut ws, "speech.time_required").await;
        assert_eq!(hold["date_conflict"], true);
        assert_eq!(hold["can_select"], false);
        assert_eq!(hold["choices"], json!(["09:00", "10:00"]));
        assert!(seen.try_recv().is_err());
        let id = start(&mut ws, true).await;
        finish(&mut ws, &id, answer).await;
        if answer.ends_with('吗') {
            let fixed = expect(&mut ws, "speech.final").await;
            assert_eq!(fixed["corrects"], first);
            assert_eq!(fixed["time_resolution"], "restated");
            through(&mut ws, "turn.done").await;
            let request = seen.try_recv().unwrap();
            assert_eq!(last(&request), "明天上午九点开会吗");
            assert!(!request.to_string().contains("删除"));
        } else {
            expect(&mut ws, "speech.ignored").await;
        }
        assert!(seen.try_recv().is_err());
    }
    assert_eq!(f.get("/v1/aif/operations").await["operations"], json!([]));
}

#[tokio::test]
async fn clock_request_does_not_survive_a_stop_or_accept_one_of_multiple_slots() {
    let (f, mut ws, mut seen) = configured_preview_server(true, times).await;
    for stop in [false, true] {
        let first = start(&mut ws, true).await;
        partial(&mut ws, &first, "明天上午九点开会").await;
        let words = if stop {
            "明天上午十点开会"
        } else {
            "明天上午九点到十点开会"
        };
        finish(&mut ws, &first, words).await;
        let hold = expect(&mut ws, "speech.time_required").await;
        assert_eq!(hold["can_select"], stop);
        if stop {
            let id = start(&mut ws, true).await;
            finish(&mut ws, &id, "取消").await;
            expect(&mut ws, "speech.final").await;
            expect(&mut ws, "stopped").await;
        } else {
            assert_eq!(hold["reason"], "multiple_times");
        }
        let id = start(&mut ws, true).await;
        finish(&mut ws, &id, "确认上午九点").await;
        assert_eq!(
            expect(&mut ws, "speech.ignored").await["reason"],
            "invalid_time_selection"
        );
    }
    assert!(seen.try_recv().is_err());
    assert_eq!(f.get("/v1/aif/tasks").await["tasks"], json!([]));
}

#[tokio::test]
async fn misrecognized_restatement_with_clock_cannot_fall_through_to_a_new_turn() {
    let (f, mut ws, mut seen) = configured_preview_server(true, times).await;
    let first = start(&mut ws, false).await;
    finish(&mut ws, &first, "明天上午九点和下午三点都有会议").await;
    let hold = expect(&mut ws, "speech.time_required").await;
    assert_eq!(hold["can_select"], false);
    let second = start(&mut ws, false).await;
    finish(&mut ws, &second, "更更位明天上午九点摊柜").await;
    assert_eq!(
        expect(&mut ws, "speech.ignored").await["reason"],
        "explicit_time_restatement_required"
    );
    assert!(seen.try_recv().is_err());
    assert_eq!(f.get("/v1/aif/tasks").await["tasks"], json!([]));
    let third = start(&mut ws, true).await;
    finish(&mut ws, &third, "重新说，明天上午九点开会吗").await;
    let fixed = expect(&mut ws, "speech.final").await;
    assert_eq!(fixed["time_resolution"], "restated");
    assert_eq!(fixed["corrects"], first);
    through(&mut ws, "turn.done").await;
    assert_eq!(last(&seen.try_recv().unwrap()), "明天上午九点开会吗");
    assert!(seen.try_recv().is_err());
}
