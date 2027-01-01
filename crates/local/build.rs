//! Embed a separate launcher so the async, multi-threaded agent never has to
//! install syscall filters or run a callback between fork and exec.
use std::{env, path::PathBuf, process::Command};

fn main() {
    println!("cargo:rerun-if-changed=launcher.rs");
    if env::var("CARGO_CFG_TARGET_OS").as_deref() != Ok("linux")
        || env::var("CARGO_CFG_TARGET_ARCH").as_deref() != Ok("x86_64")
        || env::var("CARGO_CFG_TARGET_POINTER_WIDTH").as_deref() != Ok("64")
    {
        return;
    }
    let output = PathBuf::from(env::var_os("OUT_DIR").unwrap()).join("stdin-launcher");
    let mut rustc = Command::new(env::var_os("RUSTC").unwrap());
    rustc.arg("--target").arg(env::var_os("TARGET").unwrap());
    if let Some(linker) = env::var_os("RUSTC_LINKER") {
        rustc
            .arg("-C")
            .arg(format!("linker={}", linker.to_str().unwrap()));
    }
    let status = rustc
        .args([
            "--edition=2024",
            "-C",
            "opt-level=s",
            "-C",
            "panic=abort",
            "-C",
            "strip=symbols",
            "launcher.rs",
            "-o",
        ])
        .arg(output)
        .status()
        .expect("compile Linux stdin launcher");
    assert!(status.success(), "Linux stdin launcher compilation failed");
}
