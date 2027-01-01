//! The daemon is stopped with SIGKILL, retaining its real state directory.
use super::{
    durable::{URI, submit, until},
    *,
};

fn chain(delay: u64, budget: u8) -> Value {
    json!({"goal":"inspect","max_parallel":1,"result_id":"last",
        "auto_continue":{"delay_ms":delay,"max_resumes":budget},
        "subagents":[{"id":"first","task":"private"},
            {"id":"middle","task":"private","depends_on":["first"]},
            {"id":"last","task":"merge","depends_on":["middle"]}]})
}

#[tokio::test]
async fn timer_survives_sigkill_and_never_replays_completed_nodes() {
    let (mut f, calls) = fixture().await;
    let mut req = chain(650, 2);
    req["timeout_ms"] = json!(18_000_000);
    let path = submit(&f, req).await;
    let first = until(&f, &path, |v| v["status"] == "scheduled").await;
    assert_eq!(first["auto_resumes"], 0);
    assert_eq!(first["yield_after_waves"], 1);
    assert_eq!(first["auto_continue"]["delay_ms"], 650);
    assert!(first["next_resume_ms"].is_i64());
    assert_eq!(
        f.get(URI).await["teams"][0]["next_resume_ms"],
        first["next_resume_ms"]
    );
    f.restart().await;
    let done = until(&f, &path, |v| v["status"] == "succeeded").await;
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_millis() as u64;
    assert!(now >= first["next_resume_ms"].as_u64().unwrap() + 650);
    assert_eq!(done["generation"], 3);
    assert_eq!(done["auto_resumes"], 2);
    assert_eq!(done["deadline_ms"], first["deadline_ms"]);
    assert_eq!(done["results"][0], first["results"][0]);
    assert_eq!(done["reply"], "summary");
    assert!(done["next_resume_ms"].is_null());
    assert_eq!(calls.lock().unwrap().len(), 3);
    f.restart().await;
    assert_eq!(f.get(&path).await, done);
}

#[tokio::test]
async fn interrupted_inference_retries_without_a_manual_resume() {
    let (mut f, calls) = fixture().await;
    let mut req = chain(150, 1);
    req["yield_after_waves"] = json!(8);
    req["subagents"][1]["task"] = json!("once");
    let path = submit(&f, req).await;
    let before = until(&f, &path, |v| {
        v["results"][1]["status"] == "running" && calls.lock().unwrap().len() == 2
    })
    .await;
    f.restart().await;
    let done = until(&f, &path, |v| v["status"] == "succeeded").await;
    assert_eq!(done["auto_resumes"], 1);
    assert_eq!(done["results"][0], before["results"][0]);
    assert_ne!(
        done["results"][1]["task_id"],
        before["results"][1]["task_id"]
    );
    assert_eq!(calls.lock().unwrap().len(), 4);
}

#[tokio::test]
async fn manual_pause_disarms_timer_and_never_refills_the_budget() {
    let (mut f, calls) = fixture().await;
    let path = submit(&f, chain(500, 1)).await;
    until(&f, &path, |v| v["status"] == "scheduled").await;
    assert_ne!(
        f.send(&format!("{path}/resume"), json!({})).await["ok"],
        true
    );
    let ack = f.send(&format!("{path}/pause"), json!({})).await;
    assert_eq!(ack["pause_requested"], true);
    assert_eq!(ack["status"], "paused");
    f.restart().await;
    sleep(Duration::from_millis(650)).await;
    let paused = f.get(&path).await;
    assert_eq!(paused["status"], "paused");
    assert!(paused["next_resume_ms"].is_null());
    assert_eq!(calls.lock().unwrap().len(), 1);
    assert_eq!(
        f.send(&format!("{path}/resume"), json!({})).await["generation"],
        2
    );
    let done = until(&f, &path, |v| v["status"] == "succeeded").await;
    assert_eq!(done["auto_resumes"], 1);
    assert_eq!(done["generation"], 3);

    let path = submit(&f, chain(125, 1)).await;
    let exhausted = until(&f, &path, |v| v["status"] == "paused").await;
    assert_eq!(exhausted["auto_resumes"], 1);
    assert_eq!(exhausted["results"][2]["status"], "pending");
    f.restart().await;
    sleep(Duration::from_millis(250)).await;
    assert_eq!(f.get(&path).await, exhausted);
    assert_eq!(
        f.send(&format!("{path}/resume"), json!({})).await["generation"],
        3
    );
    let done = until(&f, &path, |v| v["status"] == "succeeded").await;
    assert_eq!(done["auto_resumes"], 1);
    assert_eq!(calls.lock().unwrap().len(), 6);
}

