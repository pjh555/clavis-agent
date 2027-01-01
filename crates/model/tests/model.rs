//! Each test has its own loopback provider. No vendor API key, device or network
//! connectivity is required. These tests exercise reqwest and HTTP framing.
use clavis_model::Models;
use serde_json::{Value, json};
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    net::{TcpListener, TcpStream},
    sync::mpsc,
    task::JoinHandle,
    time::{Duration, timeout},
};

struct Request {
    headers: String,
    json: Value,
}

async fn request(stream: &mut TcpStream) -> Request {
    let mut reader = BufReader::new(stream);
    let mut headers = String::new();
    loop {
        let n = reader.read_line(&mut headers).await.unwrap();
        assert!(n > 0);
        if headers.ends_with("\r\n\r\n") {
            break;
        }
    }
    let n = headers
        .to_lowercase()
        .lines()
        .find_map(|s| s.strip_prefix("content-length: ").map(str::to_owned))
        .unwrap()
        .parse()
        .unwrap();
    let mut data = vec![0; n];
    reader.read_exact(&mut data).await.unwrap();
    Request {
        headers,
        json: serde_json::from_slice(&data).unwrap(),
    }
}

async fn serve(status: &str, content_type: &str, body: String) -> (String, JoinHandle<Request>) {
    let tcp = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("http://{}/v1", tcp.local_addr().unwrap());
    let head = format!(
        "HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
    );
    let handle = tokio::spawn(async move {
        let (mut stream, _) = tcp.accept().await.unwrap();
        let r = request(&mut stream).await;
        stream.write_all(head.as_bytes()).await.unwrap();
        // Split framing, JSON and UTF-8 code points independent of any TCP coalescing.
        for part in body.as_bytes().chunks(2) {
            let mut chunk = format!("{:x}\r\n", part.len()).into_bytes();
            chunk.extend(part);
            chunk.extend(b"\r\n");
            if stream.write_all(&chunk).await.is_err() {
                return r;
            }
        }
        let _ = stream.write_all(b"0\r\n\r\n").await;
        r
    });
    (url, handle)
}

fn events(items: &[Value]) -> String {
    items.iter().map(|e| format!("data: {e}\r\n\r\n")).collect()
}

async fn sse(body: String) -> (String, JoinHandle<Request>) {
    serve("200 OK", "text/event-stream; charset=UTF-8", body).await
}

fn tool() -> Value {
    json!({"type":"function","function":{"name":"echo","description":"repeat","parameters":{"type":"object"}}})
}

fn history() -> Vec<Value> {
    vec![
        json!({"role":"system","content":"system"}),
        json!({"role":"user","content":"hello"}),
    ]
}

#[tokio::test]
async fn chat_fragmented_unicode_parallel_tools_and_no_reasoning_output() {
    let body = String::from(": heartbeat\r\n\r\n")
        + &events(&[
            json!({"choices":[{"delta":{"reasoning_content":"hidden!"}}]}),
            json!({"choices":[{"delta":{"content":"你好"}}]}),
            json!({"choices":[{"delta":{"tool_calls":[
                {"index":1,"id":"b","function":{"name":"ec","arguments":"{"}},
                {"index":0,"id":"a","function":{"name":"echo","arguments":"{\"x\":"}}
            ]}}]}),
            json!({"choices":[{"delta":{"tool_calls":[
                {"index":0,"function":{"arguments":"1}"}},
                {"index":1,"function":{"name":"ho","arguments":"}"}}
            ]}}]}),
        ])
        + "data: [DONE]\r\n\r\n";
    let (base, server) = sse(body).await;
    let models = Models::from_config(&json!({
        "base_url":base,"api_key":"dummy","model":"test","provider":"DeepSeek",
        "deepseek":{"thinking":"enabled","reasoning_effort":"high","server_tools":["read_url"]}
    }))
    .unwrap();
    let (tx, mut rx) = mpsc::channel(4);
    let msg = models.complete(history(), vec![tool()], tx).await.unwrap();
    assert_eq!(msg["content"], "你好");
    assert_eq!(rx.recv().await.unwrap(), "你好");
    assert!(rx.recv().await.is_none());
    assert!(!msg.to_string().contains("hidden!"));
    assert_eq!(msg["tool_calls"][0]["id"], "a");
    assert_eq!(msg["tool_calls"][0]["function"]["arguments"], "{\"x\":1}");
    assert_eq!(msg["tool_calls"][1]["function"]["name"], "echo");
    assert_eq!(msg["tool_calls"][1]["function"]["arguments"], "{}");
    let r = server.await.unwrap();
    assert!(r.headers.starts_with("POST /v1/chat/completions "));
    assert!(
        r.headers
            .to_lowercase()
            .contains("authorization: bearer dummy")
    );
    assert_eq!(r.json["tools"], json!([tool()]));
    assert_eq!(r.json["thinking"]["type"], "enabled");
    assert_eq!(r.json["stream"], true);
}

