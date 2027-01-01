//! Time-sliced DAG execution with a real SQLite-backed daemon.
use super::{
    durable::{URI, submit, until},
    *,
};

fn sliced() -> Value {
    json!({"goal":"review","max_parallel":2,"yield_after_waves":1,"result_id":"final",
    "subagents":[
        {"id":"a","task":"root-a"},
        {"id":"b","task":"root-b"},
        {"id":"c","task":"private","depends_on":["a","b"]},
        {"id":"final","task":"merge","depends_on":["c","b"]}
    ]})
}

#[tokio::test]
async fn parallel_waves_survive_restarts_with_original_evidence_and_deadline() {
    let (mut f, calls) = fixture().await;
    let mut request = sliced();
    request["timeout_ms"] = json!(30000);
    let path = submit(&f, request).await;
    let first = until(&f, &path, |v| v["status"] == "paused").await;
    assert_eq!(first["yield_after_waves"], 1);
    assert_eq!(first["usage"]["model_rounds"], 2);
    assert_eq!(first["results"][2]["status"], "pending");
    assert!(first["results"][2]["task_id"].is_null());
    assert_eq!(f.get(URI).await["teams"][0]["status"], "paused");
    f.restart().await;
    assert_eq!(f.get(&path).await, first);
    assert_eq!(calls.lock().unwrap().len(), 2);
    let resume = format!("{path}/resume");
    assert_eq!(f.send(&resume, json!({})).await["generation"], 2);
    let second = until(&f, &path, |v| v["status"] == "paused").await;
    assert_eq!(second["results"][0], first["results"][0]);
    assert_eq!(second["results"][1], first["results"][1]);
    assert_eq!(second["results"][3]["status"], "pending");
    assert_eq!(second["usage"]["model_rounds"], 3);
    assert_eq!(f.send(&resume, json!({})).await["generation"], 3);
    let done = until(&f, &path, |v| v["status"] == "succeeded").await;
    assert_eq!(done["results"][2], second["results"][2]);
    assert_eq!(done["deadline_ms"], first["deadline_ms"]);
    assert_eq!(done["reply"], "summary");
    assert_eq!(done["usage"]["model_rounds"], 4);
    assert_eq!(
        f.send(&format!("{path}/pause"), json!({})).await["pause_requested"],
        false
    );
    assert_ne!(f.send(&resume, json!({})).await["ok"], true);
    let log = calls.lock().unwrap();
    assert_eq!(log.len(), 4);
    let inputs = handoff(&log[3]["messages"][1]);
    assert_eq!(inputs[0]["reply"], "unrelated-private");
    assert_eq!(inputs[1]["reply"], "B-result");
}

#[tokio::test]
async fn cancelling_or_expiring_a_paused_team_keeps_completed_work() {
    let (f, calls) = fixture().await;
    let path = submit(&f, sliced()).await;
    let paused = until(&f, &path, |v| v["status"] == "paused").await;
    assert_eq!(
        f.send(&format!("{path}/cancel"), json!({})).await["cancelled"],
        true
    );
    let cancelled = f.get(&path).await;
    assert_eq!(cancelled["results"][0], paused["results"][0]);
    assert_eq!(cancelled["results"][2]["status"], "cancelled");
    assert_ne!(
        f.send(&format!("{path}/resume"), json!({})).await["ok"],
        true
    );

    let mut request = sliced();
    request["timeout_ms"] = json!(650);
    let path = submit(&f, request).await;
    until(&f, &path, |v| v["status"] == "paused").await;
    until(&f, URI, |v| v["teams"][0]["status"] == "expired").await;
    assert_ne!(
        f.send(&format!("{path}/resume"), json!({})).await["ok"],
        true
    );
    let expired = f.get(&path).await;
    assert_eq!(expired["status"], "expired");
    assert_eq!(expired["results"][1]["status"], "succeeded");
    assert_eq!(expired["results"][2]["status"], "cancelled");
    assert_eq!(calls.lock().unwrap().len(), 4);
}

#[tokio::test]
async fn invalid_slice_rejected_before_model_or_tool_execution() {
    let (f, calls) = fixture().await;
    for bad in [json!(0), json!(9), json!(true), json!("1"), Value::Null] {
        let mut body = sliced();
        body["yield_after_waves"] = bad.clone();
        assert_ne!(f.send(URI, body).await["ok"], true);
        assert_ne!(
            f.send(
                &format!("{URI}/auto"),
                json!({"goal":"test","yield_after_waves":bad})
            )
            .await["ok"],
            true
        );
    }
    assert_ne!(f.send(TEAMS, sliced()).await["ok"], true);
    assert!(calls.lock().unwrap().is_empty());
    assert_eq!(f.get(URI).await["teams"], json!([]));
}

