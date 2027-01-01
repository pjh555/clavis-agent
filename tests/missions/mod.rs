use super::*;
use std::sync::{Arc, Mutex};
const ROOT: &str = "/v1/harness/missions";
fn stages() -> Value {
    json!([{"title":"Inspect","objective":"list files","acceptance":"observed names"},{"title":"Verify","objective":"check workspace","acceptance":"list again"}])
}
async fn setup() -> (Fixture, Arc<Mutex<Vec<String>>>) {
    let mut f = Fixture::start().await;
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let inputs = Arc::new(Mutex::new(vec![]));
    let log = inputs.clone();
    let api=Router::new().route("/v1/chat/completions",post(move|Json(req):Json<Value>|{
        let log=log.clone();
        async move{
            let input=req["messages"][1]["content"].as_str().unwrap_or("");
            if req["messages"][0]["content"].as_str().unwrap().starts_with("CLAVIS_ROLLING_REVIEW_V1"){
                assert!(req["tools"].as_array().is_none_or(Vec::is_empty));
                let data:Value=serde_json::from_str(input).unwrap();
                assert_eq!(data["previous"]["ordinal"],1);
                assert!(input.contains("Workspace checked"));
                let count={
                    let mut entries=log.lock().unwrap();
                    entries.push("REVIEW".to_owned());
                    entries.iter().filter(|s|s.as_str()=="REVIEW").count()
                };
                if input.contains("crash") && count==1{sleep(Duration::from_secs(30)).await;}
                let mut d=json!({"source":1,"reason":"workspace inspected","strategies":[{"ordinal":2,"approach":"compare against baseline"}]});
                if input.contains("malformed"){d["allowed_tools"]=json!(["write_file"]);}
                if input.contains("unclear"){d["strategies"]=json!([]);d["reason"]=json!("Which folder?");}
                return Json(json!({"choices":[{"message":{"role":"assistant","content":d.to_string()},"finish_reason":"stop"}]}));
            }
            if req["messages"][0]["content"].as_str().unwrap().starts_with("CLAVIS_ROADMAP_V1"){
                assert!(req["tools"].as_array().is_none_or(Vec::is_empty));
                let mut p=json!({"milestones":stages()});
                if input.contains("inject"){p["milestones"][1]["allowed_tools"]=json!(["write_file"]);}
                return Json(json!({"choices":[{"message":{"role":"assistant","content":p.to_string()},"finish_reason":"stop"}]}));
            }
            if req["tools"][0]["function"]["name"]=="submit_plan" && req["messages"].as_array().unwrap().last().unwrap()["role"]=="user"{
                if input.contains("ask-first") && req["messages"].as_array().unwrap().len()==2 && input.contains("Milestone 1/2"){
                    return Json(json!({"choices":[{"message":{"role":"assistant","content":"Which folder?"},"finish_reason":"stop"}]}));
                }
                log.lock().unwrap().push(input.to_owned());
            }
            model(Json(req)).await
        }
    }));
    tokio::spawn(async move {
        axum::serve(listener, api).await.unwrap();
    });
    let path = f.dir.path().join("test.json");
    let mut cfg: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    cfg["models"] = json!({"providers":[{"base_url":format!("http://{addr}/v1"),"model":"unit","stream":false}]});
    cfg["scheduler"] = json!({"enabled":true,"parallel":2});
    cfg["recovery"] = json!({"auto_resume":true});
    fs::write(path, cfg.to_string()).unwrap();
    f.restart().await;
    (f, inputs)
}
async fn wait(f: &Fixture, path: &str, status: &str) -> Value {
    for _ in 0..100 {
        let r = f.get(path).await;
        if r["status"] == status {
            return r;
        }
        sleep(Duration::from_millis(90)).await;
    }
    panic!("expected {status}: {}", f.get(path).await);
}
#[tokio::test]
async fn roadmap_preview_amend_restart_and_handoff() {
    let (mut f, log) = setup().await;
    let req =
        json!({"goal":"check names","allowed_tools":["list_files"],"paused":true,"max_steps":4});
    let p = f.send(&format!("{ROOT}/plan"), req).await;
    assert_eq!(p["proposal"]["milestones"], stages(), "{p}");
    assert_eq!(f.get(ROOT).await["missions"], json!([]));
    let ack = f.send(ROOT, p["proposal"].clone()).await;
    assert_eq!(ack["status"], "paused", "{ack}");
    let path = format!("{ROOT}/{}", ack["mission_id"].as_str().unwrap());
    let patch = json!({"expected_revision":0,"instruction":"track folders"});
    let revise = format!("{path}/revise");
    assert_eq!(f.send(&revise, patch.clone()).await["revision"], 1);
    assert_ne!(f.send(&revise, patch).await["ok"], true);
    f.restart().await;
    sleep(Duration::from_millis(1100)).await;
    assert!(log.lock().unwrap().is_empty());
    f.send(&format!("{path}/resume"), json!({})).await;
    let r = wait(&f, &path, "succeeded").await;
    assert_eq!(r["completed"], 2);
    assert_eq!(r["attempts"], 2);
    assert_eq!(r["max_steps"], 4);
    let inputs = log.lock().unwrap();
    assert_eq!(inputs.len(), 2, "{inputs:?}");
    assert!(inputs[0].contains("track folders"));
    assert_eq!(inputs[1].matches("Workspace checked").count(), 1);
}
#[tokio::test]
async fn rejects_injected_grants_and_invalid_tail_then_cancels_atomically() {
    let (f, _) = setup().await;
    let mut req = json!({"goal":"inject","allowed_tools":["list_files"],"paused":true});
    assert_ne!(f.send(ROOT, req.clone()).await["ok"], true);
    req["milestones"] = stages();
    req["gates"] = json!([{},{"required_checks":[{"tool":"write_file","arguments":{},"expect":{"/ok":true}}]}]);
    assert_ne!(f.send(ROOT, req.clone()).await["ok"], true);
    assert_eq!(f.get("/v1/harness/schedule").await["jobs"], json!([]));
    req.as_object_mut().unwrap().remove("gates");
    let a = f.send(ROOT, req).await;
    let r = f
        .send(
            &format!("{ROOT}/{}/cancel", a["mission_id"].as_str().unwrap()),
            json!({}),
        )
        .await;
    assert!(
        r["milestones"]
            .as_array()
            .unwrap()
            .iter()
            .all(|s| s["status"] == "cancelled")
    );
}
#[tokio::test]
async fn stage_round_budget_stops_successor() {
    let (f, log) = setup().await;
    let a = f
        .send(
            ROOT,
            json!({"goal":"check names","allowed_tools":["list_files"],"max_rounds":2}),
        )
        .await;
    let path = format!("{ROOT}/{}", a["mission_id"].as_str().unwrap());
    let report = wait(&f, &path, "failed").await;
    assert_eq!(report["completed"], 0);
    assert_eq!(report["milestones"][1]["attempts"], 0);
    assert_eq!(log.lock().unwrap().len(), 1);
}

