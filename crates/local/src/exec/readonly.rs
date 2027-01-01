//! Restricted, single-process host checks. This mode does not confine reads.
//! Generate Linux classic BPF in the parent and let util-linux install it
//! before execve. No child-side Rust callbacks, shell, or mutable policy file.
use super::{Scope, command};
use anyhow::Result;

use std::process::Stdio;
use tokio::process::Command;

pub(super) fn launch(scope: &Scope, program: &str, seconds: u64) -> Result<Command> {
    build(
        scope,
        program,
        seconds,
        &super::filter::policy(super::filter::Mode::Readonly),
    )
}

fn build(scope: &Scope, program: &str, seconds: u64, bytes: &[u8]) -> Result<Command> {
    let filter = super::filter::sealed(bytes)?;
    // fd 0 remains at EOF. setpriv opens it anew to load the sealed bytes.
    let mut cmd = command("/usr/bin/prlimit");
    cmd.current_dir(scope.process_cwd())
        .stdin(Stdio::from(filter))
        .args([
            &format!("--cpu={seconds}:{seconds}"),
            "--core=0:0",
            "--fsize=0:0",
            "--nofile=128:128",
            "--as=1073741824:1073741824",
            "--",
            "/usr/bin/setpriv",
            "--no-new-privs",
            "--pdeathsig",
            "KILL",
            "--seccomp-filter",
            "/proc/self/fd/0",
            "--",
            program,
        ]);
    Ok(cmd)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn rejected_filter_does_not_start_the_target() -> Result<()> {
        let root = tempfile::tempdir()?;
        let scope = Scope::new(root.path())?;
        let result = build(&scope, "/usr/bin/touch", 5, &[0; 8])?
            .arg("unexpected")
            .output()
            .await?;
        assert!(!result.status.success());
        assert!(!root.path().join("unexpected").exists());
        Ok(())
    }
}
