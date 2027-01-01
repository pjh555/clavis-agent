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

fn rename_job(dir: &Path, lib: &str, editable: Value, query: Value) -> Command {
    fs::write(dir.join("src/lib.rs"), lib).unwrap();
    git(dir, &["add", "src/lib.rs"]);
    git(dir, &["commit", "-qm", "rename fixture"]);
    let mut cmd = command(dir, "--rename", "src/calc.rs");
    let path = dir.join("job.json");
    let mut job: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    job["editable"] = editable;
    job["semantic"] = json!(true);
    fs::write(path, job.to_string()).unwrap();
    cmd.arg(query.to_string());
    cmd
}

fn approved(host: &mut Session, expected: &str) -> Value {
    let request = host.event("approval.request");
    assert_eq!(request["action"]["tool"], expected, "{request}");
    host.send(json!({"approve":request["ticket"]}));
    request
}

#[test]
#[ignore = "requires rust-analyzer and isolated rustc"]
fn rename_checks_cross_file_calls_without_touching_homonyms_or_checkout() {
    let tmp = checkout();
    let dir = tmp.path();
    let lib = "mod calc;\r\nfn answer()->i32 { 7 }\r\npub fn total()->i32 { /*😀*/ calc::answer()+calc::answer()+answer() }\r\n";
    let cmd = rename_job(
        dir,
        lib,
        json!(["src/calc.rs", "src/lib.rs"]),
        json!({"path":"src/calc.rs","line":1,"column":15,"new_name":"quantity"}),
    );
    let before = git(dir, &["diff", "HEAD"]);
    let mut host = Session::connect(cmd);
    let first = approved(&mut host, "run_command");
    let patch = approved(&mut host, "apply_patch_set");
    let edits = patch["action"]["arguments"]["edits"].as_array().unwrap();
    assert_eq!(edits.len(), 2);
    assert_eq!(
        edits[1]["new_text"],
        "pub fn total()->i32 { /*😀*/ calc::quantity()+calc::quantity()+answer() }\r\n"
    );
    let second = approved(&mut host, "run_command");
    assert_ne!(first["ticket"], second["ticket"]);
    let result = host.event("result");
    host.finish(None);
    assert_eq!(result["report"]["status"], "succeeded");
    assert_eq!(
        result["report"]["rename"],
        json!({"sites":3,"old_name":"answer","new_name":"quantity","inverse_verified":true})
    );
    assert_eq!(result["approvals"], json!({"checks":2,"patches":1}));
    assert_eq!(git(dir, &["diff", "HEAD"]), before);
    fs::write(dir.join("rename.patch"), result["patch"].as_str().unwrap()).unwrap();
    git(dir, &["apply", "--check", "rename.patch"]);
    git(dir, &["apply", "rename.patch"]);
    assert_eq!(
        fs::read_to_string(dir.join("src/lib.rs")).unwrap(),
        lib.replace("calc::answer", "calc::quantity")
    );
    assert_eq!(
        fs::read_to_string(dir.join("src/calc.rs")).unwrap(),
        SOURCE.replace("answer", "quantity")
    );
}

#[test]
#[ignore = "requires rust-analyzer and isolated rustc"]
fn rename_does_not_offer_a_partial_patch_for_protected_callers() {
    let tmp = checkout();
    let dir = tmp.path();
    let cmd = rename_job(
        dir,
        "mod calc; pub fn go()->i32 { calc::answer() }\n",
        json!(["src/calc.rs"]),
        json!({"path":"src/calc.rs","line":1,"column":15,"new_name":"quantity"}),
    );
    Session::connect(cmd).finish(Some("rename touches non-editable file"));
    assert_eq!(fs::read_to_string(dir.join("src/calc.rs")).unwrap(), SOURCE);
}

#[test]
#[ignore = "requires rust-analyzer and isolated rustc"]
fn rename_withholds_patch_when_new_name_is_shadowed_despite_successful_compile() {
    let tmp = checkout();
    let dir = tmp.path();
    let lib = "pub fn go()->i32 {\n    let a = 1;\n    let b = 2;\n    a + b\n}\n";
    let cmd = rename_job(
        dir,
        lib,
        json!(["src/lib.rs"]),
        json!({"path":"src/lib.rs","line":2,"column":9,"new_name":"b"}),
    );
    let mut host = Session::connect(cmd);
    approved(&mut host, "run_command");
    approved(&mut host, "apply_patch_set");
    approved(&mut host, "run_command");
    host.finish(Some("rename changed symbol bindings"));
    assert_eq!(fs::read_to_string(dir.join("src/lib.rs")).unwrap(), lib);
}

