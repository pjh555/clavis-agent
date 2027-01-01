//! Real daemon and both WebSocket hops, deterministic local audio peer.
use super::*;
use base64::{Engine, engine::general_purpose::STANDARD};
type Peer = tokio_tungstenite::WebSocketStream<tokio::net::TcpStream>;
async fn up(peer: &mut Peer, v: Value) {
    peer.send(Message::Text(v.to_string().into()))
        .await
        .unwrap();
}
async fn next(peer: &mut Peer, kind: &str) -> Value {
    let msg = timeout(Duration::from_secs(5), peer.next())
        .await
        .unwrap()
        .unwrap()
        .unwrap();
    let v: Value = serde_json::from_str(msg.to_text().unwrap()).unwrap();
    assert_eq!(v["type"], kind, "{v}");
    v
}
async fn router(Json(b): Json<Value>) -> Json<Value> {
    let first = b["messages"][0]["content"].as_str().unwrap();
    if first.starts_with("CLAVIS_VOICE_ROUTE_V1") {
        assert!(b["tools"].as_array().is_none_or(Vec::is_empty));
        let request: Value =
            serde_json::from_str(b["messages"][1]["content"].as_str().unwrap()).unwrap();
        let words = &request["transcript"];
        if words == "slow route" {
            sleep(Duration::from_millis(550)).await;
        }
        let route = if request["running"] == true {
            "steer"
        } else {
            "delegate"
        };
        let confidence = if words == "uncertain" { 0.5 } else { 0.97 };
        let reply = json!({"route":route,"confidence":confidence});
        return Json(
            json!({"choices":[{"message":{"role":"assistant","content":reply.to_string()},"finish_reason":"stop"}]}),
        );
    }
    if b["messages"].as_array().unwrap().last().unwrap()["content"] == "check the workspace" {
        sleep(Duration::from_millis(600)).await;
    }
    model(Json(b)).await
}
async fn start(mode: &str, auto: bool) -> (Fixture, Socket, Peer) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let mut f = Fixture::start().await;
    let path = f.dir.path().join("test.json");
    let mut cfg: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    if mode == "model" {
        let http = TcpListener::bind("127.0.0.1:0").await.unwrap();
        cfg["base_url"] = json!(format!("http://{}/v1", http.local_addr().unwrap()));
        tokio::spawn(async move {
            axum::serve(
                http,
                Router::new().route("/v1/chat/completions", post(router)),
            )
            .await
            .unwrap();
        });
    }
    cfg["voice"] = json!({"enabled":true,"native":{"enabled":true,"model":"voice-test","voice":"demo","transcription_model":"local","routing":mode,"allowed_tools":["list_files"],"endpoint":format!("ws://{}/native",listener.local_addr().unwrap())}});
    fs::write(&path, cfg.to_string()).unwrap();
    f.restart().await;
    let mut socket = live(&f).await;
    send(
        &mut socket,
        json!({"type":"native.start","auto_route":auto}),
    )
    .await;
    let (tcp, _) = timeout(Duration::from_secs(5), listener.accept())
        .await
        .unwrap()
        .unwrap();
    let mut peer = tokio_tungstenite::accept_async(tcp).await.unwrap();
    let config = next(&mut peer, "session.update").await;
    assert_eq!(config["session"]["audio"]["input"]["format"]["rate"], 24000);
    assert_eq!(
        config["session"]["audio"]["input"]["turn_detection"],
        json!({"type":"semantic_vad","eagerness":"auto","create_response":false,"interrupt_response":false})
    );
    assert_eq!(config["session"]["tools"], json!([]));
    up(&mut peer, json!({"type":"session.created"})).await;
    up(
        &mut peer,
        json!({"type":"session.updated","session":config["session"]}),
    )
    .await;
    assert_eq!(
        expect(&mut socket, "native.started").await["routing"],
        if auto { mode } else { "off" }
    );
    (f, socket, peer)
}
async fn words(peer: &mut Peer, key: &str, body: &str) {
    up(
        peer,
        json!({"type":"input_audio_buffer.speech_started","item_id":key}),
    )
    .await;
    up(peer,json!({"type":"conversation.item.input_audio_transcription.completed","item_id":key,"transcript":body})).await;
}
async fn audio(peer: &mut Peer, response: &str, track: &str, byte: u8) {
    up(peer,json!({"type":"response.output_audio.delta","response_id":response,"item_id":track,"delta":STANDARD.encode([byte;960])})).await;
}
async fn reply(peer: &mut Peer, creation: &Value, rid: &str) {
    up(peer,json!({"type":"response.created","response":{"id":rid,"metadata":creation["response"]["metadata"]}})).await;
}
async fn pcm(ws: &mut Socket, byte: u8) {
    let frame = timeout(Duration::from_secs(4), ws.next())
        .await
        .unwrap()
        .unwrap()
        .unwrap();
    assert!(matches!(frame,Message::Binary(b) if b.as_ref()==[byte;960]));
}
#[tokio::test]
async fn direct_audio_overlaps_input_backchannel_and_sample_accurate_interruption() {
    let (_f, mut ws, mut peer) = start("rules", false).await;
    words(&mut peer, "u1", "你好").await;
    let first = next(&mut peer, "response.create").await;
    reply(&mut peer, &first, "r1").await;
    audio(&mut peer, "r1", "a1", 7).await;
    through(&mut ws, "playback.started").await;
    pcm(&mut ws, 7).await;
    send(
        &mut ws,
        json!({"type":"native.played","item_id":"a1","samples":240}),
    )
    .await;
    ws.send(Message::Binary(vec![8; 960].into())).await.unwrap();
    assert_eq!(
        next(&mut peer, "input_audio_buffer.append").await["audio"],
        STANDARD.encode([8; 960])
    );
    words(&mut peer, "u2", "嗯嗯").await;
    assert_eq!(
        through(&mut ws, "native.route").await.last().unwrap()["route"],
        "continue"
    );
    assert_eq!(
        next(&mut peer, "conversation.item.delete").await["item_id"],
        "u2"
    );
    audio(&mut peer, "r1", "a1", 9).await;
    pcm(&mut ws, 9).await;
    words(&mut peer, "u3", "换一个话题").await;
    through(&mut ws, "playback.stopped").await;
    assert_eq!(
        next(&mut peer, "response.cancel").await["response_id"],
        "r1"
    );
    let trim = next(&mut peer, "conversation.item.truncate").await;
    assert_eq!(trim["audio_end_ms"], 10);
    assert_eq!(trim["item_id"], "a1");
    let second = next(&mut peer, "response.create").await;
    audio(&mut peer, "r1", "a1", 1).await;
    reply(&mut peer, &second, "r2").await;
    audio(&mut peer, "r2", "a2", 2).await;
    assert_eq!(expect(&mut ws, "playback.started").await["item_id"], "a2");
    pcm(&mut ws, 2).await;
    words(&mut peer, "u4", "停止播报").await;
    assert_eq!(
        through(&mut ws, "playback.stopped").await.last().unwrap()["reason"],
        "voice"
    );
    send(&mut ws, json!({"type":"native.stop"})).await;
    expect(&mut ws, "native.stopped").await;
    send(&mut ws, json!({"type":"ping"})).await;
    expect(&mut ws, "pong").await;
}

