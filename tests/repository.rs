//! Exercise the real Git and JSONL boundaries. Only model answers are scripted.
use serde_json::{Value, json};
use std::{
    fs,
    io::{BufRead, BufReader, Write},
    os::unix::fs::symlink,
    path::Path,
    process::{Child, ChildStdout, Command, Stdio},
};
use tempfile::{TempDir, tempdir};

const SOURCE: &str = "pub const fn answer() -> i32 { 41 }\n";
const CHECK: &str = "mod calc; const _: () = assert!(calc::answer() == 42);\n";

fn git(root: &Path, args: &[&str]) -> String {
    let output = Command::new("/usr/bin/git")
        .current_dir(root)
        .env_clear()
        .env("HOME", root)
        .env("PATH", "/usr/bin:/bin")
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .args([
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
        ])
        .args(args)
        .output()
        .unwrap();
    assert!(output.status.success(), "{args:?} {output:?}");
    String::from_utf8(output.stdout).unwrap().trim().to_owned()
}

fn checkout() -> TempDir {
    let tmp = tempdir().unwrap();
    let root = tmp.path();
    git(root, &["init", "-q"]);
    fs::create_dir(root.join("src")).unwrap();
    fs::write(root.join("src/lib.rs"), CHECK).unwrap();
    fs::write(root.join("src/calc.rs"), SOURCE).unwrap();
    fs::write(root.join("notes"), "initial").unwrap();
    symlink("calc.rs", root.join("src/link.rs")).unwrap();
    git(root, &["add", "src", "notes"]);
    git(root, &["commit", "-qm", "fixture"]);
    fs::write(root.join("notes"), "unrelated draft").unwrap();
    tmp
}

fn command(root: &Path, mode: &str, source: &str) -> Command {
    let job = json!({"root":root,"goal":"Return 42 and keep assertions intact",
        "inputs":["src/lib.rs",source],"editable":[source],"entry":"src/lib.rs",
        "edition":"2024","sandbox":"seccomp_rustc"});
    let path = root.join("job.json");
    fs::write(&path, job.to_string()).unwrap();
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_clavis-repo"));
    cmd.env("TOKIO_WORKER_THREADS", "2").arg(mode).arg(path);
    cmd
}

#[test]
fn inspection_requires_selected_worktree_and_index_to_match_head() {
    let tmp = checkout();
    let root = tmp.path();
    let inspect = || command(root, "--inspect", "src/calc.rs").output().unwrap();
    let ok = inspect();
    assert!(ok.status.success(), "{ok:?}");
    let info: Value = serde_json::from_slice(&ok.stdout).unwrap();
    assert_eq!(info["type"], "inspection");
    assert_eq!(info["commit"], git(root, &["rev-parse", "HEAD"]));
    assert_eq!(info["editable"], json!(["src/calc.rs"]));
    fs::write(root.join("src/calc.rs"), "// work in progress").unwrap();
    assert!(!inspect().status.success());
    git(root, &["add", "src/calc.rs"]);
    fs::write(root.join("src/calc.rs"), SOURCE).unwrap();
    let staged = inspect();
    assert!(!staged.status.success());
    assert!(String::from_utf8_lossy(&staged.stderr).contains("index differs"));
}

#[test]
fn inspection_rejects_untracked_noncanonical_and_linked_files() {
    let tmp = checkout();
    let root = tmp.path();
    fs::write(root.join("other.rs"), SOURCE).unwrap();
    let reject = |source| {
        let out = command(root, "--inspect", source).output().unwrap();
        assert!(
            !out.status.success() && out.stdout.is_empty(),
            "{source}: {out:?}"
        );
    };
    for source in [
        "other.rs",
        "../outside.rs",
        "src/../src/calc.rs",
        "src//calc.rs",
        "src/link.rs",
        "/etc/hosts",
        ".git/config",
    ] {
        reject(source);
    }
    // A substituted parent symlink must fail even when its destination
    // stays inside the checkout and every selected byte is identical.
    fs::rename(root.join("src"), root.join("alias")).unwrap();
    symlink("alias", root.join("src")).unwrap();
    reject("src/calc.rs");
}