#[tokio::test]
async fn failover_has_independent_credentials_and_accepts_plain_json() {
    let (primary, one) = serve("503 Busy", "application/json", "access-key".to_owned()).await;
    let (backup, two) = serve(
        "200 OK",
        "application/json",
        json!({"choices":[{"message":{"content":"ok"}}]}).to_string(),
    )
    .await;
    let models = Models::from_config(
        &json!({"base_url":primary,"model":"a","api_key":"access-key",
        "fallback":{"enabled":true,"base_url":backup,"model":"b","stream":false}}),
    )
    .unwrap();
    let (tx, mut rx) = mpsc::channel(2);
    assert_eq!(
        models.complete(history(), vec![], tx).await.unwrap()["content"],
        "ok"
    );
    assert_eq!(rx.recv().await.unwrap(), "ok");
    let status = models.status();
    assert_eq!(status["providers"][0]["failures"], 1);
    assert_eq!(status["providers"][1]["failures"], 0);
    assert!(!status.to_string().contains("access-key"));
    assert!(one.await.unwrap().headers.contains("access-key"));
    let b = two.await.unwrap();
    assert!(!b.headers.contains("access-key"));
    assert_eq!(b.json["stream"], false);
    assert_eq!(b.json["model"], "b");
}

#[tokio::test]
async fn incomplete_text_or_tool_is_never_replayed() {
    for part in [
        json!({"content":"started"}),
        json!({"tool_calls":[{"index":0,"id":"1","function":{"name":"echo","arguments":"{"}}]}),
    ] {
        let (primary, server) = sse(events(&[json!({"choices":[{"delta":part}]})])).await;
        let (backup, second) = serve(
            "200 OK",
            "application/json",
            json!({"choices":[{"message":{"content":"wrong"}}]}).to_string(),
        )
        .await;
        let m=Models::from_config(&json!({"models":{"providers":[{"base_url":primary,"model":"a"},{"base_url":backup,"model":"b"}]}})).unwrap();
        let (tx, _rx) = mpsc::channel(2);
        let err = m.complete(history(), vec![], tx).await.unwrap_err();
        assert!(err.to_string().contains("without completion"));
        server.await.unwrap();
        assert!(!second.is_finished());
        second.abort();
    }
}

#[tokio::test]
async fn invalid_calls_fail_closed() {
    for bad in [
        json!([{"id":"one","function":{"name":"echo","arguments":"not-json"}}]),
        json!([{"id":"a","function":{"name":"echo","arguments":"{}"}},{"id":"a","function":{"name":"echo","arguments":"{}"}}]),
        json!([{"id":"one","function":{"name":"echo","arguments":"[]"}}]),
    ] {
        let (base, server) = sse(events(&[
            json!({"choices":[{"delta":{"tool_calls":bad},"finish_reason":"tool_calls"}]}),
        ]))
        .await;
        let m = Models::from_config(&json!({"base_url":base,"model":"m"})).unwrap();
        let (tx, _rx) = mpsc::channel(2);
        assert!(m.complete(vec![], vec![], tx).await.is_err());
        server.await.unwrap();
    }
}

#[tokio::test]
async fn responses_style_uses_full_final_output_and_emits_suffix_once() {
    let (base, server) = sse(events(&[
        json!({"type":"response.output_text.delta","delta":"A"}),
        json!({"type":"response.completed","response":{"status":"completed","output":[
            {"type":"message","content":[{"type":"output_text","text":"ABC"}]},
            {"type":"function_call","name":"echo","call_id":"call_1","arguments":"{}"}
        ]}}),
    ]))
    .await;
    let m=Models::from_config(&json!({"provider":"DeepSeek","api_style":"responses","model":"a","base_url":base,"max_tokens":33})).unwrap();
    let (tx, mut rx) = mpsc::channel(2);
    let mut messages = history();
    messages.push(json!({"role":"assistant","content":"","tool_calls":[{"id":"c","function":{"name":"echo","arguments":"{}"}}]}));
    messages.push(json!({"role":"tool","tool_call_id":"c","content":"42"}));
    let out = m.complete(messages, vec![tool()], tx).await.unwrap();
    assert_eq!(out["content"], "ABC");
    assert_eq!(out["tool_calls"][0]["id"], "call_1");
    assert_eq!(rx.recv().await.unwrap(), "A");
    assert_eq!(rx.recv().await.unwrap(), "BC");
    let r = server.await.unwrap();
    assert!(r.headers.starts_with("POST /responses "));
    assert_eq!(r.json["tools"][0]["name"], "echo");
    assert_eq!(r.json["instructions"], "system");
    assert_eq!(r.json["input"][1]["type"], "function_call");
    assert_eq!(r.json["input"][2]["type"], "function_call_output");
    assert_eq!(r.json["input"][2]["output"], "42");
    assert_eq!(r.json["max_output_tokens"], 33);
}

