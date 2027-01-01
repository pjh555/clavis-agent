use anyhow::Result;
use clavis_local::Local;
use serde_json::{Value, json};
use std::{
    fs,
    os::unix::fs::{PermissionsExt, symlink},
    path::Path,
    time::Duration,
};
use tempfile::tempdir;
use tokio::time::{sleep, timeout};

fn profiles(commands: Value) -> Value {
    json!({"permissions":{"commands":true},"execution":{"enabled":true,"sandbox":"trusted","commands":commands}})
}
fn patch(path: &str, old: &str, new: &str) -> Value {
    json!({"path":path,"old_text":old,"new_text":new})
}

#[tokio::test]
async fn patch_replaces_one_exact_literal_preserves_mode_and_reads_back() -> Result<()> {
    let root = tempdir()?;
    let local = Local::new(root.path().into(), &json!({}))?;
    let path = root.path().join("demo");
    let output = local
        .call(
            "s",
            "write_file",
            json!({"path":"demo","content":"first\r\n🌕月亮\r\nlast\r\n"}),
        )
        .await?;
    assert_eq!(output["verified"], true);
    fs::set_permissions(&path, fs::Permissions::from_mode(0o750))?;
    let result = local
        .call("s", "apply_patch", patch("demo", "🌕月亮", "太阳"))
        .await?;
    assert_eq!(result["verified"], true);
    assert_eq!(result["replacements"], 1);
    assert_eq!(fs::read_to_string(&path)?, "first\r\n太阳\r\nlast\r\n");
    assert_eq!(fs::metadata(&path)?.permissions().mode() & 0o777, 0o750);
    local
        .call("s", "apply_patch", patch("demo", "太阳\r\n", ""))
        .await?;
    assert_eq!(fs::read_to_string(&path)?, "first\r\nlast\r\n");
    let doc = local
        .call(
            "s",
            "create_document",
            json!({"filename":"doc","format":"html","content":"ok"}),
        )
        .await?;
    assert_eq!(doc["verified"], true);
    Ok(())
}

#[tokio::test]
async fn patch_refuses_stale_ambiguous_binary_and_escaping_targets() -> Result<()> {
    let root = tempdir()?;
    let workspace = root.path().join("w");
    let local = Local::new(workspace.clone(), &json!({}))?;
    let outside = root.path().join("elsewhere");
    fs::write(&outside, "x")?;
    symlink(&outside, workspace.join("link"))?;
    fs::hard_link(&outside, workspace.join("hard"))?;
    fs::write(workspace.join("aaa"), "aaa/日日日")?;
    fs::write(workspace.join("binary"), b"test\0")?;
    for args in [
        patch("aaa", "a", "x"),
        patch("aaa", "aa", "x"),
        patch("aaa", "日日", "x"),
        patch("aaa", "missing", "x"),
        patch("aaa", "", "x"),
        patch("aaa", "aaa", "aaa"),
        patch("binary", "test", "x"),
        patch("link", "x", "y"),
        patch("hard", "x", "y"),
        patch("../elsewhere", "x", "y"),
    ] {
        assert!(
            local.call("s", "apply_patch", args.clone()).await.is_err(),
            "{args}"
        );
    }
    assert_eq!(fs::read_to_string(workspace.join("aaa"))?, "aaa/日日日");
    assert_eq!(fs::read_to_string(&outside)?, "x");
    Ok(())
}

#[tokio::test]
async fn only_configured_names_are_accepted_no_caller_overrides() -> Result<()> {
    let root = tempdir()?;
    let mut cfg = profiles(json!({"status":{"program":"/usr/bin/printf","args":["%s","$HOME;*"]}}));
    let local = Local::new(root.path().into(), &cfg)?;
    for args in [
        json!({"name":"other"}),
        json!({"name":"status","args":["x"]}),
        json!({"name":"status","program":"/bin/sh"}),
        json!({"name":"status","cwd":".."}),
        json!({"name":"status","env":{"A":"1"}}),
    ] {
        assert!(local.call("s", "run_command", args).await.is_err());
    }
    let output = local
        .call("s", "run_command", json!({"name":"status"}))
        .await?;
    assert_eq!(output["stdout"], "$HOME;*");
    assert_eq!(output["exit_code"], 0);
    assert_eq!(output["verified"], true);
    for (key, field) in [("permissions", "commands"), ("execution", "enabled")] {
        cfg[key][field] = json!(false);
        let off = Local::new(root.path().into(), &cfg)?;
        assert!(!off.tools().iter().any(|s| s["name"] == "run_command"));
        assert!(
            off.call("s", "run_command", json!({"name":"status"}))
                .await
                .is_err()
        );
        cfg[key][field] = json!(true);
    }
    Ok(())
}

