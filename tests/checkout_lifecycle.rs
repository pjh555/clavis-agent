//! Only the Rust source-selection request is reached. Killing a worker must
//! remove its private tree while leaving other active worktrees untouched.
use serde_json::{Value, json};
use std::{
    fs,
    io::{BufRead, BufReader},
    path::Path,
    process::{Command, Stdio},
    thread::sleep,
    time::Duration,
};

fn git(root: &Path, args: &[&str]) -> String {
    let out = Command::new("/usr/bin/git")
        .current_dir(root)
        .args([
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
        ])
        .args(args)
        .output()
        .unwrap();
    assert!(out.status.success(), "{out:?}");
    String::from_utf8(out.stdout).unwrap().trim_end().to_owned()
}

#[test]
fn killed_owner_is_reaped_and_a_dead_watchdog_is_recovered_on_restart() {
    let tmp = tempfile::tempdir().unwrap();
    let source = tmp.path().join("project");
    fs::create_dir_all(source.join("src")).unwrap();
    git(&source, &["init", "-q"]);
    fs::write(source.join("src/lib.rs"), "pub fn answer()->u32{41}\n").unwrap();
    fs::write(
        source.join("Cargo.toml"),
        "[package]\nname='demo'\nversion='1.0.0'\nedition='2021'\n",
    )
    .unwrap();
    fs::write(
        source.join("Cargo.lock"),
        "version = 4\n[[package]]\nname='demo'\nversion='1.0.0'\n",
    )
    .unwrap();
    git(&source, &["add", "."]);
    git(&source, &["commit", "-qm", "initial"]);
    let user = tmp.path().join("user");
    git(
        &source,
        &[
            "worktree",
            "add",
            "--detach",
            user.to_str().unwrap(),
            "HEAD",
        ],
    );
    fs::write(user.join("keep"), "important").unwrap();
    let job = tmp.path().join("job.json");
    fs::write(&job,json!({"root":source,"goal":"fix answer","commit":git(&source,&["rev-parse","HEAD"]),
        "sandbox":"isolated_cargo","discover_rust":true,"editable":["src/lib.rs"],"worktree":{"select_functions":true}}).to_string()).unwrap();
    let list = || git(&source, &["worktree", "list", "--porcelain"]);
    let before = list();
    let start = || {
        let mut worker = Command::new(env!("CARGO_BIN_EXE_clavis-repo"))
            .args(["--worktree", "-"])
            .arg(&job)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let mut events = BufReader::new(worker.stdout.as_mut().unwrap()).lines();
        loop {
            let line = events
                .next()
                .expect("worker exited before inference")
                .unwrap();
            if serde_json::from_str::<Value>(&line).unwrap()["type"] == "model.request" {
                break;
            }
        }
        worker
    };
    let mut active = start();
    let live = list();
    assert_ne!(live, before);
    let mut victim = start();
    victim.kill().unwrap();
    victim.wait().unwrap();
    for _ in 0..150 {
        if list() == live {
            break;
        }
        sleep(Duration::from_millis(30));
    }
    assert_eq!(list(), live);

    // Kill the independently supervised process first. Its owner's lock
    // must protect a live tree, and the next invocation reclaims a dead one.
    assert!(
        Command::new("/usr/bin/pkill")
            .args([
                "-KILL",
                "-P",
                &active.id().to_string(),
                "-f",
                " --watch-checkout "
            ])
            .status()
            .unwrap()
            .success()
    );
    active.kill().unwrap();
    active.wait().unwrap();
    assert_eq!(list(), live);
    let mut next = start();
    drop(next.stdin.take());
    assert!(!next.wait().unwrap().success());
    assert_eq!(list(), before);
    assert_eq!(fs::read_to_string(user.join("keep")).unwrap(), "important");
}