struct Session {
    child: Child,
    out: BufReader<ChildStdout>,
}

impl Session {
    fn start(root: &Path) -> Self {
        Self::spawn(command(root, "--stdio", "src/calc.rs"))
    }

    fn spawn(command: Command) -> Self {
        let mut host = Self::connect(command);
        host.event("model.request");
        host
    }

    fn connect(mut command: Command) -> Self {
        let mut child = command
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        let out = BufReader::new(child.stdout.take().unwrap());
        Self { child, out }
    }

    fn send(&mut self, msg: Value) {
        writeln!(self.child.stdin.as_mut().unwrap(), "{msg}").unwrap();
    }

    fn event(&mut self, expected: &str) -> Value {
        let mut line = String::new();
        self.out.read_line(&mut line).unwrap();
        if line.is_empty() {
            let mut reason = String::new();
            std::io::Read::read_to_string(self.child.stderr.as_mut().unwrap(), &mut reason)
                .unwrap();
            panic!("expected {expected}, received EOF: {reason}");
        }
        let event: Value = serde_json::from_str(&line).unwrap();
        assert_eq!(event["type"], expected, "{event}");
        event
    }

    fn step(&mut self, id: &str, tool: &str, arguments: Value) {
        let plan = json!({"steps":[{"id":id,"tool":tool,"arguments":arguments}]});
        self.send(
            json!({"role":"assistant","content":null,"tool_calls":[{"type":"function","id":id,
            "function":{"name":"submit_plan","arguments":plan.to_string()}}]}),
        );
    }

    fn output(&mut self) -> Value {
        let model = self.event("model.request");
        let last = model["messages"].as_array().unwrap().last().unwrap();
        assert_eq!(last["role"], "tool");
        let result: Value = serde_json::from_str(last["content"].as_str().unwrap()).unwrap();
        assert_eq!(result["results"][0]["state"], "completed", "{result}");
        result["results"][0]["output"].clone()
    }

    fn edit(&mut self, edits: Value) {
        self.step("read", "read_file", json!({"path":"src/calc.rs"}));
        assert_eq!(self.output()["text"], SOURCE);
        self.step("preview", "preview_patch_set", json!({"edits":edits}));
        let base = self.output()["base"].as_str().unwrap().to_owned();
        self.step(
            "apply",
            "apply_patch_set",
            json!({"edits":edits,"base":base}),
        );
    }

    fn finish(mut self, error: Option<&str>) {
        // Closing the input ensures an unexpected extra request cannot hang.
        drop(self.child.stdin.take());
        let mut extra = String::new();
        std::io::Read::read_to_string(&mut self.out, &mut extra).unwrap();
        let result = self.child.wait_with_output().unwrap();
        assert!(extra.is_empty(), "unexpected host events: {extra}");
        assert_eq!(result.status.success(), error.is_none(), "{result:?}");
        if let Some(message) = error {
            assert!(
                String::from_utf8_lossy(&result.stderr).contains(message),
                "{result:?}"
            );
        }
    }
}

fn edit() -> Value {
    json!([{"path":"src/calc.rs","old_text":"41","new_text":"42"}])
}

#[test]
fn mixed_batch_cannot_alter_a_protected_check() {
    let tmp = checkout();
    let mut host = Session::start(tmp.path());
    let mut edits = edit();
    edits
        .as_array_mut()
        .unwrap()
        .push(json!({"path":"src/lib.rs","old_text":"42","new_text":"41"}));
    host.edit(edits);
    host.finish(Some("edit outside approved file set"));
    assert_eq!(
        fs::read_to_string(tmp.path().join("src/lib.rs")).unwrap(),
        CHECK
    );
}