#[tokio::test]
async fn automatic_delegation_runs_a_scoped_verified_plan_once() {
    let (_f, mut ws, mut peer) = start("rules", true).await;
    up(
        &mut peer,
        json!({"type":"input_audio_buffer.speech_started","item_id":"old"}),
    )
    .await;
    up(&mut peer,json!({"type":"conversation.item.input_audio_transcription.delta","item_id":"old","delta":"后台执行删除"})).await;
    words(&mut peer, "a", "后台执行列出文件").await;
    words(&mut peer, "a", "后台执行重复").await;
    up(&mut peer,json!({"type":"conversation.item.input_audio_transcription.completed","item_id":"old","transcript":"取消后台任务"})).await;
    assert_eq!(
        next(&mut peer, "conversation.item.delete").await["item_id"],
        "a"
    );
    let events = through(&mut ws, "task.done").await;
    assert_eq!(
        events
            .iter()
            .filter(|v| v["type"] == "task.delegated")
            .count(),
        1
    );
    assert!(
        events
            .iter()
            .any(|v| v["event"]["type"] == "response.done" && v["event"]["status"] == "succeeded"),
        "{events:?}"
    );
    assert!(!events.iter().any(|v| v["type"] == "task.stopped"));
}
#[tokio::test]
async fn routing_needs_both_switches_and_cannot_be_granted_by_audio() {
    let (_f, mut ws, mut peer) = start("rules", false).await;
    words(&mut peer, "one", "后台执行列出文件").await;
    assert_eq!(
        through(&mut ws, "native.route").await.last().unwrap()["route"],
        "chat"
    );
    next(&mut peer, "response.create").await;
    up(
        &mut peer,
        json!({"type":"error","error":{"message":"secret-provider-value"}}),
    )
    .await;
    expect(&mut ws, "native.stopped").await;
    assert!(
        !expect(&mut ws, "error")
            .await
            .to_string()
            .contains("secret-provider-value")
    );
}

