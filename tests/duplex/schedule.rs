use super::*;
const JOBS: &str = "/v1/harness/schedule";
async fn fixture(voice: Value) -> Fixture {
    let mut f = Fixture::start().await;
    let path = f.dir.path().join("test.json");
    let mut cfg: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    cfg["scheduler"] = json!({"enabled":true,"parallel":1});
    cfg["recovery"] = json!({"auto_resume":true});
    cfg["voice"] = voice;
    fs::write(path, cfg.to_string()).unwrap();
    f.restart().await;
    f
}
async fn status(f: &Fixture, job: &Value, expected: &str) -> Value {
    let path = format!("/v1/harness/tasks/{}", job["task_id"].as_str().unwrap());
    for _ in 0..120 {
        let v = f.get(&path).await;
        if v["task"]["status"] == expected {
            return v;
        }
        sleep(Duration::from_millis(60)).await;
    }
    panic!("expected {expected}: {}", f.get(&path).await)
}
#[tokio::test]
async fn delayed_dependency_survives_restart_and_planner_review() {
    let mut f = fixture(json!({})).await;
    let a = f
        .send(
            JOBS,
            json!({"message":"列出文件","session_id":"first","schedule":{"delay_secs":2}}),
        )
        .await;
    assert_eq!(a["route"], "fast", "{a}");
    let b = f
        .send(
            JOBS,
            json!({"message":"list files","schedule":{"priority":9,"depends_on":[a["task_id"]]}}),
        )
        .await;
    assert_eq!(b["route"], "slow", "{b}");
    assert_eq!(f.get(JOBS).await["jobs"][0]["status"], "queued");
    let resume = format!(
        "/v1/harness/tasks/{}/resume",
        a["task_id"].as_str().unwrap()
    );
    assert_ne!(
        f.send(&resume, json!({"session_id":"first","background":true}))
            .await["status"],
        "accepted"
    );
    f.restart().await;
    let first = status(&f, &a, "succeeded").await;
    let second = status(&f, &b, "succeeded").await;
    assert_eq!(first["operations"].as_array().unwrap().len(), 1);
    assert_eq!(second["operations"].as_array().unwrap().len(), 1);
    assert_eq!(
        first["task"]["usage"]["model_rounds"].as_u64().unwrap() + 1,
        second["task"]["usage"]["model_rounds"]
    );
}
#[tokio::test]
async fn disabled_invalid_cancelled_and_unknown_dependencies_never_dispatch() {
    let f = Fixture::start().await;
    assert!(f.send(JOBS, json!({"message":"list files"})).await["task_id"].is_null());
    let f = fixture(json!({})).await;
    for spec in [
        json!({"priority":10}),
        json!({"depends_on":["fake"]}),
        json!({"delay_secs":-1}),
    ] {
        assert!(
            f.send(JOBS, json!({"message":"test","schedule":spec}))
                .await["task_id"]
                .is_null()
        );
    }
    assert_eq!(f.get(JOBS).await["jobs"], json!([]));
    let a = f
        .send(
            JOBS,
            json!({"message":"list files","schedule":{"delay_secs":100}}),
        )
        .await;
    assert_eq!(a["reason"], "stale_intent");
    let b = f
        .send(
            JOBS,
            json!({"message":"inspect","schedule":{"depends_on":[a["task_id"]]}}),
        )
        .await;
    let path = format!(
        "/v1/harness/tasks/{}/interrupt",
        a["task_id"].as_str().unwrap()
    );
    assert_eq!(
        f.send(&path, json!({"session_id":a["session_id"]})).await["ok"],
        true
    );
    assert_eq!(status(&f, &b, "cancelled").await["operations"], json!([]));
}
async fn read_notice(ws: &mut Socket) -> Value {
    send(ws, json!({"type":"feedback.subscribe"})).await;
    expect(ws, "feedback.subscribed").await;
    let mut samples = 0;
    loop {
        let packet = timeout(Duration::from_secs(20), ws.next())
            .await
            .unwrap()
            .unwrap()
            .unwrap();
        match packet {
            Message::Binary(b) => {
                assert!(b.len().is_multiple_of(2));
                samples += b.len() / 2;
            }
            Message::Text(raw) => {
                let v: Value = serde_json::from_str(&raw).unwrap();
                match v["type"].as_str().unwrap() {
                    "playback.started" => assert_eq!(v["rate"], 24000),
                    "playback.finished" => assert!(samples > 1000),
                    "feedback.ready" => {
                        assert!(samples > 1000);
                        return v;
                    }
                    _ => panic!("{v}"),
                }
            }
            _ => panic!("unexpected frame"),
        }
    }
}
#[tokio::test]
#[ignore = "requires pinned Sherpa-ONNX and CLAVIS_TEST_VITS_DIR"]
async fn real_vits_replays_until_correlated_ack() {
    let mut f=fixture(json!({"enabled":true,"tts":{"engine":"vits","program":env!("CARGO_BIN_EXE_clavis-asr"),"library":std::env::var("CLAVIS_TEST_PARAFORMER_LIB").unwrap(),"model_dir":std::env::var("CLAVIS_TEST_VITS_DIR").unwrap()}})).await;
    let task = f
        .send(
            JOBS,
            json!({"message":"list files","schedule":{"notify":true}}),
        )
        .await;
    status(&f, &task, "succeeded").await;
    let mut ws = live(&f).await;
    let original = read_notice(&mut ws).await;
    assert_eq!(original["task_id"], task["task_id"]);
    drop(ws);
    f.restart().await;
    let mut ws = live(&f).await;
    let again = read_notice(&mut ws).await;
    assert_eq!(original["notification_id"], again["notification_id"]);
    expect(&mut ws, "turn.done").await;
    send(
        &mut ws,
        json!({"type":"feedback.ack","task_id":"wrong","notification_id":again["notification_id"]}),
    )
    .await;
    expect(&mut ws, "error").await;
    send(&mut ws,json!({"type":"feedback.ack","task_id":task["task_id"],"notification_id":again["notification_id"]})).await;
    expect(&mut ws, "feedback.acknowledged").await;
    assert!(
        timeout(Duration::from_millis(1100), ws.next())
            .await
            .is_err()
    );
}