#[test]
fn invalid_approval_ticket_cannot_export() {
    let tmp = checkout();
    let mut host = Session::start(tmp.path());
    host.edit(edit());
    assert_eq!(
        host.event("approval.request")["action"]["tool"],
        "apply_patch_set"
    );
    host.send(json!({"approve":"wrong-ticket"}));
    host.finish(Some("host rejected action"));
    assert_eq!(
        fs::read_to_string(tmp.path().join("src/calc.rs")).unwrap(),
        SOURCE
    );
}

fn verified_change(root: &Path) -> Session {
    let mut host = Session::start(root);
    host.edit(edit());
    let patch = host.event("approval.request");
    assert_eq!(patch["action"]["arguments"]["edits"], edit());
    assert_eq!(patch["commit"], git(root, &["rev-parse", "HEAD"]));
    host.send(json!({"approve":patch["ticket"]}));
    assert_eq!(host.output()["verified"], true);
    host.step("check", "run_command", json!({"name":"rust_check"}));
    let check = host.event("approval.request");
    assert_ne!(patch["ticket"], check["ticket"]);
    assert_eq!(check["action"]["sandbox"], "seccomp_rustc");
    assert_eq!(check["action"]["profile"]["check_only"], true);
    assert_eq!(
        check["action"]["profile"]["snapshot"],
        json!(["src/lib.rs", "src/calc.rs"])
    );
    host.send(json!({"approve":check["ticket"]}));
    let receipt = host.output();
    assert_eq!(receipt["exit_code"], 0, "{receipt}");
    assert_eq!(receipt["verified"], true);
    host.send(json!({"role":"assistant","content":"Changed answer to 42. rust_check passed."}));
    let review = host.event("model.request");
    assert!(
        review["messages"][0]["content"]
            .as_str()
            .unwrap()
            .starts_with("CLAVIS_GOAL_REVIEW_V1")
    );
    host
}

fn accept(host: &mut Session) {
    let answer = json!({"decision":"accept","effect":"mutate",
        "evidence":["1:read","2:preview","3:apply","4:check"],"reason":"The changed constant passes the original check."});
    host.send(json!({"role":"assistant","content":answer.to_string()}));
}

#[test]
#[ignore = "requires rustc and setpriv with --seccomp-filter"]
fn approved_changes_round_trip_through_git_without_editing_checkout() {
    let tmp = checkout();
    let root = tmp.path();
    let before = git(root, &["diff", "HEAD"]);
    let mut host = verified_change(root);
    accept(&mut host);
    let result = host.event("result");
    host.finish(None);
    assert_eq!(result["report"]["status"], "succeeded");
    assert_eq!(result["changed"], json!(["src/calc.rs"]));
    assert_eq!(result["commit"], git(root, &["rev-parse", "HEAD"]));
    assert_eq!(git(root, &["diff", "HEAD"]), before);
    assert_eq!(git(root, &["diff", "--cached"]), "");
    fs::write(root.join("change.patch"), result["patch"].as_str().unwrap()).unwrap();
    git(root, &["apply", "--check", "change.patch"]);
    git(root, &["apply", "change.patch"]);
    assert_eq!(
        fs::read_to_string(root.join("src/calc.rs")).unwrap(),
        SOURCE.replace("41", "42")
    );
    assert_eq!(fs::read_to_string(root.join("src/lib.rs")).unwrap(), CHECK);
    assert_eq!(
        fs::read_to_string(root.join("notes")).unwrap(),
        "unrelated draft"
    );
}

#[test]
#[ignore = "requires rustc and setpriv with --seccomp-filter"]
fn newer_commit_invalidates_already_verified_changes() {
    let tmp = checkout();
    let mut host = verified_change(tmp.path());
    git(
        tmp.path(),
        &["commit", "--allow-empty", "-qm", "concurrent advance"],
    );
    accept(&mut host);
    host.finish(Some("HEAD changed during task"));
    assert_eq!(
        fs::read_to_string(tmp.path().join("src/calc.rs")).unwrap(),
        SOURCE
    );
}

