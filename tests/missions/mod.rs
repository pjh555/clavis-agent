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
            if req["messages"][0]["content"].as_str().unwrap().starts_with("CLAVIS_ROADMAP_V1"){
                assert!(req["tools"].as_array().is_none_or(Vec::is_empty));
                let mut p=json!({"milestones":stages()});
                if input.contains("inject"){p["milestones"][1]["allowed_tools"]=json!(["write_file"]);}
                return Json(json!({"choices":[{"message":{"role":"assistant","content":p.to_string()},"finish_reason":"stop"}]}));
            }
            if req["tools"][0]["function"]["name"]=="submit_plan" && req["messages"].as_array().unwrap().last().unwrap()["role"]=="user"{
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
