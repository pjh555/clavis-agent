//! Live Rust coding lab. All model decisions come from the configured provider
//! or a trusted interactive host. No plan, patch, or verdict is supplied here.
use anyhow::{Context, Result, bail, ensure};
use clavis_agent::{Harness, Model};
use serde_json::{Value, json};
use std::{fs, sync::Arc};
const CHECKS: &str = r#"#![forbid(unsafe_code)]
mod packs;
mod balance;
const _: () = {
    assert!(packs::needed(0) == 0);
    assert!(packs::needed(1) == 1);
    assert!(packs::needed(12) == 1);
    assert!(packs::needed(13) == 2);
    assert!(packs::needed(u32::MAX) == 357913942);
};
const _: () = {
    assert!(balance::due(11,3) == 8);
    assert!(balance::due(9,9) == 0);
    assert!(balance::due(2,6) == 0);
};
"#;
const GOAL: &str = "修复 packs.rs 和 balance.rs 的两个计算错误。每箱 12 件，返回需要的完整箱数，支持全部 u32。抵扣后不能出现负余额。先调用 rust_check 获取 rustc 诊断，读取源文件。保持 checks.rs、函数接口和所有测试不变，用 preview_patch_set 预览，再用同一批 edits 和返回的 base 提交 apply_patch_set，重新执行 rust_check。汇报实际结果。";

// The example only uses stdio, without a persistent repository session.
#[allow(dead_code, unused_imports)]
#[path = "../src/bin/clavis-repo/host.rs"]
mod host;
use host::{emit, host_model, receive, rustc};

#[tokio::main]
async fn main() -> Result<()> {
    let args: Vec<_> = std::env::args().skip(1).collect();
    let mut config = json!({"harness":{"max_replans":4,"max_rounds":18,"timeout_secs":600},
        "skills":{"enabled":false},"permissions":{"files_read":true,"files_write":true,"commands":true}});
    let model: Option<Arc<dyn Model>> = match args.as_slice() {
        [mode] if mode == "--stdio" => Some(Arc::new(host_model)),
        [mode, file] if mode == "--provider" => {
            let raw: Value = serde_json::from_slice(&fs::read(file)?)?;
            config["models"] = raw.get("models").context("models config required")?.clone();
            None
        }
        _ => bail!("usage: clavis-code-lab --stdio | --provider CONFIG.json"),
    };
    // Constrain the compiler to its metadata-only profile on a disposable copy.
    // The compiler evaluates const assertions. Never run a generated binary.
    let compiler = rustc()?;
    let check = json!({"program":compiler,"args":["--edition=2024","--crate-type=lib","--emit=metadata","checks.rs"],"check_only":true,"snapshot":["checks.rs","packs.rs","balance.rs"],"timeout_secs":20});
    config["execution"] =
        json!({"enabled":true,"sandbox":"seccomp_rustc","commands":{"rust_check":check}});
    let temp = tempfile::tempdir()?;
    let path = temp.path().join("lab");
    let app = Harness::open(&path, config, vec![], model)?;
    let root = path.join("files");
    fs::write(root.join("checks.rs"), CHECKS)?;
    fs::write(
        root.join("packs.rs"),
        "pub const fn needed(count: u32) -> u32 {\n    count / 12\n}\n",
    )?;
    fs::write(
        root.join("balance.rs"),
        "pub const fn due(price: u32, credit: u32) -> u32 {\n    price - credit\n}\n",
    )?;
    let mut result=app.run(json!({"planning":true,"durable":true,"message":GOAL,
        "required_changes":["packs.rs","balance.rs"],"required_commands":["rust_check"],"allowed_commands":["rust_check"],
        "allowed_tools":["list_files","search_text","read_file","preview_patch_set","apply_patch_set","run_command"]})).await?;
    while result["status"] == "waiting_approval" {
        let task = result["task_id"].as_str().context("missing task")?;
        let ticket = result["approval_id"].as_str().context("missing ticket")?;
        let action = match result["preview"]["tool"].as_str() {
            Some("apply_patch_set") => {
                let diff = app.patch_review(task, ticket)?;
                let edits = diff["arguments"]["edits"]
                    .as_array()
                    .context("edits required")?;
                ensure!(
                    edits
                        .iter()
                        .all(|e| matches!(e["path"].as_str(), Some("packs.rs" | "balance.rs"))),
                    "only source modules may be changed"
                );
                diff
            }
            Some("run_command") if result["preview"]["arguments"]["name"] == "rust_check" => {
                ensure!(
                    fs::read_to_string(root.join("checks.rs"))? == CHECKS,
                    "test suite changed"
                );
                json!({"tool":"run_command","sandbox":"seccomp_rustc","profile":check})
            }
            _ => bail!("unexpected approval request"),
        };
        emit(json!({"type":"approval.request","ticket":ticket,"action":action}))?;
        let answer = receive().await?;
        let approve = answer == json!({"approve":ticket});
        result = app.decide(task, ticket, approve, None).await?;
    }
    let success = result["status"] == "succeeded";
    emit(
        json!({"type":"result","report":result,"packs":fs::read_to_string(root.join("packs.rs"))?,"balance":fs::read_to_string(root.join("balance.rs"))?}),
    )?;
    ensure!(success, "coding goal was not confirmed");
    Ok(())
}