#[test]
#[ignore = "requires rustc and setpriv with --seccomp-filter"]
fn concurrent_user_edit_is_preserved_and_suppresses_export() {
    let tmp = checkout();
    let mut host = verified_change(tmp.path());
    let path = tmp.path().join("src/calc.rs");
    fs::write(&path, "// concurrent edit").unwrap();
    accept(&mut host);
    host.finish(Some("worktree differs from HEAD"));
    assert_eq!(fs::read_to_string(path).unwrap(), "// concurrent edit");
}

#[path = "repository/cargo.rs"]
mod cargo;

#[path = "repository/symbols.rs"]
mod symbols;

#[path = "repository/semantic.rs"]
mod semantic;

#[test]
#[ignore = "requires Linux namespaces, seccomp, Bubblewrap, GCC and Cargo"]
fn worktree_repairs_and_exhaustion_preserve_user_checkout() {
    let tmp = tempdir().unwrap();
    let root = tmp.path();
    git(root, &["init", "-q"]);
    fs::create_dir(root.join("src")).unwrap();
    fs::write(
        root.join("Cargo.toml"),
        "[package]\nname='demo'\nversion='1.0.0'\nedition='2021'\n",
    )
    .unwrap();
    fs::write(
        root.join("Cargo.lock"),
        "version = 4\n[[package]]\nname='demo'\nversion='1.0.0'\n",
    )
    .unwrap();
    fs::write(root.join("src/lib.rs"), "pub fn answer()->u32{41}\n").unwrap();
    fs::write(root.join("src/other.rs"), "pub fn other(){}\n").unwrap();
    git(root, &["add", "."]);
    git(root, &["commit", "-qm", "initial"]);
    let head = git(root, &["rev-parse", "HEAD"]);
    let mut job = json!({"root":root,"commit":head,"goal":"fix answer","discover_rust":true,
        "editable":["src/lib.rs"],"sandbox":"isolated_cargo","worktree":{"repairs":1,
        "targets":{"src/lib.rs":{"anchor":"41","replace":true,"instruction":"return 42"}}}});

    for final_value in ["40", "42", "pub fn answer()->u32{42}"] {
        let automatic = final_value.starts_with("pub");
        if automatic {
            job["editable"] = json!(["src/other.rs", "src/lib.rs"]);
            job["worktree"] = json!({"repairs":2,"select_functions":true,"explore":true});
        }
        fs::write(root.join("job.json"), job.to_string()).unwrap();
        let status = git(root, &["status", "--porcelain"]);
        let session = tempdir().unwrap();
        let start = || {
            let mut command = Command::new(env!("CARGO_BIN_EXE_clavis-repo"));
            if automatic {
                command.arg("--session").arg(session.path().join("state"));
            }
            command
                .args(["--worktree", "-"])
                .arg(root.join("job.json"))
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::piped())
                .spawn()
                .unwrap()
        };
        let runtime = session.path().join("state/runtime");
        let history = || {
            let app = clavis_agent::Harness::open(&runtime, json!({}), vec![], None).unwrap();
            app.thread("worktree-checks").unwrap()["turns"].clone()
        };
        if automatic {
            let mut interrupted = start();
            for reply in [r#"{"search":"answer"}"#, r#"{"read":0}"#, "[0,0]", "[0]"] {
                writeln!(
                    interrupted.stdin.as_mut().unwrap(),
                    "{}",
                    json!({"role":"assistant","content":reply})
                )
                .unwrap();
            }
            let out = interrupted.wait_with_output().unwrap();
            assert!(!out.status.success());
            assert!(String::from_utf8(out.stdout).unwrap().contains("edit_plan"));
            let first = history();
            assert_eq!(first[0]["items"][0]["status"], "succeeded");

            // Interrupt a resumed run while stdin remains open at the next inference.
            let mut child = start();
            let out = BufReader::new(child.stdout.take().unwrap());
            let mut host = Session { child, out };
            assert_eq!(host.event("session")["turns"], 4);
            for step in 0..4 {
                host.event("replayed");
                if step < 3 {
                    host.event("exploration");
                }
            }
            host.event("edit_plan");
            let start = host.event("tool.start");
            let end = host.event("tool.result");
            assert_eq!(start["item_id"], end["item_id"]);
            assert_eq!(host.event("cargo")["task_id"], start["task_id"]);
            host.event("model.request");
            assert!(
                Command::new("/bin/kill")
                    .arg("-TERM")
                    .arg(host.child.id().to_string())
                    .status()
                    .unwrap()
                    .success()
            );
            host.event("rolled_back");
            host.finish(Some("worktree terminated"));
            let resumed = history();
            assert_eq!(resumed[0], first[0]);
            assert_eq!(resumed[1]["items"][0]["id"], start["item_id"]);
            assert_ne!(resumed[0]["id"], resumed[1]["id"]);
            assert_eq!(git(root, &["worktree", "list"]).lines().count(), 1);
        }
        let mut child = start();
        let wrong = if automatic {
            "pub fn answer()->u32{43}"
        } else {
            "43"
        };
        for code in [
            if automatic {
                "#[test] fn clavis_acceptance(){assert_eq!(demo::missing(),42);}"
            } else {
                "#[test] fn clavis_acceptance(){assert!(demo::answer()>0);}"
            },
            "#[test] fn clavis_acceptance(){assert_eq!(demo::answer(),42);}",
            wrong,
        ]
        .into_iter()
        .chain(automatic.then_some(wrong))
        .chain([final_value])
        {
            writeln!(
                child.stdin.as_mut().unwrap(),
                "{}",
                json!({"role":"assistant","content":code})
            )
            .unwrap();
        }
        let out = child.wait_with_output().unwrap();
        let stdout = String::from_utf8(out.stdout).unwrap();
        assert!(
            stdout.contains("test_rejected"),
            "{stdout} {}",
            String::from_utf8_lossy(&out.stderr)
        );
        if automatic {
            assert_eq!(stdout.matches("replayed").count(), 4);
            assert!(stdout.contains("must compile and fail at runtime"));
            let events: Vec<Value> = stdout
                .lines()
                .map(|line| serde_json::from_str(line).unwrap())
                .collect();
            let i = events
                .iter()
                .position(|e| e["type"] == "repeated_edit")
                .unwrap();
            assert_eq!(events[i]["path"], "src/lib.rs");
            assert_eq!(events[i]["pass"], 1);
            assert_eq!(events[i + 1]["type"], "model.request");
            let retry = events[i + 1]["messages"].to_string();
            assert!(
                retry.contains("A repeated change failed") && !retry.contains("Previous attempt:")
            );
            // Two attempted edits reached Cargo. The duplicate created no extra operation.
            let turns = history();
            let states: Vec<_> = turns
                .as_array()
                .unwrap()
                .iter()
                .map(|t| t["items"][0]["status"].as_str().unwrap())
                .collect();
            assert_eq!(
                states,
                [
                    "succeeded",
                    "succeeded",
                    "succeeded",
                    "unverified",
                    "unverified",
                    "unverified",
                    "succeeded"
                ]
            );
        }
        let last: Value = serde_json::from_str(stdout.lines().last().unwrap()).unwrap();
        assert_eq!(
            out.status.success(),
            final_value != "40",
            "{stdout} {}",
            String::from_utf8_lossy(&out.stderr)
        );
        if final_value != "40" {
            assert_eq!(last["repairs"], if automatic { 2 } else { 1 });
            assert_eq!(last["changed"], json!(["src/lib.rs"]));
            assert!(!last["patch"].as_str().unwrap().contains("other.rs"));
            assert!(
                last["patch"]
                    .as_str()
                    .unwrap()
                    .contains("tests/clavis_acceptance.rs")
            );
        } else {
            assert_eq!(last["type"], "rolled_back");
            assert!(stdout.contains("diagnostic"));
        }
        assert_eq!(git(root, &["status", "--porcelain"]), status);
        assert_eq!(git(root, &["rev-parse", "HEAD"]), head);
        assert_eq!(git(root, &["worktree", "list"]).lines().count(), 1);
    }
}