#[tokio::test]
async fn cancellation_and_deadline_disarm_queued_work() {
    let (mut f, calls) = fixture().await;
    let path = submit(&f, chain(550, 2)).await;
    until(&f, &path, |v| v["status"] == "scheduled").await;
    assert_eq!(
        f.send(&format!("{path}/cancel"), json!({})).await["cancelled"],
        true
    );
    let mut req = chain(60_000, 2);
    req["timeout_ms"] = json!(850);
    let path2 = submit(&f, req).await;
    let scheduled = until(&f, &path2, |v| v["status"] == "scheduled").await;
    assert_eq!(scheduled["next_resume_ms"], scheduled["deadline_ms"]);
    f.restart().await;
    let expired = until(&f, &path2, |v| v["status"] == "expired").await;
    assert_eq!(expired["auto_resumes"], 0);
    assert_eq!(expired["results"][1]["status"], "cancelled");
    assert_eq!(f.get(&path).await["status"], "cancelled");
    assert_eq!(calls.lock().unwrap().len(), 2);
}

#[tokio::test]
async fn workspace_replacement_disarms_a_due_wake_for_review() {
    let (mut f, calls) = fixture().await;
    let path = submit(&f, chain(800, 1)).await;
    until(&f, &path, |v| v["status"] == "scheduled").await;
    let state = f.dir.path().join("state");
    fs::rename(state.join("files"), state.join("old")).unwrap();
    f.restart().await;
    let result = until(&f, &path, |v| v["status"] == "paused").await;
    assert_eq!(result["resume_blocked"], true);
    assert_eq!(result["auto_resumes"], 0);
    assert_ne!(
        f.send(&format!("{path}/resume"), json!({})).await["ok"],
        true
    );
    assert_eq!(calls.lock().unwrap().len(), 1);
}

#[tokio::test]
async fn host_must_authorize_bounded_read_only_continuations() {
    let (f, calls) = fixture().await;
    for invalid in [
        json!(null),
        json!(true),
        json!({}),
        json!({"delay_ms":0,"max_resumes":1}),
        json!({"delay_ms":3_600_001,"max_resumes":1}),
        json!({"delay_ms":100,"max_resumes":0}),
        json!({"delay_ms":100,"max_resumes":33}),
        json!({"delay_ms":100,"max_resumes":3,"junk":1}),
    ] {
        let mut req = chain(100, 3);
        req["auto_continue"] = invalid;
        assert_ne!(f.send(URI, req).await["ok"], true);
    }
    assert_ne!(f.send(TEAMS, chain(100, 1)).await["ok"], true);
    let mut b = auto::editing();
    b["auto_continue"] = chain(100, 1)["auto_continue"].clone();
    assert_ne!(f.send(&format!("{URI}/auto"), b).await["ok"], true);
    let mut req = chain(500, 3);
    req["timeout_ms"] = json!(86_400_001);
    assert_ne!(f.send(URI, req).await["ok"], true);
    assert!(calls.lock().unwrap().is_empty());
}

#[tokio::test]
async fn policy_remains_host_owned_across_adaptive_revision() {
    let (f, calls) = fixture().await;
    let req = json!({"goal":"adapt-recover","max_parallel":2,
        "auto_continue":{"delay_ms":150,"max_resumes":2},
        "roles":[{"id":"discuss","mode":"discussion"},{"id":"backup","mode":"discussion"}],
        "adapt":{"when":"on_failure","max_revisions":1}});
    let ack = f.send(&format!("{URI}/auto"), req).await;
    assert_eq!(ack["adaptive"], true, "{ack}");
    let path = format!("{URI}/{}", ack["team_id"].as_str().unwrap());
    let done = until(&f, &path, |s| s["status"] == "succeeded").await;
    assert_eq!(done["auto_resumes"], 2);
    assert_eq!(done["usage"]["revision_rounds"], 1);
    assert_eq!(done["usage"]["model_rounds"], 6);
    let log = calls.lock().unwrap();
    assert_eq!(log.len(), 6);
    assert!(!log[0].to_string().contains("auto_continue"));
}

#[tokio::test]
async fn restart_at_approval_waits_for_explicit_action_and_drops_old_ticket() {
    let mut f = Fixture::start().await;
    assert_eq!(
        f.send(
            "/v1/aif/tool-permissions",
            json!({"tool":"list_files","mode":"ask_every_time"})
        )
        .await["ok"],
        true
    );
    let path=submit(&f,json!({"goal":"inspect","allowed_tools":["list_files"],
        "auto_continue":{"delay_ms":100,"max_resumes":2},
        "subagents":[{"id":"input","mode":"read_only","task":"worker-read-check","allowed_tools":["list_files"]},
          {"id":"report","depends_on":["input"]}]})).await;
    let original = durable::approval(&f).await;
    f.restart().await;
    sleep(Duration::from_millis(250)).await;
    let status = f.get(&path).await;
    assert_eq!(status["status"], "paused", "{status}");
    assert_eq!(status["auto_resumes"], 0);
    assert!(status["next_resume_ms"].is_null());
    assert_eq!(f.get("/v1/aif/approvals").await["approvals"], json!([]));
    assert_eq!(
        f.send(&format!("{path}/resume"), json!({})).await["generation"],
        2
    );
    let fresh = durable::approval(&f).await;
    assert_ne!(original["approval_id"], fresh["approval_id"]);
}