#[tokio::test]
async fn messages_style_groups_results_and_assembles_block_deltas() {
    let (base,server)=sse(events(&[
        json!({"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Hi!"}}),
        json!({"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"t1","name":"echo","input":{}}}),
        json!({"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{\"a\":1}"}}),
        json!({"type":"content_block_stop","index":1}),
        json!({"type":"message_stop"})
    ])).await;
    let m=Models::from_config(&json!({"provider":"DeepSeek","api_style":"messages","model":"a","base_url":base,"api_key":"testkey"})).unwrap();
    let (tx, _rx) = mpsc::channel(3);
    let mut messages = history();
    messages.push(json!({"role":"assistant","content":"","tool_calls":[
        {"id":"c1","function":{"name":"echo","arguments":"{}"}},
        {"id":"c2","function":{"name":"echo","arguments":"{}"}}
    ]}));
    messages.push(json!({"role":"tool","tool_call_id":"c1","content":"42"}));
    messages.push(json!({"role":"tool","tool_call_id":"c2","content":"43"}));
    let out = m.complete(messages, vec![tool()], tx).await.unwrap();
    assert_eq!(out["content"], "Hi!");
    assert_eq!(out["tool_calls"][0]["function"]["arguments"], "{\"a\":1}");
    let r = server.await.unwrap();
    assert!(r.headers.starts_with("POST /anthropic/v1/messages "));
    assert!(r.headers.to_lowercase().contains("x-api-key: testkey"));
    assert_eq!(r.json["system"], "system");
    assert_eq!(r.json["tools"][0]["input_schema"]["type"], "object");
    assert_eq!(r.json["messages"][1]["content"][0]["type"], "tool_use");
    assert_eq!(r.json["messages"][2]["content"][1]["tool_use_id"], "c2");
}

#[tokio::test]
async fn close_consumer_interrupts_stalled_http_without_health_penalty() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let base = format!("http://{}/v1", listener.local_addr().unwrap());
    let m = Models::from_config(&json!({"base_url":base,"model":"x"})).unwrap();
    let (tx, rx) = mpsc::channel(4);
    let cancel = async move {
        let (mut stream, _) = listener.accept().await.unwrap();
        request(&mut stream).await;
        drop(rx);
        assert_eq!(stream.read(&mut [0; 4]).await.unwrap(), 0);
    };
    timeout(Duration::from_secs(3), async {
        let (result, _) = tokio::join!(m.complete(vec![], vec![], tx), cancel);
        assert!(result.unwrap_err().to_string().contains("cancelled"));
    })
    .await
    .unwrap();
    assert_eq!(m.status()["providers"][0]["failures"], 0);
}

#[tokio::test]
async fn failures_cool_down_and_errors_hide_secrets() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let base = format!("http://{}/hidden-host-path", listener.local_addr().unwrap());
    let m = Models::from_config(&json!({"base_url":base,"model":"x","api_key":"secret"})).unwrap();
    let server = tokio::spawn(async move {
        for _ in 0..3 {
            let (mut stream, _) = listener.accept().await.unwrap();
            request(&mut stream).await;
            stream
                .write_all(
                    b"HTTP/1.1 401 Denied\r\nConnection: close\r\nContent-Length: 6\r\n\r\nsecret",
                )
                .await
                .unwrap();
        }
    });
    for _ in 0..3 {
        let (tx, _rx) = mpsc::channel(2);
        let err = m.complete(history(), vec![], tx).await.unwrap_err();
        assert_eq!(err.to_string(), "model HTTP 401");
    }
    server.await.unwrap();
    assert_eq!(m.status()["providers"][0]["cooling_down"], true);
    let (tx, _rx) = mpsc::channel(2);
    assert_eq!(
        m.complete(history(), vec![], tx)
            .await
            .unwrap_err()
            .to_string(),
        "all models cooling down"
    );
}

#[test]
fn invalid_configs_and_offline_mode() {
    for invalid in [
        json!({"model":"m","base_url":"file:///tmp"}),
        json!({"model":"m","base_url":"https://host/v1?key=secret"}),
        json!({"model":"m","base_url":"https://host/v1","api_key":"a\nb"}),
        json!({"model":"m","base_url":"https://host/v1","timeout":0}),
        json!({"models":{"providers":[{"model":""}]}}),
    ] {
        assert!(Models::from_config(&invalid).is_err());
    }
    assert_eq!(
        Models::from_config(&json!({})).unwrap().status()["configured"],
        false
    );
}
