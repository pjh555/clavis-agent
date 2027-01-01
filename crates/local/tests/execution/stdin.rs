use super::*;
use std::{path::PathBuf, process::Command};

fn config(program: &Path, args: Value) -> Value {
    let mut cfg = profiles(json!({"check":{
        "program":program,"args":args,"snapshot":["state"],"check_only":true
    }}));
    cfg["permissions"]["files_read"] = json!(true);
    cfg["execution"]["sandbox"] = json!("seccomp_stdin");
    cfg
}

async fn run(local: &Local) -> Result<Value> {
    local
        .call("s", "run_command", json!({"name":"check"}))
        .await
}

fn checker(root: &Path) -> Result<PathBuf> {
    let program = root.join("checker");
    let src = root.join("checker.rs");
    fs::write(
        &src,
        r#"
use std::{env, fs, io, net::TcpListener, os::fd::AsFd, process::Command, time::Duration};
fn denied<T: std::fmt::Debug>(result: io::Result<T>) {
    assert_eq!(result.unwrap_err().raw_os_error(), Some(1));
}
fn main() {
    let text = io::read_to_string(io::stdin()).unwrap();
    for path in env::args_os().skip(1) {
        denied(fs::read(&path));
        denied(fs::metadata(&path));
        denied(fs::write(&path, "changed"));
    }
    denied(io::stdin().as_fd().try_clone_to_owned());
    denied(fs::read_dir("/"));
    denied(fs::read_link("/proc/self/exe"));
    denied(TcpListener::bind("127.0.0.1:0"));
    denied(Command::new("/usr/bin/true").status());
    if text == "delay" {
        std::thread::sleep(Duration::from_millis(600));
    }
    println!("chars={}",text.chars().count());
    if text != "ready" {
        std::process::exit(2);
    }
}
"#,
    )?;
    let status = Command::new(super::snapshot::compiler()?)
        .args([
            "--edition=2024",
            "-C",
            "target-feature=+crt-static",
            "-C",
            "strip=symbols",
        ])
        .arg(src)
        .arg("-o")
        .arg(&program)
        .status()?;
    assert!(status.success());
    fs::set_permissions(&program, fs::Permissions::from_mode(0o700))?;
    Ok(program)
}

#[test]
fn refuses_scripts_and_malformed_program_headers() -> Result<()> {
    let root = tempdir()?;
    let workspace = root.path().join("workspace");
    let program = root.path().join("script");
    for bytes in [b"#!/bin/sh\nexit 0\n".to_vec(), vec![0; 64]] {
        fs::write(&program, bytes)?;
        fs::set_permissions(&program, fs::Permissions::from_mode(0o700))?;
        let err = Local::new(workspace.clone(), &config(&program, json!([])))
            .err()
            .unwrap();
        assert!(err.to_string().contains("static x86-64"), "{err:#}");
    }
    Ok(())
}

#[test]
fn rejects_elf_interpreter_before_start() -> Result<()> {
    let root = tempdir()?;
    let program = root.path().join("dynamic");
    // Valid ELF64 layout with one loadable segment and a PT_INTERP.
    let mut bytes = [0_u8; 64 + 2 * 56];
    bytes[..7].copy_from_slice(b"\x7fELF\x02\x01\x01");
    bytes[16] = 3;
    bytes[18] = 62;
    bytes[32] = 64;
    bytes[52] = 64;
    bytes[54] = 56;
    bytes[56] = 2;
    bytes[64] = 1;
    bytes[120] = 3;
    fs::write(&program, bytes)?;
    fs::set_permissions(&program, fs::Permissions::from_mode(0o700))?;
    let err = Local::new(root.path().join("workspace"), &config(&program, json!([])))
        .err()
        .unwrap();
    assert!(
        format!("{err:#}").contains("ELF interpreter prohibited"),
        "{err:#}"
    );
    Ok(())
}