#[tokio::test]
async fn cli_requests_pause_and_daemon_recovers_the_intent_during_a_slow_call() {
    let (mut f, calls) = fixture().await;
    let path = submit(
        &f,
        json!({"goal":"review","subagents":[
            {"id":"slow","task":"once"},{"id":"last","task":"merge","depends_on":["slow"]}
        ]}),
    )
    .await;
    let before = until(&f, &path, |_| calls.lock().unwrap().len() == 1).await;
    let output = timeout(
        Duration::from_secs(4),
        tokio::process::Command::new(env!("CARGO_BIN_EXE_clavisctl"))
            .args(["team-pause", before["team_id"].as_str().unwrap()])
            .env("CLAVIS_AGENT_CONFIG", f.dir.path().join("test.json"))
            .env("CLAVIS_AGENT_STATE", f.dir.path().join("state"))
            .env("NO_PROXY", "*")
            .env("no_proxy", "*")
            .env("TOKIO_WORKER_THREADS", "2")
            .kill_on_drop(true)
            .output(),
    )
    .await
    .unwrap()
    .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let response: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(response["pause_requested"], true);
    assert_eq!(response["status"], "pausing");
    assert_ne!(
        f.send(&format!("{path}/resume"), json!({})).await["ok"],
        true
    );
    f.restart().await;
    let paused = f.get(&path).await;
    assert_eq!(paused["status"], "paused");
    assert_eq!(paused["results"][0]["status"], "interrupted");
    assert_eq!(paused["results"][1]["status"], "pending");
    assert_eq!(
        f.send(&format!("{path}/resume"), json!({})).await["generation"],
        2
    );
    let done = until(&f, &path, |v| v["status"] == "succeeded").await;
    assert_ne!(
        done["results"][0]["task_id"],
        before["results"][0]["task_id"]
    );
    assert_eq!(calls.lock().unwrap().len(), 3);
}

#[tokio::test]
async fn sdk_pause_prevents_refilling_a_free_slot_until_the_whole_batch_settles() {
    use clavis_agent::{Harness, ModelRequest};
    use tokio::sync::{mpsc, oneshot};
    let dir = tempfile::tempdir().unwrap();
    let (tx, mut rx) = mpsc::unbounded_channel();
    let model = Arc::new(move |_: ModelRequest| {
        let (finish, wait) = oneshot::channel::<()>();
        tx.send(finish).unwrap();
        async move {
            wait.await?;
            Ok(json!({"role":"assistant","content":"confirmed"}))
        }
    });
    let app = Harness::open(
        dir.path().join("state"),
        json!({"skills":{"user":false}}),
        vec![],
        Some(model),
    )
    .unwrap();
    timeout(Duration::from_secs(5), async {
        let ack = app
            .submit_team(json!({"goal":"observe","max_parallel":2,
            "subagents":[{"id":"a"},{"id":"b"},{"id":"c"}]}))
            .await
            .unwrap();
        let team = ack["team_id"].as_str().unwrap();
        let a = rx.recv().await.unwrap();
        let b = rx.recv().await.unwrap();
        assert_eq!(app.pause_team(team).unwrap()["pause_requested"], true);
        a.send(()).unwrap();
        loop {
            let report = app.team_status(team).unwrap();
            if report["results"]
                .as_array()
                .unwrap()
                .iter()
                .any(|r| r["status"] == "succeeded")
            {
                assert_eq!(report["status"], "pausing");
                assert_eq!(report["results"][2]["status"], "pending");
                break;
            }
            sleep(Duration::from_millis(5)).await;
        }
        b.send(()).unwrap();
        while app.team_status(team).unwrap()["status"] != "paused" {
            sleep(Duration::from_millis(5)).await;
        }
        assert!(rx.try_recv().is_err());
        assert_eq!(app.resume_team(team).await.unwrap()["generation"], 2);
        rx.recv().await.unwrap().send(()).unwrap();
        while app.team_status(team).unwrap()["status"] != "succeeded" {
            sleep(Duration::from_millis(5)).await;
        }
        assert_eq!(app.team_status(team).unwrap()["usage"]["model_rounds"], 3);
    })
    .await
    .unwrap();
}
