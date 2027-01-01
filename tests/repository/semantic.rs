//! Exercise the real rust-analyzer process and namespace boundaries. The
//! ordinary repository tests deliberately do not require a language server.
use super::*;

const METHODS: &str = r#"pub struct Fee;
impl Fee { pub fn count(&self)->i32 { 41 } }
pub struct Tax;
impl Tax { pub fn count(&self)->i32 { 5 } }
pub fn invoice(x:Fee) ->i32 { /*中文😀*/ x.count() }
pub fn receipt(x:Tax) ->i32 { x.count() }
"#;

fn query(root: &Path, v: &Value) -> std::process::Output {
    Command::new(env!("CARGO_BIN_EXE_clavis-repo"))
        .env("TOKIO_WORKER_THREADS", "2")
        .arg("--semantic")
        .arg(root)
        .arg(v.to_string())
        .output()
        .unwrap()
}
fn get(root: &Path, q: Value) -> Value {
    let output = query(root, &q);
    assert!(output.status.success(), "{q} {output:?}");
    let result: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(result["engine"], "rust-analyzer");
    assert_eq!(result["read_only"], true);
    result["items"].clone()
}
fn typed() -> TempDir {
    let tmp = checkout();
    let dir = tmp.path();
    fs::write(dir.join("src/lib.rs"), METHODS).unwrap();
    fs::write(
        dir.join("Cargo.toml"),
        "[package]\nname='invoices'\nedition='2024'\n",
    )
    .unwrap();
    // Cargo and rust-analyzer configuration from the checkout are never loaded.
    fs::write(dir.join("build.rs"), "compile_error!(\"must not run\");").unwrap();
    fs::write(dir.join("rust-project.json"), "invalid").unwrap();
    git(
        dir,
        &["add", "src", "Cargo.toml", "build.rs", "rust-project.json"],
    );
    git(dir, &["commit", "-qm", "methods"]);
    tmp
}

