//! Tests for embedding durable tasks with a custom inference client.
use anyhow::Result;
use clavis_agent::{Harness, ModelRequest};
use serde_json::{Value, json};
use std::{sync::Arc, time::Duration};
use tokio::sync::Notify;

#[tokio::test]
async fn cooperative_shutdown_reports_a_real_checkpoint_and_preserves_the_budget() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let ready = Arc::new(Notify::new());
    let start = ready.clone();
    let model = Arc::new(move |_: ModelRequest| {
        start.notify_one();
        std::future::pending::<Result<Value>>()
    });
    let config = json!({"permissions":{"files_read":true},"harness":{"max_rounds":1}});
    let app = Harness::open(dir.path().join("state"), config, vec![], Some(model))?;
    let goal = app.run(json!({"session_id":"stable","planning":true,"durable":true,
        "message":"List files","allowed_tools":["list_files"]}));
    let stop = async {
        tokio::time::timeout(Duration::from_secs(3), ready.notified())
            .await
            .unwrap();
        app.shutdown();
    };
    let (outcome, ()) = tokio::join!(goal, stop);
    let parked = outcome?;
    assert_eq!(parked["status"], "paused", "{parked}");
    assert_eq!(parked["pause_reason"], "shutdown");
    let task = parked["task_id"].as_str().unwrap();
    assert_eq!(app.task(task)?["recovery"]["phase"], "shutdown");
    drop(app);
    let app = Harness::open(
        dir.path().join("state"),
        json!({"permissions":{"files_read":true},"harness":{"max_rounds":60}}),
        vec![],
        None,
    )?;
    let end = app.resume("stable", task, None).await?;
    assert_eq!(end["error_code"], "budget_exhausted", "{end}");
    assert_eq!(end["usage"]["model_rounds"], 1);
    assert!(app.goals()?.is_empty());
    Ok(())
}

#[tokio::test]
async fn only_planned_goals_accept_valid_slicing_options() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let app = Harness::open(tmp.path().join("state"), json!({}), vec![], None)?;
    for request in [
        json!({"message":"hello","durable":true}),
        json!({"message":"hello","planning":true,"yield_after_steps":4}),
        json!({"message":"hello","planning":true,"durable":"true"}),
        json!({"message":"hello","planning":true,"durable":true,"yield_after_steps":0}),
        json!({"message":"hello","planning":true,"durable":true,"yield_after_steps":25}),
        json!({"message":"hello","planning":true,"durable":true,"yield_after_steps":1,"auto_resume_slices":true}),
        json!({"message":"hello","planning":true,"durable":true,"yield_after_steps":1,"auto_resume_slices":"yes"}),
    ] {
        assert!(app.submit(request.clone()).is_err(), "{request}");
    }
    assert!(app.goals()?.is_empty());
    Ok(())
}