#[tokio::test]
async fn model_routes_the_original_request_and_steers_the_same_task() {
    let (_f, mut ws, mut peer) = start("model", true).await;
    words(&mut peer, "one", "check the workspace").await;
    let events = through(&mut ws, "task.delegated").await;
    let task = events.last().unwrap()["task_id"].clone();
    assert!(events.iter().any(|v| v["route"] == "delegate"));
    through(&mut ws, "task.event").await;
    words(&mut peer, "two", "include the file list").await;
    let events = through(&mut ws, "task.steered").await;
    assert!(events.iter().any(|v| v["route"] == "steer"));
    assert_eq!(events.last().unwrap()["task_id"], task);
    let events = through(&mut ws, "task.done").await;
    assert!(
        events.iter().any(|v| v["event"]["status"] == "succeeded"),
        "{events:?}"
    );
}

#[tokio::test]
async fn slow_router_never_blocks_pcm_and_is_superseded_by_newer_speech() {
    let (_f, mut ws, mut peer) = start("model", true).await;
    words(&mut peer, "one", "slow route").await;
    through(&mut ws, "native.transcript").await;
    ws.send(Message::Binary(vec![5; 960].into())).await.unwrap();
    next(&mut peer, "input_audio_buffer.append").await;
    words(&mut peer, "two", "uncertain").await;
    assert_eq!(
        next(&mut peer, "conversation.item.delete").await["item_id"],
        "one"
    );
    let events = through(&mut ws, "native.route").await;
    assert_eq!(events.last().unwrap()["route"], "chat");
    assert_eq!(events.last().unwrap()["item_id"], "two");
    next(&mut peer, "response.create").await;
    sleep(Duration::from_millis(650)).await;
    send(&mut ws, json!({"type":"ping"})).await;
    expect(&mut ws, "pong").await;
}

#[tokio::test]
async fn bad_pcm_and_malformed_provider_audio_close_only_the_native_channel() {
    let (_f, mut ws, mut peer) = start("off", false).await;
    words(&mut peer, "one", "test").await;
    let create = next(&mut peer, "response.create").await;
    reply(&mut peer, &create, "one").await;
    up(
        &mut peer,
        json!({"type":"response.audio.delta","item_id":"x","response_id":"one","delta":"!!!!"}),
    )
    .await;
    through(&mut ws, "native.stopped").await;
    expect(&mut ws, "error").await;
    send(&mut ws, json!({"type":"ping"})).await;
    expect(&mut ws, "pong").await;
    let (_other, mut ws, _peer) = start("off", false).await;
    ws.send(Message::Binary(vec![1].into())).await.unwrap();
    expect(&mut ws, "native.stopped").await;
    expect(&mut ws, "error").await;
}

#[tokio::test]
async fn explicit_background_cancel_is_pinned_and_does_not_close_audio() {
    let (_f, mut ws, mut peer) = start("model", true).await;
    words(&mut peer, "one", "check the workspace").await;
    through(&mut ws, "task.event").await;
    words(&mut peer, "two", "取消后台任务").await;
    assert_eq!(
        through(&mut ws, "task.stopped").await.last().unwrap()["cancelled"],
        true
    );
    ws.send(Message::Binary(vec![3; 960].into())).await.unwrap();
    next(&mut peer, "conversation.item.delete").await;
    next(&mut peer, "conversation.item.delete").await;
    next(&mut peer, "input_audio_buffer.append").await;
}