#[test]
fn profile_configuration_rejects_obvious_mistakes() -> Result<()> {
    let root = tempdir()?;
    let inside = root.path().join("tool");
    fs::copy("/usr/bin/true", &inside)?;
    for bad in [
        json!({"program":"/bin/sh"}),
        json!({"program":"relative"}),
        json!({"program":inside}),
        json!({"program":"/usr/bin/true","timeout_secs":41}),
        json!({"program":"/usr/bin/true","env":{"FOO":"bar"}}),
    ] {
        assert!(Local::new(root.path().into(), &profiles(json!({"invalid":bad}))).is_err());
    }
    Ok(())
}

#[tokio::test]
async fn cwd_pinned_to_open_directory_and_environment_minimal() -> Result<()> {
    let root = tempdir()?;
    let workspace = root.path().join("w");
    let cfg = profiles(json!({
        "contents":{"program":"/usr/bin/cat","args":["demo"]},
        "environment":{"program":"/usr/bin/printenv"},
        "missing":{"program":"/usr/bin/cat","args":["missing"]},
        "large":{"program":"/usr/bin/seq","args":["100000"]}
    }));
    let local = Local::new(workspace.clone(), &cfg)?;
    fs::write(workspace.join("demo"), "original")?;
    fs::rename(&workspace, root.path().join("old"))?;
    fs::create_dir(&workspace)?;
    fs::write(workspace.join("demo"), "unexpected")?;
    let output = local
        .call("s", "run_command", json!({"name":"contents"}))
        .await?;
    assert_eq!(output["stdout"], "original");
    let output = local
        .call("s", "run_command", json!({"name":"environment"}))
        .await?;
    assert!(
        output["stdout"]
            .as_str()
            .unwrap()
            .lines()
            .all(|s| matches!(s, "PATH=/usr/bin:/bin" | "LANG=C.UTF-8"))
    );
    let output = local
        .call("s", "run_command", json!({"name":"missing"}))
        .await?;
    assert_eq!(output["verified"], false);
    assert_eq!(output["exit_code"], 1);
    assert!(output["stderr"].as_str().unwrap().contains("missing"));
    let output = local
        .call("s", "run_command", json!({"name":"large"}))
        .await?;
    assert_eq!(output["verified"], true);
    assert_eq!(output["truncated"], true);
    assert_eq!(output["stdout"].as_str().unwrap().len(), 32768);
    Ok(())
}

fn process_count(workspace: &Path) -> usize {
    fs::read_dir("/proc")
        .unwrap()
        .flatten()
        .filter(|e| fs::read_link(e.path().join("cwd")).is_ok_and(|p| p == workspace))
        .count()
}

#[tokio::test]
async fn timeout_and_cancellation_reap_profile_and_group() -> Result<()> {
    for cancel in [true, false] {
        let root = tempdir()?;
        let cfg = profiles(
            json!({"slow":{"program":"/usr/bin/timeout","args":["--foreground","25","/usr/bin/sleep","20"],"timeout_secs":if cancel{15}else{1}}}),
        );
        let local = Local::new(root.path().into(), &cfg)?;
        let mut job =
            tokio::spawn(
                async move { local.call("s", "run_command", json!({"name":"slow"})).await },
            );
        timeout(Duration::from_secs(3), async {
            while process_count(root.path()) < 2 {
                sleep(Duration::from_millis(10)).await;
            }
        })
        .await?;
        if cancel {
            job.abort();
            assert!(job.await.unwrap_err().is_cancelled());
        } else {
            assert!(
                timeout(Duration::from_secs(3), &mut job)
                    .await??
                    .unwrap_err()
                    .to_string()
                    .contains("timeout")
            );
        }
        timeout(Duration::from_secs(3), async {
            while process_count(root.path()) != 0 {
                sleep(Duration::from_millis(10)).await;
            }
        })
        .await?;
    }
    Ok(())
}

#[tokio::test]
async fn bubblewrap_default_never_falls_back_to_host_execution() -> Result<()> {
    let root = tempdir()?;
    let mut cfg = profiles(json!({"cwd":{"program":"/usr/bin/pwd"}}));
    cfg["execution"].as_object_mut().unwrap().remove("sandbox");
    let local = Local::new(root.path().into(), &cfg)?;
    if let Ok(result) = local.call("s", "run_command", json!({"name":"cwd"})).await {
        if result["verified"] == true {
            assert_eq!(result["stdout"], "/workspace\n");
        } else {
            assert_ne!(result["exit_code"], 0);
        }
    }
    Ok(())
}

#[cfg(all(
    target_os = "linux",
    target_arch = "x86_64",
    target_pointer_width = "64"
))]
mod readonly {
    use super::*;

    fn restricted(commands: Value) -> Value {
        let mut cfg = profiles(commands);
        cfg["execution"]["sandbox"] = json!("seccomp_readonly");
        cfg
    }

