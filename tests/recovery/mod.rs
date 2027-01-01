//! Crash an actual daemon at two different sides of a tool boundary.
use super::*;
use std::sync::{
    Arc,
    atomic::{AtomicUsize, Ordering},
};
const TASKS: &str = "/v1/harness/tasks";
const GOALS: &str = "/v1/harness/goals";
const APPROVALS: &str = "/v1/aif/approvals";

fn plan(id: &str, steps: Value) -> Value {
    json!({"role":"assistant","content":null,"tool_calls":[{"id":id,"type":"function","function":{"name":"submit_plan","arguments":json!({"steps":steps}).to_string()}}]})
}
async fn prepare(auto: bool) -> (Fixture, Arc<AtomicUsize>) {
    let mut f = Fixture::start().await;
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let calls = Arc::new(AtomicUsize::new(0));
    let counter = calls.clone();
    let api=Router::new().route("/v1/chat/completions",post(move |Json(req):Json<Value>|{
        let calls=counter.clone();
        async move {
            let last=req["messages"].as_array().unwrap().last().unwrap();
            let msg=match last["tool_call_id"].as_str(){
                Some("write")=>{
                    if calls.fetch_add(1,Ordering::SeqCst)==0 {sleep(Duration::from_secs(18)).await;}
                    plan("readback",json!([{"id":"verify","tool":"read_file","arguments":{"path":"once.txt"}}]))
                }
                Some("readback")=>json!({"role":"assistant","content":"completed"}),
                _=>{
                    let mut steps=vec![json!({"id":"save","tool":"write_file","arguments":{"path":"once.txt","content":"durable-note"}})];
                    if last["content"]=="in flight"{
                        steps=vec![json!({"id":"delay","tool":"run_command","arguments":{"name":"slow"}})];
                    }else if last["content"]=="slice"{
                        steps.insert(0,json!({"id":"first","tool":"list_files","arguments":{}}));
                    }
                    plan("write",json!(steps))
                }
            };
            Json(json!({"choices":[{"message":msg,"finish_reason":"stop"}]}))
        }
    }));
    tokio::spawn(async move {
        axum::serve(listener, api).await.unwrap();
    });
    let path = f.dir.path().join("test.json");
    let mut cfg: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    cfg["models"] = json!({"providers":[{"base_url":format!("http://{addr}/v1"),"model":"unit","stream":false}]});
    cfg["recovery"] = json!({"auto_resume":auto});
    cfg["permissions"]["commands"] = json!(true);
    cfg["execution"] = json!({"enabled":true,"sandbox":"trusted","commands":{"slow":{"program":"/usr/bin/sleep","args":["1.5"]}}});
    fs::write(path, cfg.to_string()).unwrap();
    f.restart().await;
    (f, calls)
}
async fn until(f: &Fixture, uri: &str, cond: impl Fn(&Value) -> bool) -> Value {
    for _ in 0..180 {
        let value = f.get(uri).await;
        if cond(&value) {
            return value;
        }
        sleep(Duration::from_millis(20)).await;
    }
    panic!("condition not met for {uri}: {}", f.get(uri).await);
}
fn uri(ack: &Value) -> String {
    assert_eq!(ack["status"], "accepted", "{ack}");
    format!("{TASKS}/{}", ack["task_id"].as_str().unwrap())
}
async fn approve(f: &Fixture, ack: &Value) {
    let status = until(f, &uri(ack), |v| v["task"]["status"] != "running").await;
    assert_eq!(status["task"]["status"], "waiting_approval", "{status}");
    let pending = f.get(APPROVALS).await;
    let ticket = pending["approvals"][0]["approval_id"].as_str().unwrap();
    let path = format!("{APPROVALS}/{ticket}/approve");
    let input = json!({"task_id":ack["task_id"],"background":true});
    let response = f.post(&path, input.clone()).send().await.unwrap();
    assert_eq!(response.status(), 202);
    let result: Value = response.json().await.unwrap();
    assert_eq!(result["task_id"], ack["task_id"]);
    assert_eq!(result["status"], "accepted");
    assert_ne!(f.send(&path, input).await["status"], "accepted");
}
async fn after_write(auto: bool) {
    let (mut f, calls) = prepare(auto).await;
    let ack=f.send(TASKS,json!({"durable":true,"session_id":"stable-session","message":"save exactly once","required_checks":[{"tool":"read_file","arguments":{"path":"once.txt"},"expect":{"/text":"durable-note"}}]})).await;
    let path = uri(&ack);
    approve(&f, &ack).await;
    let before = until(&f, &path, |v| {
        calls.load(Ordering::SeqCst) == 1 && v["recovery"]["phase"] == "model"
    })
    .await;
    assert_eq!(before["operations"][0]["state"], "succeeded", "{before}");
    f.restart().await;
    if !auto {
        let parked = f.get(&path).await;
        assert_eq!(parked["task"]["status"], "paused", "{parked}");
        assert_eq!(parked["recovery"]["phase"], "restart");
        let jobs = f.get(GOALS).await;
        assert_eq!(jobs["goals"][0]["resumable"], true);
        assert!(!jobs.to_string().contains("durable-note"));
        let resume = format!("{path}/resume");
        assert_ne!(
            f.send(&resume, json!({"session_id":"wrong","background":true}))
                .await["status"],
            "accepted"
        );
        let arg = json!({"session_id":"stable-session","background":true});
        let (a, b) = tokio::join!(f.send(&resume, arg.clone()), f.send(&resume, arg));
        assert_ne!(
            a["status"] == "accepted",
            b["status"] == "accepted",
            "{a} {b}"
        );
    }
    let end = until(&f, &path, |v| v["task"]["status"] != "running").await;
    assert_eq!(end["task"]["status"], "succeeded", "{end}");
    assert_eq!(end["recovery"]["model_rounds"], 4, "{end}");
    assert_eq!(end["recovery"]["tool_attempts"], 2);
    assert_eq!(end["operations"].as_array().unwrap().len(), 2);
    assert_eq!(end["operations"][1]["tool"], "write_file");
    assert_eq!(end["operations"][0]["tool"], "read_file");
    assert_eq!(f.get(APPROVALS).await["approvals"], json!([]));
}
#[tokio::test]
async fn resume_once_after_committed_write() {
    after_write(false).await
}
#[tokio::test]
async fn auto_resume_only_after_committed_write() {
    after_write(true).await
}
#[tokio::test]
async fn unknown_command_cannot_be_replayed() {
    let (mut f, _) = prepare(true).await;
    let ack = f
        .send(
            TASKS,
            json!({"durable":true,"session_id":"external","message":"in flight"}),
        )
        .await;
    let path = uri(&ack);
    approve(&f, &ack).await;
    until(&f, &path, |v| v["operations"][0]["state"] == "dispatching").await;
    f.restart().await;
    let end = f.get(&path).await;
    assert_eq!(end["task"]["status"], "interrupted", "{end}");
    assert_eq!(end["operations"][0]["state"], "unknown");
    assert_eq!(end["recovery"]["resumable"], false);
    assert_ne!(
        f.send(
            &format!("{path}/resume"),
            json!({"session_id":"external","background":true})
        )
        .await["status"],
        "accepted"
    );
}
#[tokio::test]
async fn explicit_slice_and_ticket_stay_parked_across_restarts() {
    let (mut f, _) = prepare(true).await;
    let ack = f
        .send(
            TASKS,
            json!({"durable":true,"session_id":"slice","message":"slice","yield_after_steps":1}),
        )
        .await;
    let path = uri(&ack);
    until(&f, &path, |v| v["recovery"]["phase"] == "slice").await;
    f.restart().await;
    assert_eq!(f.get(&path).await["task"]["status"], "paused");
    let arg = json!({"session_id":"slice"});
    let r = f.send(&format!("{path}/resume"), arg.clone()).await;
    assert_eq!(r["status"], "waiting_approval", "{r}");
    f.restart().await;
    let end = f.get(&path).await;
    assert_eq!(end["task"]["status"], "waiting_approval", "{end}");
    assert_eq!(end["operations"].as_array().unwrap().len(), 1);
    assert!(!f.dir.path().join("state/files/once.txt").exists());
    f.send(&format!("{path}/interrupt"), arg).await;
    assert_eq!(f.get(GOALS).await["goals"], json!([]));
}

#[tokio::test]
async fn opted_in_slice_resumes_until_approval() {
    let (f, _) = prepare(true).await;
    let ack=f.send(TASKS,json!({"durable":true,"session_id":"auto","message":"slice","yield_after_steps":1,"auto_resume_slices":true})).await;
    let path = uri(&ack);
    until(&f, &path, |v| v["task"]["status"] == "waiting_approval").await;
    assert_eq!(
        f.get(&path).await["operations"].as_array().unwrap().len(),
        1
    );
    assert!(!f.dir.path().join("state/files/once.txt").exists());
}