async fn rolling(f: &Fixture, goal: &str) -> String {
    let a=f.send(ROOT,json!({"goal":goal,"rolling":true,"milestones":stages(),"allowed_tools":["list_files"]})).await;
    assert_eq!(a["rolling"], true, "{a}");
    format!("{ROOT}/{}", a["mission_id"].as_str().unwrap())
}
#[tokio::test]
async fn rolling_review_crash_charges_both_calls_and_does_not_repeat_first_stage() {
    let (mut f, log) = setup().await;
    let path = rolling(&f, "crash").await;
    for _ in 0..100 {
        if log.lock().unwrap().iter().any(|s| s == "REVIEW") {
            break;
        }
        sleep(Duration::from_millis(60)).await;
    }
    let r = f.get(&path).await;
    assert_eq!(r["reviews"][0]["state"], "planning", "{r}");
    assert_eq!(r["milestones"][1]["rounds"], 1);
    f.restart().await;
    let r = wait(&f, &path, "succeeded").await;
    assert_eq!(r["reviews"][0]["attempts"], 2);
    assert_eq!(r["milestones"][1]["rounds"], 5);
    assert_eq!(r["attempts"], 2);
    let inputs = log.lock().unwrap();
    assert_eq!(inputs.len(), 4, "{inputs:?}");
    assert!(inputs.last().unwrap().contains("compare against baseline"));
}
#[tokio::test]
async fn malformed_review_and_clarification_fail_closed_until_host_revises() {
    for (goal, attempts) in [("malformed", 2), ("unclear", 1)] {
        let (mut f, log) = setup().await;
        let path = rolling(&f, goal).await;
        let r = wait(&f, &path, "needs_input").await;
        assert_eq!(r["reviews"][0]["attempts"], attempts);
        assert_eq!(r["attempts"], 1);
        assert_eq!(r["reviews"][0]["strategies"], json!([]));
        f.restart().await;
        assert_ne!(
            f.send(&format!("{path}/resume"), json!({})).await["ok"],
            true
        );
        let r = f
            .send(
                &format!("{path}/revise"),
                json!({"expected_revision":0,"instruction":"inspect root only"}),
            )
            .await;
        assert_eq!(r["reviews"][0]["state"], "resolved", "{r}");
        f.send(&format!("{path}/resume"), json!({})).await;
        let r = wait(&f, &path, "succeeded").await;
        assert_eq!(r["reviews"][0]["state"], "overridden");
        assert_eq!(r["attempts"], 2);
        assert!(
            log.lock()
                .unwrap()
                .last()
                .unwrap()
                .contains("inspect root only")
        );
    }
}

#[tokio::test]
async fn planner_question_survives_restart_and_preserves_successor() {
    let (mut f, _) = setup().await;
    let path = rolling(&f, "ask-first").await;
    let r = wait(&f, &path, "needs_input").await;
    assert_eq!(r["questions"][0]["question"], "Which folder?");
    assert_eq!(r["milestones"][1]["status"], "queued");
    assert_eq!(r["attempts"], 0);
    f.restart().await;
    assert_ne!(
        f.send(&format!("{path}/resume"), json!({})).await["ok"],
        true
    );
    f.send(
        &format!("{path}/revise"),
        json!({"instruction":"root","expected_revision":0}),
    )
    .await;
    f.send(&format!("{path}/resume"), json!({})).await;
    let end = wait(&f, &path, "succeeded").await;
    assert_eq!(
        end["milestones"][0]["task_id"],
        r["milestones"][0]["task_id"]
    );
    assert_eq!(end["questions"][0]["answer"], "root");
    assert_eq!(end["attempts"], 2);
}
