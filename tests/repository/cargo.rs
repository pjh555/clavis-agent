//! Real path dependencies. The test starts red, remains red after a bad
//! suggestion, then passes only after the corrected implementation.
use super::*;
const TARGET: &str = "packing/src/lib.rs";

fn workspace() -> TempDir {
    let d = tempdir().unwrap();
    let root = d.path();
    git(root, &["init", "-q"]);
    let files = [
        (
            "Cargo.toml",
            "[workspace]\nmembers=['packing','orders']\nresolver='2'\n",
        ),
        (
            "Cargo.lock",
            "version = 4\n[[package]]\nname='orders'\nversion='1.0.0'\ndependencies=['packing']\n[[package]]\nname='packing'\nversion='1.0.0'\n",
        ),
        (
            "packing/Cargo.toml",
            "[package]\nname='packing'\nversion='1.0.0'\nedition='2021'\n",
        ),
        (TARGET, "pub fn cases(n:u32)->u32 { n / 12 }\n"),
        (
            "orders/Cargo.toml",
            "[package]\nname='orders'\nversion='1.0.0'\nedition='2021'\n[dependencies]\npacking={path='../packing'}\n",
        ),
        ("orders/src/lib.rs", "pub use packing::cases;\n"),
        (
            "orders/tests/contract.rs",
            "#[test] fn cases_count() {assert_eq!(orders::cases(13),2);assert_eq!(orders::cases(u32::MAX),357913942);}\n",
        ),
        ("private.txt", "unrelated\n"),
        (".secrets/token.rs", "unrelated\n"),
    ];
    for (path, body) in files {
        let path = root.join(path);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, body).unwrap();
    }
    git(root, &["add", "."]);
    git(root, &["commit", "-qm", "two packages"]);
    d
}

fn job(root: &Path) -> Value {
    json!({"root":root,"goal":"Fix cases with no overflow","editable":[TARGET],"sandbox":"isolated_cargo","discover_rust":true})
}
fn run(root: &Path, mode: &str, body: Value) -> Command {
    let path = root.join("job.json");
    fs::write(&path, body.to_string()).unwrap();
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_clavis-repo"));
    cmd.env("TOKIO_WORKER_THREADS", "2").arg(mode).arg(path);
    cmd
}
#[test]
fn inspect_selected_packages_and_reverse_dependencies() {
    let d = workspace();
    let root = d.path();
    fs::write(root.join("private.txt"), "not selected").unwrap();
    let out = run(root, "--inspect", job(root)).output().unwrap();
    assert!(out.status.success(), "{out:?}");
    let result: Value = serde_json::from_slice(&out.stdout).unwrap();
    let graph = &result["workspace"];
    assert_eq!(graph["packages"]["orders"]["local"], json!(["packing"]));
    assert_eq!(graph["packages"]["packing"]["affected"], true);
    assert_eq!(graph["packages"]["orders"]["affected"], true);
    assert_eq!(graph["dependency_status"], "local_only");
    assert_eq!(result["inputs"].as_array().unwrap().len(), 7);
    let mut pinned = job(root);
    pinned["commit"] = result["commit"].clone();
    git(root, &["commit", "--allow-empty", "-qm", "advance"]);
    assert!(
        !run(root, "--inspect", pinned)
            .output()
            .unwrap()
            .status
            .success()
    );
}

#[test]
fn refuse_ambiguous_discovery_protected_tests_and_missing_lock() {
    let d = workspace();
    let root = d.path();
    for (field, value) in [
        ("inputs", json!(["Cargo.toml"])),
        ("editable", json!(["orders/tests/contract.rs"])),
        ("editable", json!(["Cargo.lock"])),
        ("entry", json!(TARGET)),
        ("vendor_dir", json!(root)),
    ] {
        let mut body = job(root);
        body[field] = value;
        assert!(
            !run(root, "--inspect", body)
                .output()
                .unwrap()
                .status
                .success(),
            "{field}"
        );
    }
    git(root, &["rm", "-q", "Cargo.lock"]);
    git(root, &["commit", "-qm", "missing lock"]);
    assert!(
        !run(root, "--inspect", job(root))
            .output()
            .unwrap()
            .status
            .success()
    );
}

#[test]
fn missing_vendor_or_git_deps_stop_before_first_model_call() {
    for (source, status) in [
        (
            "registry+https://github.com/rust-lang/crates.io-index",
            "vendor_required",
        ),
        ("git+https://example.invalid/project", "unsupported_source"),
    ] {
        let d = workspace();
        let root = d.path();
        let path = root.join("Cargo.lock");
        let mut text = fs::read_to_string(&path).unwrap();
        text.push_str(&format!(
            "\n[[package]]\nname='external'\nversion='1.0.0'\nsource='{source}'\n"
        ));
        fs::write(path, text).unwrap();
        git(root, &["commit", "-am", "external"]);
        let inspect = run(root, "--inspect", job(root)).output().unwrap();
        let info: Value = serde_json::from_slice(&inspect.stdout).unwrap();
        assert_eq!(info["workspace"]["dependency_status"], status);
        let output = run(root, "--stdio", job(root)).output().unwrap();
        assert!(output.stdout.is_empty() && !output.status.success());
    }
}