#[tokio::test]
async fn final_local_speech_can_schedule_only_with_host_scope() {
    let model = super::paraformer::model();
    let program = model.path().join("sherpa-onnx-offline");
    fs::write(
        &program,
        "#!/bin/sh\necho '{\"text\":\"后台执行列出文件\"}'\n",
    )
    .unwrap();
    let mut f=fixture(json!({"enabled":true,"vad_threshold":50,"vad_silence_ms":150,"transcriber":"paraformer","paraformer":{"program":program,"model_dir":model.path()}})).await;
    let start = json!({"type":"audio.start","source":"pcm","transcriber":"paraformer","schedule_voice":true});
    let mut ws = live(&f).await;
    send(&mut ws, start.clone()).await;
    expect(&mut ws, "error").await;
    drop(ws);
    let path = f.dir.path().join("test.json");
    let mut cfg: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    cfg["scheduler"]["voice_tools"] = json!(["list_files"]);
    fs::write(path, cfg.to_string()).unwrap();
    f.restart().await;
    let mut ws = live(&f).await;
    send(&mut ws, start).await;
    expect(&mut ws, "audio.started").await;
    for packet in [vec![25; 16000], vec![0; 12000]] {
        ws.send(Message::Binary(packet.into())).await.unwrap();
    }
    let scheduled = through(&mut ws, "task.scheduled").await.pop().unwrap();
    assert_eq!(scheduled["route"], "fast");
    drop(ws);
    let result = status(&f, &scheduled, "succeeded").await;
    assert_eq!(result["operations"].as_array().unwrap().len(), 1);
}

async fn worktree(f: &Fixture) -> Socket {
    let mut req = format!("ws://127.0.0.1:{}/v1/harness/worktree", f.port)
        .into_client_request()
        .unwrap();
    req.headers_mut()
        .insert("x-clavis-token", f.key.parse().unwrap());
    connect_async(req).await.unwrap().0
}

#[tokio::test]
async fn repository_leases_share_capacity_and_do_not_survive_disconnect_or_restart() {
    let mut f = fixture(json!({})).await;
    let mut first = worktree(&f).await;
    let mut running = receive(&mut first).await;
    if running["status"] == "queued" {
        running = receive(&mut first).await;
    }
    assert_eq!(running["status"], "running");
    let mut next = worktree(&f).await;
    let queued = receive(&mut next).await;
    assert_eq!(queued["status"], "queued");
    let job = f
        .send(
            JOBS,
            json!({"message":"列出文件","schedule":{"priority":9}}),
        )
        .await;
    sleep(Duration::from_millis(1150)).await;
    let list = f.get(JOBS).await;
    let jobs = list["jobs"].as_array().unwrap();
    assert_eq!(jobs.len(), 3);
    assert_eq!(jobs.iter().filter(|j| j["status"] == "queued").count(), 2);
    let cancel = format!(
        "/v1/harness/tasks/{}/interrupt",
        running["task_id"].as_str().unwrap()
    );
    assert_eq!(
        f.send(&cancel, json!({"session_id":running["session_id"]}))
            .await["ok"],
        true
    );
    assert_eq!(receive(&mut first).await["status"], "cancelling");
    sleep(Duration::from_millis(1150)).await;
    let list = f.get(JOBS).await;
    assert_eq!(
        list["jobs"]
            .as_array()
            .unwrap()
            .iter()
            .filter(|j| j["status"] == "queued")
            .count(),
        2
    );
    first.send(Message::Text("cancelled".into())).await.unwrap();
    assert_eq!(receive(&mut first).await["status"], "cancelled");
    status(&f, &job, "succeeded").await;
    assert_eq!(receive(&mut next).await["status"], "running");
    drop(next);
    status(&f, &queued, "interrupted").await;
    let mut live = worktree(&f).await;
    let live_id = receive(&mut live).await;
    status(&f, &live_id, "running").await;
    let mut waiting = worktree(&f).await;
    let waiting_id = receive(&mut waiting).await;
    assert_eq!(waiting_id["status"], "queued");
    f.restart().await;
    for job in [live_id, waiting_id] {
        status(&f, &job, "interrupted").await;
    }
}
