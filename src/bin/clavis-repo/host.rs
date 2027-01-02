#[path = "host/events.rs"]
mod events;
pub(crate) use events::{Recording, replay, start as record_session};

use anyhow::{Context, Result, ensure};
use clavis_agent::ModelRequest;
use serde_json::{Value, json};
use std::{
    io::{self, BufRead, Write},
    path::PathBuf,
    process::Command,
};

pub fn emit(body: Value) -> Result<()> {
    let mut out = io::stdout().lock();
    events::record(&body)?;
    serde_json::to_writer(&mut out, &body)?;
    writeln!(out)?;
    out.flush()?;
    Ok(())
}

fn read_line() -> Result<Value> {
    use std::io::Read;
    let mut buffer = String::new();
    io::stdin().lock().take(1_048_577).read_line(&mut buffer)?;
    ensure!(
        !buffer.is_empty() && buffer.len() <= 1_048_576,
        "missing or oversized host input"
    );
    Ok(serde_json::from_str(&buffer)?)
}

pub async fn receive() -> Result<Value> {
    // A blocked stdin read must not pin Tokio shutdown after a worktree
    // interrupt. This CLI exits after cancellation and never reuses stdin.
    let (tx, rx) = tokio::sync::oneshot::channel();
    std::thread::Builder::new().spawn(move || {
        let _ = tx.send(read_line());
    })?;
    rx.await?
}

pub async fn host_model(req: ModelRequest) -> Result<Value> {
    emit(json!({"type":"model.request","messages":req.messages,"tools":req.functions}))?;
    let response = receive().await?;
    ensure!(
        response["role"] == "assistant",
        "expected one assistant message"
    );
    Ok(response)
}

pub fn rustc() -> Result<PathBuf> {
    let output = Command::new("rustc")
        .args(["--print", "sysroot"])
        .output()
        .context("install rustc 1.85+ and add it to PATH")?;
    ensure!(output.status.success(), "rustc sysroot unavailable");
    let root = String::from_utf8(output.stdout)?;
    Ok(PathBuf::from(root.trim()).join("bin/rustc"))
}