#[test]
fn semantic_engine_must_be_configured_by_host() {
    let tmp = checkout();
    for value in [None, Some("rust-analyzer")] {
        let mut cmd = Command::new(env!("CARGO_BIN_EXE_clavis-repo"));
        cmd.env_remove("CLAVIS_RUST_ANALYZER")
            .env("TOKIO_WORKER_THREADS", "2");
        if let Some(s) = value {
            cmd.env("CLAVIS_RUST_ANALYZER", s);
        }
        let out = cmd
            .arg("--semantic")
            .arg(tmp.path())
            .arg(r#"{"action":"definition","path":"src/calc.rs","line":1,"column":14}"#)
            .output()
            .unwrap();
        assert!(!out.status.success() && out.stdout.is_empty());
    }
}

#[test]
#[ignore = "requires CLAVIS_RUST_ANALYZER, Linux namespaces and Bubblewrap"]
fn typed_calls_use_receiver_unicode_position_and_committed_source() {
    let tmp = typed();
    let dir = tmp.path();
    fs::write(dir.join("src/lib.rs"), "// dirty").unwrap();
    let col = METHODS
        .lines()
        .nth(4)
        .unwrap()
        .split_once("count")
        .unwrap()
        .0
        .chars()
        .count()
        + 1;
    let q = |act: &str| json!({"action":act,"path":"src/lib.rs","line":5,"column":col});
    let def = get(dir, q("definition"));
    assert_eq!(def[0]["line"], 2, "{def}");
    assert_eq!(def[0]["text"], "count");
    let refs = get(dir, q("references"));
    assert_eq!(refs.as_array().unwrap().len(), 2);
    assert!(
        refs.as_array()
            .unwrap()
            .iter()
            .any(|r| r["line"] == 5 && r["column"] == col)
    );
    let callers = get(dir, q("callers"));
    assert_eq!(callers[0]["text"], "invoice", "{callers}");
    let mut rename = q("rename_preview");
    rename["new_name"] = json!("quantity");
    let hits = get(dir, rename.clone());
    assert_eq!(hits.as_array().unwrap().len(), 2);
    assert!(
        hits.as_array()
            .unwrap()
            .iter()
            .all(|h| h["new_text"] == "quantity" && (h["line"] == 2 || h["line"] == 5))
    );
    rename["limit"] = json!(1);
    assert!(!query(dir, &rename).status.success());
    assert_eq!(
        fs::read_to_string(dir.join("src/lib.rs")).unwrap(),
        "// dirty"
    );
    assert_eq!(
        git(dir, &["status", "--porcelain"]),
        "M notes\n M src/lib.rs"
    );
}

#[test]
#[ignore = "requires CLAVIS_RUST_ANALYZER, Linux namespaces and Bubblewrap"]
fn path_alias_crosses_packages_and_external_inputs_are_rejected() {
    let tmp = typed();
    let dir = tmp.path();
    fs::create_dir_all(dir.join("consumer/src")).unwrap();
    fs::write(dir.join("consumer/Cargo.toml"),"[package]\nname='consumer'\nedition='2021'\n[dependencies]\nshop={path='..',package='invoices'}").unwrap();
    fs::write(
        dir.join("consumer/src/lib.rs"),
        "pub fn use_fee(x:shop::Fee) ->i32 { x.count() }\n",
    )
    .unwrap();
    git(dir, &["add", "consumer"]);
    git(dir, &["commit", "-qm", "client"]);
    let mut q = json!({"action":"definition","path":"consumer/src/lib.rs","line":1,"column":39});
    let sites = get(dir, q.clone());
    assert_eq!(sites[0]["path"], "src/lib.rs", "{sites}");
    assert_eq!(sites[0]["line"], 2);
    q["path"] = json!("../src/lib.rs");
    assert!(!query(dir, &q).status.success());
    q["path"] = json!("src/link.rs");
    assert!(!query(dir, &q).status.success());
    q["path"] = json!("consumer/src/lib.rs");
    q["program"] = json!("/bin/false");
    assert!(!query(dir, &q).status.success());
}

#[test]
#[ignore = "requires CLAVIS_RUST_ANALYZER, Linux namespaces and Bubblewrap"]
fn agent_reuses_and_invalidates_semantic_server_after_approved_patch() {
    let tmp = checkout();
    let dir = tmp.path();
    let cmd = command(dir, "--stdio", "src/calc.rs");
    let path = dir.join("job.json");
    let mut job: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    job["semantic"] = json!(true);
    fs::write(path, job.to_string()).unwrap();
    let mut host = Session::spawn(cmd);
    let q = json!({"action":"hover","path":"src/calc.rs","line":1,"column":14});
    for (id, reused) in [("first", false), ("second", true)] {
        host.step(id, "rust_semantic", q.clone());
        let out = host.output();
        assert_eq!(out["reused"], reused, "{out}");
        assert!(out["items"][0]["text"].as_str().unwrap().contains("answer"));
    }
    host.edit(
        json!([{"path":"src/calc.rs","old_text":"41","new_text":"42 }\npub fn added()->i32 { 42"}]),
    );
    let ticket = host.event("approval.request");
    host.send(json!({"approve":ticket["ticket"]}));
    assert_eq!(host.output()["verified"], true);
    host.step(
        "after",
        "rust_semantic",
        json!({"action":"definition","path":"src/calc.rs","line":2,"column":9}),
    );
    let out = host.output();
    assert_eq!(out["reused"], false, "{out}");
    assert_eq!(out["items"][0]["text"], "added");
    assert_eq!(out["items"][0]["editable"], true);
    host.step("check", "run_command", json!({"name":"rust_check"}));
    host.event("approval.request");
    host.send(json!({"approve":"wrong-ticket"}));
    host.finish(Some("host rejected action"));
    assert_eq!(fs::read_to_string(dir.join("src/calc.rs")).unwrap(), SOURCE);
}