#[tokio::test]
async fn sdk_single_timer_releases_worker_slots_and_state_lock_when_idle() {
    use clavis_agent::{Harness, ModelRequest};
    let dir = tempfile::tempdir().unwrap();
    let open = || {
        Harness::open(
            dir.path().join("state"),
            json!({"skills":{"enabled":false}}),
            vec![],
            Some(Arc::new(|_: ModelRequest| async {
                Ok(json!({"role":"assistant","content":"ok"}))
            })),
        )
        .unwrap()
    };
    let app = open();
    let mut ids = vec![];
    timeout(Duration::from_secs(6), async {
        for _ in 0..17 {
            let ack = app.submit_team(chain(3_600_000, 1)).await.unwrap();
            let id = ack["team_id"].as_str().unwrap().to_owned();
            while app.team_status(&id).unwrap()["status"] != "scheduled" {
                sleep(Duration::from_millis(5)).await;
            }
            ids.push(id);
        }
    })
    .await
    .unwrap();
    // Let the timer observe all notifications before releasing the SDK.
    tokio::task::yield_now().await;
    drop(app);
    let app = open();
    app.start_team_scheduler().unwrap();
    app.start_team_scheduler().unwrap();
    for id in ids {
        assert_eq!(app.team_status(&id).unwrap()["status"], "scheduled");
        assert_eq!(app.cancel_team(&id).unwrap()["cancelled"], true);
    }
}

#[tokio::test]
async fn revoked_read_is_not_spent_or_retried_when_timer_fires() {
    let (f, calls) = fixture().await;
    let path=submit(&f,json!({"goal":"inspect","allowed_tools":["list_files"],
        "auto_continue":{"delay_ms":650,"max_resumes":1},
        "subagents":[{"id":"a","task":"private"},
          {"id":"scan","mode":"read_only","task":"inspect","allowed_tools":["list_files"],"depends_on":["a"]}]})).await;
    until(&f, &path, |v| v["status"] == "scheduled").await;
    assert_eq!(
        f.send(
            "/v1/aif/tool-permissions",
            json!({"tool":"list_files","mode":"deny"})
        )
        .await["ok"],
        true
    );
    let pending = until(&f, &path, |v| v["status"] == "paused").await;
    assert_eq!(pending["resume_blocked"], true);
    assert_eq!(pending["auto_resumes"], 0);
    assert_eq!(pending["results"][1]["status"], "pending");
    assert_eq!(calls.lock().unwrap().len(), 1);
}

#[tokio::test]
async fn busy_timer_waits_for_a_worker_without_spending_a_restart() {
    use clavis_agent::{Harness, ModelRequest};
    use tokio::sync::mpsc;
    let dir = tempfile::tempdir().unwrap();
    let (tx, mut rx) = mpsc::unbounded_channel();
    let app = Harness::open(
        dir.path().join("state"),
        json!({"skills":{"enabled":false}}),
        vec![],
        Some(Arc::new(move |input: ModelRequest| {
            let tx = tx.clone();
            async move {
                if input.messages[1]["content"]
                    .as_str()
                    .is_some_and(|s| s.starts_with("hold\n"))
                {
                    tx.send(()).unwrap();
                    std::future::pending::<()>().await;
                }
                Ok(json!({"role":"assistant","content":"ok"}))
            }
        })),
    )
    .unwrap();
    timeout(Duration::from_secs(8), async {
        let mut policy = chain(800, 1);
        policy["yield_after_waves"] = json!(2);
        let ack = app.submit_team(policy).await.unwrap();
        let target = ack["team_id"].as_str().unwrap();
        while app.team_status(target).unwrap()["status"] != "scheduled" {
            sleep(Duration::from_millis(5)).await;
        }
        let mut ids = vec![];
        for _ in 0..16 {
            let ack = app
                .submit_team(json!({"goal":"block","subagents":[{"task":"hold"}]}))
                .await
                .unwrap();
            ids.push(ack["team_id"].as_str().unwrap().to_owned());
            rx.recv().await.unwrap();
        }
        sleep(Duration::from_millis(960)).await;
        let queued = app.team_status(target).unwrap();
        assert_eq!(queued["status"], "scheduled");
        assert_eq!(queued["auto_resumes"], 0);
        assert_eq!(
            app.cancel_team(&ids.pop().unwrap()).unwrap()["cancelled"],
            true
        );
        while app.team_status(target).unwrap()["status"] != "succeeded" {
            sleep(Duration::from_millis(10)).await;
        }
        assert_eq!(app.team_status(target).unwrap()["auto_resumes"], 1);
        for id in ids {
            app.cancel_team(&id).unwrap();
        }
    })
    .await
    .unwrap();
}