#[tokio::test]
#[ignore = "requires a static Rust target, procfs, prlimit, seccomp and executable memfd"]
async fn only_selected_stdin_is_readable_and_exit_status_is_preserved() -> Result<()> {
    let root = tempdir()?;
    let workspace = root.path().join("workspace");
    let program = checker(root.path())?;
    let outside = root.path().join("private");
    let other = workspace.join("other");
    let path = workspace.join("state");
    let local = Local::new(
        workspace.clone(),
        &config(&program, json!([path, other, outside])),
    )?;
    fs::write(&outside, "external")?;
    fs::write(&other, "workspace")?;
    fs::write(&path, "pending")?;
    assert!(
        local
            .call("s", "run_command", json!({"name":"check","args":["other"]}))
            .await
            .is_err()
    );
    let fail = run(&local).await?;
    assert_eq!(fail["exit_code"], 2, "{fail}");
    assert_eq!(fail["verified"], false);
    assert_eq!(fail["stdout"], "chars=7\n");
    fs::write(&path, "ready")?;
    let ok = run(&local).await?;
    assert_eq!(ok["verified"], true, "{ok}");
    assert_eq!(ok["stdout"], "chars=5\n");
    assert_eq!(ok["snapshot"]["backend"], "seccomp_stdin");
    assert_eq!(ok["snapshot"]["files"], 1);
    assert_eq!(ok["snapshot"]["bytes"], 5);
    assert_eq!(ok["snapshot"]["unchanged"], true);
    assert_ne!(
        ok["snapshot"]["source_sha256"],
        fail["snapshot"]["source_sha256"]
    );
    assert_eq!(fs::read_to_string(outside)?, "external");
    assert_eq!(fs::read_to_string(other)?, "workspace");
    assert_eq!(fs::read_to_string(path)?, "ready");
    Ok(())
}

#[tokio::test]
#[ignore = "requires a static Rust target, procfs, prlimit, seccomp and executable memfd"]
async fn changed_source_discards_stale_output() -> Result<()> {
    let root = tempdir()?;
    let workspace = root.path().join("workspace");
    let program = checker(root.path())?;
    let local = Local::new(workspace.clone(), &config(&program, json!([])))?;
    let path = workspace.join("state");
    fs::write(&path, "delay")?;
    let (result, ()) = tokio::join!(run(&local), async {
        sleep(Duration::from_millis(200)).await;
        fs::write(path, "ready").unwrap();
    });
    let check = result?;
    assert_eq!(check["status"], "stale", "{check}");
    assert_eq!(check["verified"], false);
    assert_eq!(check["snapshot"]["unchanged"], false);
    assert!(check["exit_code"].is_null());
    assert_eq!(check["stdout"], "");
    Ok(())
}

#[tokio::test]
#[ignore = "requires a static Rust target and sealed memfd"]
async fn rejects_unsafe_profiles_sources_and_replaced_checker() -> Result<()> {
    let root = tempdir()?;
    let workspace = root.path().join("workspace");
    let program = checker(root.path())?;
    let cfg = config(&program, json!([]));
    for pointer in [
        "/permissions/files_read",
        "/execution/commands/check/check_only",
        "/execution/commands/check/snapshot",
    ] {
        let mut bad = cfg.clone();
        *bad.pointer_mut(pointer).unwrap() = if pointer.ends_with("snapshot") {
            json!(["state", "other"])
        } else {
            json!(false)
        };
        assert!(Local::new(workspace.clone(), &bad).is_err(), "{bad}");
    }
    let mut absent = cfg.clone();
    absent["execution"]["commands"]["check"]
        .as_object_mut()
        .unwrap()
        .remove("snapshot");
    assert!(Local::new(workspace.clone(), &absent).is_err());
    fs::set_permissions(&program, fs::Permissions::from_mode(0o722))?;
    assert!(Local::new(workspace.clone(), &cfg).is_err());
    fs::set_permissions(&program, fs::Permissions::from_mode(0o700))?;
    let local = Local::new(workspace.clone(), &cfg)?;
    let path = workspace.join("state");
    let external = root.path().join("external");
    fs::write(&external, "ready")?;
    symlink(&external, &path)?;
    assert!(run(&local).await.is_err());
    fs::remove_file(&path)?;
    fs::hard_link(&external, &path)?;
    assert!(run(&local).await.is_err());
    fs::remove_file(&path)?;
    fs::create_dir(&path)?;
    assert!(run(&local).await.is_err());
    fs::remove_dir(&path)?;
    fs::write(&path, "ready")?;
    // A same-inode permission change must invalidate the original checker.
    sleep(Duration::from_millis(20)).await;
    fs::set_permissions(&program, fs::Permissions::from_mode(0o705))?;
    let err = run(&local).await.unwrap_err();
    assert!(err.to_string().contains("executable changed"), "{err:#}");
    let local = Local::new(workspace.clone(), &cfg)?;
    fs::rename(&program, root.path().join("old"))?;
    fs::copy(root.path().join("old"), &program)?;
    let err = run(&local).await.unwrap_err();
    assert!(err.to_string().contains("executable changed"), "{err:#}");
    Ok(())
}