#[test]
#[ignore = "requires rust-analyzer and isolated rustc"]
fn rename_rejection_stops_after_baseline_and_never_exports() {
    let tmp = checkout();
    let dir = tmp.path();
    let cmd = rename_job(
        dir,
        "mod calc;\n",
        json!(["src/calc.rs"]),
        json!({"path":"src/calc.rs","line":1,"column":15,"new_name":"quantity"}),
    );
    let mut host = Session::connect(cmd);
    let first = approved(&mut host, "run_command");
    let patch = host.event("approval.request");
    assert_ne!(first["ticket"], patch["ticket"]);
    host.send(json!({"approve":first["ticket"]}));
    host.finish(Some("host rejected action"));
    assert_eq!(fs::read_to_string(dir.join("src/calc.rs")).unwrap(), SOURCE);
}

#[test]
#[ignore = "requires rust-analyzer and Linux namespaces"]
fn planner_gets_exact_read_only_rename_edits_and_passes_them_to_review() {
    let tmp = checkout();
    let dir = tmp.path();
    let consumer = "mod calc; pub fn value()->i32 { calc::answer() }\n";
    fs::write(dir.join("src/lib.rs"), consumer).unwrap();
    git(dir, &["add", "src/lib.rs"]);
    git(dir, &["commit", "-qm", "ordinary caller"]);
    let cmd = command(dir, "--stdio", "src/calc.rs");
    let job_path = dir.join("job.json");
    let mut job: Value = serde_json::from_slice(&fs::read(&job_path).unwrap()).unwrap();
    job["semantic"] = json!(true);
    job["editable"] = json!(["src/lib.rs", "src/calc.rs"]);
    fs::write(job_path, job.to_string()).unwrap();
    let mut host = Session::spawn(cmd);
    host.step("suggest","rust_semantic",json!({"action":"rename_edits","path":"src/calc.rs","line":1,"column":14,"new_name":"lookup"}));
    let output = host.output();
    assert_eq!(output["sites"], 2);
    assert_eq!(output["read_only"], true);
    assert_eq!(
        output["edits"][0]["new_text"],
        SOURCE.replace("answer", "lookup")
    );
    assert_eq!(
        output["edits"][1]["new_text"],
        consumer.replace("answer", "lookup")
    );
    host.edit(output["edits"].clone());
    let patch = host.event("approval.request");
    assert_eq!(patch["action"]["arguments"]["edits"], output["edits"]);
    host.send(json!({}));
    host.finish(Some("host rejected action"));
    assert_eq!(fs::read_to_string(dir.join("src/calc.rs")).unwrap(), SOURCE);
}

#[test]
#[ignore = "requires rust-analyzer and isolated rustc"]
fn rename_failed_compile_from_unresolved_macro_use_cannot_export() {
    // This analyzer has no sysroot macros. The original and final compiler
    // checks remain mandatory even when every reported reference was edited.
    let tmp = checkout();
    let dir = tmp.path();
    let lib = "mod calc; const _: () = assert!(calc::answer() == 41);\n";
    let cmd = rename_job(
        dir,
        lib,
        json!(["src/calc.rs"]),
        json!({"path":"src/calc.rs","line":1,"column":14,"new_name":"quantity"}),
    );
    let mut host = Session::connect(cmd);
    approved(&mut host, "run_command");
    approved(&mut host, "apply_patch_set");
    approved(&mut host, "run_command");
    let result = host.event("result");
    assert_ne!(result["report"]["status"], "succeeded");
    assert!(result.get("patch").is_none());
    host.finish(Some("goal not verified"));
    assert_eq!(fs::read_to_string(dir.join("src/calc.rs")).unwrap(), SOURCE);
}

#[test]
#[ignore = "requires rust-analyzer and isolated rustc"]
fn rename_failed_baseline_never_requests_write() {
    let tmp = checkout();
    let dir = tmp.path();
    let cmd = rename_job(
        dir,
        "mod calc; compile_error!(\"red\");\n",
        json!(["src/calc.rs"]),
        json!({"path":"src/calc.rs","line":1,"column":14,"new_name":"quantity"}),
    );
    let mut host = Session::connect(cmd);
    approved(&mut host, "run_command");
    let result = host.event("result");
    assert_ne!(result["report"]["status"], "succeeded");
    assert!(result.get("patch").is_none());
    host.finish(Some("goal not verified"));
}
