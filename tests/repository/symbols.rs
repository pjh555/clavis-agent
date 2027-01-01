use super::*;

fn run(root: &Path, q: &Value) -> std::process::Output {
    Command::new(env!("CARGO_BIN_EXE_clavis-repo"))
        .env("TOKIO_WORKER_THREADS", "2")
        .arg("--query")
        .arg(root)
        .arg(q.to_string())
        .output()
        .unwrap()
}
fn query(root: &Path, q: Value) -> Value {
    let reply = run(root, &q);
    assert!(reply.status.success(), "{reply:?}");
    serde_json::from_slice(&reply.stdout).unwrap()
}

fn repo() -> TempDir {
    let tmp = checkout();
    let root = tmp.path();
    fs::write(root.join("Cargo.toml"), "[package]\nname='rust-shop'\n").unwrap();
    fs::write(
        root.join("src/lib.rs"),
        r#"
mod calc;
use crate::calc::{answer as fee};
fn invoice()->i32 { fee() }
fn total()->i32 { invoice() }
mod other { fn answer(){} fn report(){answer()} }
fn test(){ assert_eq!(total(),41); }
struct Receipt;
impl Receipt {
    fn print(&self){ self.write(); }
    fn write(&self){ test(); }
}
fn any(x: T){ x.write() }
"#,
    )
    .unwrap();
    fs::write(root.join("src/broken.rs"), "fn incomplete(").unwrap();
    git(root, &["add", "Cargo.toml", "src"]);
    git(root, &["commit", "-qm", "symbols"]);
    fs::write(root.join("src/calc.rs"), "fn draft(){}").unwrap();
    fs::write(root.join("src/secret.rs"), "fn secret(){}").unwrap();
    tmp
}

#[test]
fn git_index_ignores_local_edits_untracked_files_and_links() {
    let tmp = repo();
    let root = tmp.path();
    let data = query(root, json!({"action":"definitions","query":"answer"}));
    assert_eq!(data["files"], 3);
    assert_eq!(data["parse_errors"], 1);
    assert_eq!(data["errors"][0]["path"], "src/broken.rs");
    assert_eq!(data["matching_definitions"], 2);
    assert_eq!(data["items"][0]["symbol"], "rust_shop::calc::answer");
    for q in ["draft", "secret"] {
        assert_eq!(
            query(root, json!({"action":"search","query":q}))["items"],
            json!([])
        );
    }
    assert_eq!(
        query(root, json!({"action":"search","query":"answer","limit":1}))["truncated"],
        true
    );
}

#[test]
fn alias_and_module_paths_do_not_mix_namesakes_or_follow_unknown_receivers() {
    let tmp = repo();
    let q = |a: &str, n: &str| query(tmp.path(), json!({"action":a,"query":n}));
    let sites = q("references", "calc::answer");
    assert_eq!(sites["items"].as_array().unwrap().len(), 2, "{sites}");
    let calls = q("callers", "calc::answer");
    assert_eq!(calls["items"][0]["spelling"], "fee");
    let graph = q("impact", "calc::answer");
    assert_eq!(graph["items"].as_array().unwrap().len(), 3, "{graph}");
    for (i, name) in ["invoice", "total", "test"].iter().enumerate() {
        assert_eq!(graph["items"][i]["caller"], format!("rust_shop::{name}"));
        assert_eq!(graph["items"][i]["depth"], i + 1);
    }
    let methods = q("callers", "write");
    assert_eq!(methods["items"][0]["target"], "rust_shop::Receipt::write");
    assert_eq!(methods["items"][1]["resolution"], "candidate");
    assert!(methods["items"][1]["target"].is_null());
    assert_eq!(q("impact", "write")["items"].as_array().unwrap().len(), 1);
    assert_eq!(
        q("callees", "invoice")["items"][0]["target"],
        "rust_shop::calc::answer"
    );
    assert_eq!(
        q("callers", "other::answer")["items"][0]["caller"],
        "rust_shop::other::report"
    );
}

#[test]
fn ambiguous_impact_and_invalid_bounds_fail_closed() {
    let tmp = repo();
    for q in [
        json!({"action":"impact","query":"answer"}),
        json!({"action":"search","query":"test","limit":51}),
        json!({"action":"impact","query":"total","depth":0}),
        json!({"action":"search","query":"test","root":"/tmp"}),
    ] {
        assert!(!run(tmp.path(), &q).status.success());
    }
}

#[test]
fn agent_reads_selected_files_and_reindexes_only_the_approved_edit() {
    let tmp = checkout();
    let mut host = Session::start(tmp.path());
    host.step(
        "lookup",
        "rust_symbols",
        json!({"action":"definitions","query":"answer"}),
    );
    let data = host.output();
    assert_eq!(data["items"][0]["symbol"], "crate::calc::answer", "{data}");
    assert_eq!(data["parsed"], 2);
    host.step(
        "lookup_again",
        "rust_symbols",
        json!({"action":"references","query":"answer"}),
    );
    assert_eq!(host.output()["reused"], 2);
    host.edit(json!([{"path":"src/calc.rs","old_text":"41","new_text":"42 }\nfn added() {"}]));
    let approval = host.event("approval.request");
    host.send(json!({"approve":approval["ticket"]}));
    assert_eq!(host.output()["verified"], true);
    host.step(
        "refresh",
        "rust_symbols",
        json!({"action":"definitions","query":"added"}),
    );
    let data = host.output();
    assert_eq!(data["parsed"], 1);
    assert_eq!(data["reused"], 1);
    assert_eq!(data["items"][0]["symbol"], "crate::calc::added");
    host.step("check", "run_command", json!({"name":"rust_check"}));
    host.event("approval.request");
    host.send(json!({"approve":"wrong-ticket"}));
    host.finish(Some("host rejected action"));
    assert_eq!(
        fs::read_to_string(tmp.path().join("src/calc.rs")).unwrap(),
        SOURCE
    );
}

#[test]
fn impact_follows_reexports_across_crates_and_stops_at_cycles() {
    let tmp = checkout();
    let root = tmp.path();
    fs::write(root.join("Cargo.toml"), "[package]\nname='shop'\n").unwrap();
    fs::write(root.join("src/lib.rs"),"mod calc; pub use crate::calc::answer as price; pub use crate::loop2 as loop1; pub use crate::loop1 as loop2;").unwrap();
    fs::create_dir_all(root.join("client/src")).unwrap();
    fs::write(root.join("client/Cargo.toml"), "[package]\nname='client'\n").unwrap();
    fs::write(
        root.join("client/src/lib.rs"),
        "use shop::{price as total, loop1}; fn render(){ total(); loop1(); }",
    )
    .unwrap();
    git(root, &["add", "Cargo.toml", "src", "client"]);
    git(root, &["commit", "-qm", "alias"]);
    let result = query(
        root,
        json!({"action":"impact","query":"shop::calc::answer"}),
    );
    assert_eq!(result["items"][0]["caller"], "client::render", "{result}");
    let result = query(root, json!({"action":"callees","query":"render"}));
    assert_eq!(result["items"][1]["resolution"], "candidate");
}
