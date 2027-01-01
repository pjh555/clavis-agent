//! A real local write, ticket and subsequent independent readback. No provider needed.
use anyhow::Result;
use clavis_agent::{Harness, ModelRequest};
use serde_json::{Value, json};
use std::{sync::Arc, time::Duration};

async fn model(r: ModelRequest) -> Result<Value> {
    let content = r.messages[1]["content"].as_str().unwrap();
    if r.messages[0]["content"]
        .as_str()
        .unwrap()
        .starts_with("CLAVIS_GOAL_REVIEW_V1")
    {
        let q: Value = serde_json::from_str(content)?;
        let evidence = q["receipts"]
            .as_array()
            .unwrap()
            .iter()
            .map(|x| x["id"].clone())
            .collect::<Vec<_>>();
        if q["goal"].as_str().unwrap().contains("Milestone 2/2") {
            assert_eq!(q["receipts"][0]["tool"], "read_file");
            assert_eq!(q["receipts"][1]["file"], "note.txt");
            assert_eq!(q["receipts"][1]["input"], "");
            assert!(evidence[1].as_str().unwrap().starts_with("stage1:"));
        }
        return Ok(
            json!({"role":"assistant","content":json!({"decision":"accept","effect":"mutate","reason":"verified file","evidence":evidence}).to_string()}),
        );
    }
    if r.messages.last().unwrap()["role"] == "tool" {
        return Ok(json!({"role":"assistant","content":"created note.txt"}));
    }
    let steps = if content.contains("Milestone 1/2") {
        json!([{"id":"save","tool":"write_file","arguments":{"path":"note.txt","content":"ready"}}])
    } else {
        json!([{"id":"verify","tool":"read_file","arguments":{"path":"note.txt"},"expect":{"/text":"ready"}}])
    };
    Ok(
        json!({"role":"assistant","content":null,"tool_calls":[{"type":"function","id":"batch","function":{"name":"submit_plan","arguments":json!({"steps":steps}).to_string()}}]}),
    )
}
async fn wait(app: &Harness, id: &str, status: &str) -> Result<Value> {
    for _ in 0..200 {
        let r = app.mission_status(id)?;
        if r["status"] == status {
            return Ok(r);
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    anyhow::bail!("expected {status}: {}", app.mission_status(id)?)
}
#[tokio::test]
async fn approved_write_and_fresh_verification_across_reopen() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let state = tmp.path().join("state");
    let open = || {
        Harness::open(
            &state,
            json!({"permissions":{"files_read":true,"files_write":true},"scheduler":{"enabled":true},"recovery":{"auto_resume":true}}),
            vec![],
            Some(Arc::new(model)),
        )
    };
    let app = open()?;
    let a=app.submit_mission(json!({"goal":"create note.txt with ready","allowed_tools":["write_file","read_file"],"milestones":[{"title":"save","objective":"create note.txt","acceptance":"verified write"},{"title":"check","objective":"read note.txt","acceptance":"ready"}],"gates":[{"required_changes":["note.txt"]},{}]})).await?;
    let id = a["mission_id"].as_str().unwrap();
    let first = a["milestones"][0]["task_id"].as_str().unwrap();
    assert_eq!(app.tick_scheduler().await?, 1);
    wait(&app, id, "waiting_approval").await?;
    let ticket = app.pending()?[0]["approval_id"]
        .as_str()
        .unwrap()
        .to_owned();
    app.control_mission(id, "pause", json!({}))?;
    assert!(app.decide(first, &ticket, true, None).await.is_err());
    assert!(!state.join("files/note.txt").exists());
    app.control_mission(id, "resume", json!({}))?;
    let r = app.decide(first, &ticket, true, None).await?;
    assert_eq!(r["status"], "succeeded", "{r}");
    assert_eq!(
        std::fs::read_to_string(state.join("files/note.txt"))?,
        "ready"
    );
    drop(app);
    let app = open()?;
    assert_eq!(app.tick_scheduler().await?, 1);
    let r = wait(&app, id, "succeeded").await?;
    assert_eq!(r["attempts"], 2);
    assert_eq!(app.task(first)?["operations"].as_array().unwrap().len(), 1);
    Ok(())
}

#[tokio::test]
async fn sliced_roadmap_exceeds_one_goal_budget() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let state = tmp.path().join("state");
    let provider = Arc::new(|r: ModelRequest| async move {
        if r.messages[0]["content"]
            .as_str()
            .unwrap()
            .starts_with("CLAVIS_ROLLING_REVIEW_V1")
        {
            assert!(r.functions.is_empty());
            let data: Value = serde_json::from_str(r.messages[1]["content"].as_str().unwrap())?;
            let from = data["previous"]["ordinal"].as_u64().unwrap();
            if from > 1 {
                assert_eq!(
                    data["suggestions"][0]["approach"],
                    format!("inspect after {}", from - 1)
                );
            }
            let strategies = data["window"]
                .as_array()
                .unwrap()
                .iter()
                .map(|s| json!({"ordinal":s["ordinal"],"approach":format!("inspect after {from}")}))
                .collect::<Vec<_>>();
            return Ok(
                json!({"role":"assistant","content":json!({"source":from,"reason":"previous records checked","strategies":strategies}).to_string()}),
            );
        }
        if r.messages.last().unwrap()["role"] == "tool" {
            return Ok(json!({"role":"assistant","content":"Checked twelve records."}));
        }
        let steps=(0..12).map(|i|json!({"id":format!("r{i}"),"tool":"read_file","arguments":{"path":format!("{i}.txt")},"expect":{"/text":format!("record {i}")}})).collect::<Vec<_>>();
        Ok(
            json!({"role":"assistant","content":null,"tool_calls":[{"type":"function","id":"read","function":{"name":"submit_plan","arguments":json!({"steps":steps}).to_string()}}]}),
        )
    });
    let open = || {
        Harness::open(
            &state,
            json!({"permissions":{"files_read":true},"scheduler":{"enabled":true},"recovery":{"auto_resume":true}}),
            vec![],
            Some(provider.clone()),
        )
    };
    let mut app = open()?;
    for i in 0..12 {
        std::fs::write(state.join(format!("files/{i}.txt")), format!("record {i}"))?;
    }
    let milestones=(1..=24).map(|i|json!({"title":format!("Pass {i}"),"objective":"Read all 12 records","acceptance":"Match expected contents"})).collect::<Vec<_>>();
    let gates = vec![
        json!({"required_checks":[{"tool":"read_file","arguments":{"path":"11.txt"},"expect":{"/text":"record 11"}}]});
        24
    ];
    let a=app.submit_mission(json!({"goal":"Check records 24 times","rolling":true,"allowed_tools":["read_file"],"milestones":milestones,"gates":gates,"max_steps":288,"yield_after_steps":6})).await?;
    let id = a["mission_id"].as_str().unwrap();
    let mut reopened = false;
    for _ in 0..2000 {
        let r = app.mission_status(id)?;
        if r["status"] == "succeeded" {
            assert!(reopened);
            assert_eq!(r["completed"], 24);
            assert_eq!(r["attempts"], 288);
            assert_eq!(r["reviews"].as_array().unwrap().len(), 23);
            assert!(
                r["reviews"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .all(|r| r["state"] == "applied" && r["attempts"] == 1)
            );
            for s in r["milestones"].as_array().unwrap() {
                assert_eq!(
                    app.task(s["task_id"].as_str().unwrap())?["operations"]
                        .as_array()
                        .unwrap()
                        .len(),
                    12
                );
            }
            return Ok(());
        }
        if !reopened && r["milestones"][3]["phase"] == "slice" && r["status"] == "paused" {
            assert_eq!(r["attempts"], 42);
            drop(app);
            app = open()?;
            reopened = true;
        }
        anyhow::ensure!(
            matches!(r["status"].as_str(), Some("queued" | "running" | "paused")),
            "unexpected state {r}"
        );
        app.tick_scheduler().await?;
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    anyhow::bail!("timeout")
}