fn approve(host: &mut Session, name: &str) -> Value {
    let req = host.event("approval.request");
    assert_eq!(req["action"]["tool"], name);
    if name == "run_command" {
        assert_eq!(req["action"]["sandbox"], "isolated_cargo");
        assert_eq!(req["action"]["name"], "cargo_test");
    }
    host.send(json!({"approve":req["ticket"]}));
    let request = host.event("model.request");
    let last = request["messages"].as_array().unwrap().last().unwrap();
    assert_eq!(last["role"], "tool", "{last}");
    let result: Value = serde_json::from_str(last["content"].as_str().unwrap()).unwrap();
    result["results"][0]["output"].clone()
}
fn check(host: &mut Session, id: &str, success: bool) -> Value {
    host.step(id, "run_command", json!({"name":"cargo_test"}));
    let receipt = approve(host, "run_command");
    assert_eq!(
        receipt["snapshot"]["backend"], "isolated_cargo",
        "{receipt}"
    );
    assert_eq!(receipt["verified"], success, "{receipt}");
    assert_eq!(
        receipt["exit_code"],
        if success { 0 } else { 101 },
        "{receipt}"
    );
    receipt
}
fn patch(host: &mut Session, id: &str, from: &str, to: &str) {
    let edits = json!([{"path":TARGET,"old_text":from,"new_text":to}]);
    host.step(
        &format!("preview{id}"),
        "preview_patch_set",
        json!({"edits":edits}),
    );
    let base = host.output()["base"].clone();
    host.step(
        &format!("apply{id}"),
        "apply_patch_set",
        json!({"edits":edits,"base":base}),
    );
}

#[test]
#[ignore = "requires Linux user namespaces, Bubblewrap and a local Rust toolchain"]
fn no_write_approval_without_original_test() {
    let d = workspace();
    let mut host = Session::spawn(run(d.path(), "--stdio", job(d.path())));
    patch(&mut host, "one", "n / 12", "n.div_ceil(12)");
    host.finish(Some("run cargo_test on the original snapshot"));
}

#[test]
#[ignore = "requires Linux user namespaces, Bubblewrap and a local Rust toolchain"]
fn two_crate_failure_replan_retest_and_round_trip() {
    let d = workspace();
    let root = d.path();
    let mut host = Session::spawn(run(root, "--stdio", job(root)));
    let original = check(&mut host, "initial", false);
    assert!(
        original["stdout"].as_str().unwrap().contains("cases_count"),
        "{original}"
    );
    host.step("read", "read_file", json!({"path":TARGET}));
    assert!(host.output()["text"].as_str().unwrap().contains("n / 12"));
    patch(&mut host, "one", "n / 12", "(n + 11) / 12");
    assert_eq!(approve(&mut host, "apply_patch_set")["verified"], true);
    let overflow = check(&mut host, "retry", false);
    assert!(
        overflow["stdout"].as_str().unwrap().contains("overflow"),
        "{overflow}"
    );
    patch(&mut host, "two", "(n + 11) / 12", "n.div_ceil(12)");
    assert_eq!(approve(&mut host, "apply_patch_set")["verified"], true);
    let pass = check(&mut host, "final", true);
    assert_ne!(
        pass["snapshot"]["source_sha256"],
        original["snapshot"]["source_sha256"]
    );
    host.send(json!({"role":"assistant","content":"Fixed rounding and overflow. All workspace tests pass."}));
    let audit = host.event("model.request");
    let input: Value =
        serde_json::from_str(audit["messages"][1]["content"].as_str().unwrap()).unwrap();
    assert_eq!(
        input["failed_checks"].as_array().unwrap().len(),
        2,
        "{input}"
    );
    let evidence: Vec<_> = input["receipts"]
        .as_array()
        .unwrap()
        .iter()
        .map(|r| r["id"].clone())
        .collect();
    let review = json!({"decision":"accept","effect":"mutate","evidence":evidence,"reason":"The last command checked both crates after the final edit."});
    host.send(json!({"role":"assistant","content":review.to_string()}));
    let result = host.event("result");
    host.finish(None);
    assert_eq!(result["approvals"], json!({"checks":3,"patches":2}));
    assert_eq!(result["report"]["status"], "succeeded");
    assert_eq!(git(root, &["diff", "HEAD"]), "");
    assert!(!root.join("target").exists());
    let patch = result["patch"].as_str().unwrap();
    assert!(patch.contains("n.div_ceil(12)") && !patch.contains("n + 11"));
    fs::write(root.join("test.patch"), patch).unwrap();
    git(root, &["apply", "--check", "test.patch"]);
}