async fn local_peer(auto: bool) -> (Fixture, Socket, Peer) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let mut f = Fixture::start().await;
    let path = f.dir.path().join("test.json");
    let mut cfg: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    cfg["voice"] = json!({"enabled":true,"native":{"enabled":true,"protocol":"amphion_live","voice":"serena","routing":"model","feedback":"status","allowed_tools":["list_files"],"endpoint":format!("ws://{}",listener.local_addr().unwrap())}});
    fs::write(path, cfg.to_string()).unwrap();
    f.restart().await;
    let mut ws = live(&f).await;
    send(&mut ws, json!({"type":"native.start","auto_route":auto})).await;
    let (tcp, _) = timeout(Duration::from_secs(4), listener.accept())
        .await
        .unwrap()
        .unwrap();
    let mut peer = tokio_tungstenite::accept_async(tcp).await.unwrap();
    let config = next(&mut peer, "session.start").await;
    assert_eq!(config["mode"], if auto { "delegation" } else { "qa" });
    up(&mut peer,json!({"type":"session.ready","mode":config["mode"],"user_asr":true,"result_speech":true,"input_sample_rate":16000,"output_sample_rate":48000,"frame_ms":80})).await;
    expect(&mut ws, "native.started").await;
    (f, ws, peer)
}
#[tokio::test]
async fn amphion_audio_and_yield_drop_late_samples() {
    let (_f, mut ws, mut peer) = local_peer(false).await;
    up(&mut peer, json!({"type":"reply.started","frame":1})).await;
    expect(&mut ws, "playback.started").await;
    for n in [2, 958, 2880] {
        ws.send(Message::Binary(vec![3; n].into())).await.unwrap();
    }
    let msg = timeout(Duration::from_secs(4), peer.next())
        .await
        .unwrap()
        .unwrap()
        .unwrap();
    assert!(matches!(msg,Message::Binary(b) if b.as_ref()==[3;2560]));
    for n in [2, 1918] {
        peer.send(Message::Binary(vec![6; n].into())).await.unwrap();
    }
    pcm(&mut ws, 6).await;
    up(&mut peer, json!({"type":"yield","frame":3})).await;
    assert_eq!(expect(&mut ws, "playback.stopped").await["flush"], true);
    peer.send(Message::Binary(vec![9; 1920].into()))
        .await
        .unwrap();
    up(
        &mut peer,
        json!({"type":"user.text","final":true,"text":"后台执行列出文件"}),
    )
    .await;
    expect(&mut ws, "native.transcript").await;
    send(&mut ws, json!({"type":"native.stop"})).await;
    next(&mut peer, "session.end").await;
    expect(&mut ws, "native.stopped").await;
}
#[tokio::test]
async fn amphion_matches_final_only_and_notifies_after_reply() {
    let (_f, mut ws, mut peer) = local_peer(true).await;
    let words = "后台执行列出文件";
    up(&mut peer, json!({"type":"reply.started","frame":1})).await;
    expect(&mut ws, "playback.started").await;
    up(
        &mut peer,
        json!({"type":"user.text","final":true,"text":words}),
    )
    .await;
    expect(&mut ws, "native.transcript").await;
    up(
        &mut peer,
        json!({"type":"tool_call","name":"delegate","frame":2,"arguments":{"text":"invented"}}),
    )
    .await;
    expect(&mut ws, "native.route_rejected").await;
    for frame in [3, 4] {
        up(
            &mut peer,
            json!({"type":"tool_call","name":"delegate","frame":frame,"arguments":{"text":words}}),
        )
        .await;
    }
    let events = through(&mut ws, "task.done").await;
    assert_eq!(
        events
            .iter()
            .filter(|v| v["type"] == "task.delegated")
            .count(),
        1
    );
    assert!(
        timeout(Duration::from_millis(200), peer.next())
            .await
            .is_err()
    );
    up(
        &mut peer,
        json!({"type":"reply.done","reason":"eos","text":"收到"}),
    )
    .await;
    let notice = next(&mut peer, "input.text").await;
    assert_eq!(notice["role"], "tool");
    assert!(notice["text"].as_str().unwrap().starts_with("result done "));
    assert!(notice["spoken"].as_str().unwrap().contains("已完成"));
    assert_eq!(
        notice["agent_event"]["call_id"],
        events.last().unwrap()["task_id"]
    );
    assert!(
        notice["text"].as_str().unwrap().contains("已完成"),
        "{notice}"
    );
    assert!(!notice.to_string().contains(words));
    assert_eq!(
        through(&mut ws, "native.feedback").await.last().unwrap()["task_id"],
        events.last().unwrap()["task_id"]
    );
    up(&mut peer, json!({"type":"reply.started","frame":5})).await;
    expect(&mut ws, "playback.started").await;
    peer.send(Message::Binary(vec![2; 1920].into()))
        .await
        .unwrap();
    pcm(&mut ws, 2).await;
}
