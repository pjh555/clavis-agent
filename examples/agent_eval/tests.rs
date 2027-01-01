use super::*;
use clavis_agent::ModelRequest;

fn lab(model: impl Model + 'static) -> Lab {
    Lab {
        models: None,
        inference: Some(Arc::new(model)),
        seed: 17,
    }
}

#[tokio::test]
async fn all_cases_pass_with_varying_data_and_bounded_usage() {
    let mut lab = lab(scripted::respond);
    for seed in [0, 17, u32::MAX] {
        lab.seed = seed;
        let report = evaluate(&lab, &CASES).await;
        assert_eq!(report["passed"], 3, "{report}");
        assert_eq!(report["failed"], 0);
        for (i, (rounds, tools)) in [(3, 2), (4, 6), (10, 4)].iter().enumerate() {
            let usage = &report["cases"][i]["usage"];
            assert_eq!(usage["model_rounds"], *rounds);
            assert_eq!(usage["tool_attempts"], *tools);
        }
    }
}

#[tokio::test]
async fn lucky_guess_without_tool_receipts_fails() {
    let l = lab(|_: ModelRequest| async { Ok(json!({"role":"assistant","content":"166"})) });
    let row = &evaluate(&l, &["route"]).await["cases"][0];
    assert_eq!(row["checks"]["quantity"], true);
    assert_eq!(row["checks"]["ordered_lookups"], false);
    assert_eq!(row["passed"], false);
}

#[tokio::test]
async fn correct_tool_use_with_wrong_summary_fails_without_echoing_reply() {
    let l = lab(|req: ModelRequest| async move {
        let mut v = scripted::respond(req).await?;
        if v["tool_calls"].is_null() {
            v["content"] = json!("incorrect report")
        }
        Ok(v)
    });
    let report = evaluate(&l, &["route", "repair"]).await;
    assert_eq!(report["failed"], 2, "{report}");
    assert_eq!(report["cases"][0]["checks"]["ordered_lookups"], true);
    assert_eq!(report["cases"][1]["checks"]["file_contents"], true);
    assert!(!report.to_string().contains("incorrect report"));
}

#[tokio::test]
async fn changed_edit_rejected_before_writing() -> Result<()> {
    let l = lab(|req: ModelRequest| async move {
        let mut v = scripted::respond(req).await?;
        if v["tool_calls"][0]["id"] == "commit" {
            let args = &mut v["tool_calls"][0]["function"]["arguments"];
            let mut proposal: Value = serde_json::from_str(args.as_str().unwrap())?;
            proposal["steps"][0]["arguments"]["edits"][0]["new_text"] = json!("0");
            *args = json!(proposal.to_string());
        }
        Ok(v)
    });
    let temp = tempfile::tempdir()?;
    let state = temp.path().join("state");
    let row = l.repair(&state).await?;
    assert_eq!(row["checks"]["exact_approval"], false);
    assert_eq!(row["passed"], false);
    assert_eq!(fs::read_to_string(state.join("files/blue.txt"))?, "28");
    assert_eq!(fs::read_to_string(state.join("files/green.txt"))?, "57");
    Ok(())
}

#[tokio::test]
async fn blocked_replan_and_unconfigured_provider_do_not_fall_back() {
    let l = lab(|req: ModelRequest| async move {
        if req
            .functions
            .first()
            .is_some_and(|f| f["function"]["name"] == "revise_team_plan")
        {
            bail!("private reason")
        }
        scripted::respond(req).await
    });
    let r = evaluate(&l, &["dispatch"]).await;
    assert_eq!(r["failed"], 1);
    assert_eq!(r["cases"][0]["checks"]["revision"], false);
    assert!(!r.to_string().contains("private reason"));
    let l = Lab {
        models: Some(json!({"providers":[]})),
        inference: None,
        seed: 17,
    };
    let r = evaluate(&l, &["route"]).await;
    assert_eq!(r["mode"], "provider");
    assert_eq!(r["failed"], 1);
}

#[test]
fn unknown_cases_and_ambiguous_options_are_errors() {
    for args in [
        "--case typo",
        "--seed -1",
        "--seed 0 --seed 1",
        "--case",
        "--provider",
        "--test live",
    ] {
        assert!(options(args.split_whitespace().map(String::from)).is_err());
    }
}

// Run the actual provider adapter against a local deterministic HTTP peer.
#[tokio::test]
async fn chat_provider_exercises_all_cases_over_loopback() -> Result<()> {
    use axum::{Json, Router, routing::post};
    use std::sync::atomic::{AtomicUsize, Ordering};
    use tokio::{net::TcpListener, sync::mpsc};
    let count = Arc::new(AtomicUsize::new(0));
    let counter = count.clone();
    let router = Router::new().route(
        "/v1/chat/completions",
        post(move |Json(req): Json<Value>| {
            counter.fetch_add(1, Ordering::Relaxed);
            async move {
                let (deltas, _rx) = mpsc::channel(1);
                let input = ModelRequest {
                    messages: req["messages"].as_array().unwrap().clone(),
                    functions: req["tools"].as_array().cloned().unwrap_or_default(),
                    deltas,
                };
                let message = scripted::respond(input).await.unwrap();
                let reason = if message["tool_calls"].is_array() {
                    "tool_calls"
                } else {
                    "stop"
                };
                Json(json!({"choices":[{"index":0,"message":message,"finish_reason":reason}]}))
            }
        }),
    );
    let listener = TcpListener::bind(("127.0.0.1", 0)).await?;
    let base = format!("http://{}/v1", listener.local_addr()?);
    let server = tokio::spawn(async move { axum::serve(listener, router).await });
    let l = Lab {
        seed: 41,
        inference: None,
        models: Some(
            json!({"providers":[{"model":"test","base_url":base,"stream":false,"timeout":5}]}),
        ),
    };
    let report = evaluate(&l, &CASES).await;
    server.abort();
    assert_eq!(report["mode"], "provider");
    assert_eq!(report["passed"], 3, "{report}");
    assert_eq!(count.load(Ordering::Relaxed), 17);
    Ok(())
}