#[test]
fn omitted_integration_test_is_not_a_complete_snapshot() {
    let d = workspace();
    let root = d.path();
    let mut body = job(root);
    body["discover_rust"] = json!(false);
    body["inputs"] = json!([
        "Cargo.toml",
        "Cargo.lock",
        "packing/Cargo.toml",
        TARGET,
        "orders/Cargo.toml",
        "orders/src/lib.rs"
    ]);
    let out = run(root, "--inspect", body.clone()).output().unwrap();
    assert!(
        !out.status.success()
            && String::from_utf8_lossy(&out.stderr).contains("orders/tests/contract.rs")
    );
    body["inputs"]
        .as_array_mut()
        .unwrap()
        .push(json!("orders/tests/contract.rs"));
    assert!(
        run(root, "--inspect", body)
            .output()
            .unwrap()
            .status
            .success()
    );
}

#[test]
fn manifest_defined_checks_are_protected_across_package_boundaries() {
    let d = workspace();
    let root = d.path();
    let file = root.join("packing/Cargo.toml");
    let header = fs::read_to_string(&file).unwrap();
    for item in [
        "build='./src/lib.rs'",
        "[[test]]\nname='contract'\npath='../packing/src/lib.rs'",
        "[[bench]]\nname='bench'\npath='src/lib.rs'",
    ] {
        fs::write(&file, format!("{header}{item}\n")).unwrap();
        git(root, &["commit", "-am", "relocated checks"]);
        let out = run(root, "--inspect", job(root)).output().unwrap();
        assert!(
            !out.status.success()
                && String::from_utf8_lossy(&out.stderr).contains("cannot edit a declared")
        );
    }
}

#[test]
fn registry_dependency_with_same_name_is_not_a_local_edge() {
    let d = workspace();
    let root = d.path();
    let lock = root.join("Cargo.lock");
    let mut text = fs::read_to_string(&lock).unwrap().replace(
        "['packing']",
        "['packing 2.0.0 (registry+https://github.com/rust-lang/crates.io-index)']",
    );
    text.push_str("[[package]]\nname='packing'\nversion='2.0.0'\nsource='registry+https://github.com/rust-lang/crates.io-index'\n");
    fs::write(lock, text).unwrap();
    git(root, &["commit", "-am", "different packing"]);
    let out = run(root, "--inspect", job(root)).output().unwrap();
    let info: Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(info["workspace"]["packages"]["orders"]["affected"], false);
    assert_eq!(info["workspace"]["packages"]["orders"]["local"], json!([]));
}

#[test]
#[ignore = "requires rust-analyzer, isolated Cargo and Linux namespaces"]
fn rename_across_real_packages_keeps_external_api_and_runs_locked_contract_twice() {
    let d = workspace();
    let root = d.path();
    let consumer = "orders/src/lib.rs";
    fs::write(
        root.join(TARGET),
        "pub fn boxes(n:u32)->u32 { n.div_ceil(12) }\n",
    )
    .unwrap();
    fs::write(
        root.join(consumer),
        "pub fn cases(n:u32)->u32 { packing::boxes(n) }\n",
    )
    .unwrap();
    git(root, &["add", TARGET, consumer]);
    git(root, &["commit", "-qm", "preserve order API"]);
    let mut config = job(root);
    config["semantic"] = json!(true);
    config["editable"] = json!([TARGET, consumer]);
    let mut cmd = run(root, "--rename", config);
    cmd.arg(json!({"path":TARGET,"line":1,"column":8,"new_name":"units"}).to_string());
    let mut host = Session::connect(cmd);
    for name in ["run_command", "apply_patch_set", "run_command"] {
        let req = host.event("approval.request");
        assert_eq!(req["action"]["tool"], name, "{req}");
        if name == "run_command" {
            assert_eq!(req["action"]["name"], "cargo_test");
        } else {
            assert_eq!(
                req["action"]["arguments"]["edits"]
                    .as_array()
                    .unwrap()
                    .len(),
                2
            );
        }
        host.send(json!({"approve":req["ticket"]}));
    }
    let result = host.event("result");
    host.finish(None);
    assert_eq!(result["report"]["status"], "succeeded");
    assert_eq!(result["report"]["rename"]["inverse_verified"], true);
    assert_eq!(result["report"]["rename"]["sites"], 2);
    assert_eq!(result["approvals"], json!({"checks":2,"patches":1}));
    assert_eq!(git(root, &["diff", "HEAD"]), "");
    let patch = result["patch"].as_str().unwrap();
    assert!(patch.contains("packing::units(n)") && !patch.contains("contract.rs"));
    fs::write(root.join("rename.patch"), patch).unwrap();
    git(root, &["apply", "--check", "rename.patch"]);
}