    #[test]
    fn explicit_check_only_and_exact_backend_name_required() -> Result<()> {
        let root = tempdir()?;
        let mut cfg = restricted(json!({"bad":{"program":"/usr/bin/true"}}));
        assert!(Local::new(root.path().into(), &cfg).is_err());
        cfg["execution"]["commands"]["bad"]["check_only"] = json!(true);
        cfg["execution"]["sandbox"] = json!("seccomp");
        assert!(Local::new(root.path().into(), &cfg).is_err());
        Ok(())
    }

    #[tokio::test]
    #[ignore = "requires util-linux setpriv with --seccomp-filter and prlimit"]
    async fn real_check_reads_workspace_and_preserves_exit_status() -> Result<()> {
        let root = tempdir()?;
        let cfg = restricted(json!({
            "check":{"program":"/usr/bin/grep","args":["-Fx","ready","state.txt"],"check_only":true},
            "limit":{"program":"/usr/bin/cat","args":["/proc/self/limits"],"check_only":true,"timeout_secs":7}
        }));
        let local = Local::new(root.path().into(), &cfg)?;
        fs::write(root.path().join("state.txt"), "pending\n")?;
        let miss = local
            .call("s", "run_command", json!({"name":"check"}))
            .await?;
        assert_eq!(miss["exit_code"], 1, "{miss}");
        assert_eq!(miss["verified"], false);
        fs::write(root.path().join("state.txt"), "ready\n")?;
        let hit = local
            .call("s", "run_command", json!({"name":"check"}))
            .await?;
        assert_eq!(hit["verified"], true, "{hit}");
        assert_eq!(hit["stdout"], "ready\n");
        let limit = local
            .call("s", "run_command", json!({"name":"limit"}))
            .await?;
        assert_eq!(limit["verified"], true, "{limit}");
        let report = limit["stdout"]
            .as_str()
            .unwrap()
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ");
        for expected in [
            "Max cpu time 7 7",
            "Max file size 0 0",
            "Max core file size 0 0",
            "Max open files 128 128",
            "Max address space 1073741824 1073741824",
        ] {
            assert!(report.contains(expected), "{report}");
        }
        Ok(())
    }

    #[tokio::test]
    #[ignore = "requires util-linux setpriv with --seccomp-filter and prlimit"]
    async fn cannot_write_spawn_or_create_network_sockets() -> Result<()> {
        let root = tempdir()?;
        let workspace = root.path().join("workspace");
        // Compile a tiny native process outside the workspace. This lets us
        // verify errno directly, without a shell or Python dependency.
        let src = root.path().join("probe.rs");
        let program = root.path().join("probe");
        fs::write(
            &src,
            r#"
use std::{fs, io, net::TcpListener, process::Command};
fn denied<T: std::fmt::Debug>(result: io::Result<T>) {
    assert_eq!(result.unwrap_err().raw_os_error(), Some(1));
}
fn main() {
    let status = fs::read_to_string("/proc/self/status").unwrap();
    assert!(status.contains("NoNewPrivs:\t1"));
    denied(fs::write("original", "change"));
    denied(fs::write("new", "create"));
    denied(fs::remove_file("original"));
    denied(fs::create_dir("sub"));
    denied(fs::rename("original", "moved"));
    denied(fs::write("../outside", "change"));
    denied(TcpListener::bind("127.0.0.1:0"));
    denied(Command::new("/usr/bin/true").status());
    println!("{}", fs::read_to_string("original").unwrap());
}
"#,
        )?;
        let rustc = std::env::var_os("RUSTC").unwrap_or_else(|| "rustc".into());
        let status = std::process::Command::new(rustc)
            .arg(&src)
            .arg("-o")
            .arg(&program)
            .status()?;
        assert!(status.success());
        let cfg = restricted(json!({"probe":{"program":program,"check_only":true}}));
        let local = Local::new(workspace.clone(), &cfg)?;
        fs::write(workspace.join("original"), "untouched")?;
        let probe = local
            .call("s", "run_command", json!({"name":"probe"}))
            .await?;
        assert_eq!(probe["verified"], true, "{probe}");
        assert_eq!(probe["stdout"], "untouched\n");
        assert_eq!(fs::read_to_string(workspace.join("original"))?, "untouched");
        assert_eq!(fs::read_dir(&workspace)?.count(), 1);
        assert!(!root.path().join("outside").exists());
        Ok(())
    }
}

#[path = "execution/snapshot.rs"]
mod snapshot;

#[cfg(all(
    target_os = "linux",
    target_arch = "x86_64",
    target_pointer_width = "64"
))]
#[path = "execution/compiler.rs"]
mod compiler;

#[cfg(all(
    target_os = "linux",
    target_arch = "x86_64",
    target_pointer_width = "64"
))]
#[path = "execution/stdin.rs"]
mod stdin;

#[cfg(all(
    target_os = "linux",
    target_arch = "x86_64",
    target_pointer_width = "64"
))]
#[path = "execution/cargo.rs"]
mod cargo;
