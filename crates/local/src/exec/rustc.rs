//! Fixed rustc library metadata check. No response files, plugin search
//! directories, linker selection, build scripts, or caller-supplied flags.
use super::{CommandSpec, Scope, command, filter};
use anyhow::{Context, Result, ensure};
use std::{
    fs::File,
    io::Read,
    path::{Path, PathBuf},
    process::Stdio,
};
use tokio::process::Command;

pub(super) fn validate(spec: &CommandSpec, workspace: &Path) -> Result<()> {
    ensure!(
        spec.check_only && spec.program.ends_with("bin/rustc"),
        "expected a check-only bin/rustc profile"
    );
    // Refuse wrappers. The host is responsible for trusting this executable
    // and its associated libraries. This format check does not authenticate it.
    let mut magic = [0; 4];
    File::open(&spec.program)?.read_exact(&mut magic)?;
    ensure!(&magic == b"\x7fELF", "rustc must be a native executable");
    let [edition, kind, emit, entry] = spec.args.as_slice() else {
        anyhow::bail!("expected exactly three fixed rustc options and one source file")
    };
    ensure!(
        matches!(edition.as_str(), "--edition=2021" | "--edition=2024")
            && kind == "--crate-type=lib"
            && emit == "--emit=metadata",
        "invalid metadata-only compiler options"
    );
    ensure!(
        entry.ends_with(".rs")
            && !entry.starts_with(['-', '@'])
            && entry.len() <= 1024
            && !entry.contains('\0'),
        "invalid crate entry point"
    );
    spec.snapshot
        .as_ref()
        .context("rustc requires an explicit source snapshot")?
        .includes(Path::new(entry))?;
    for library in libraries(&spec.program)? {
        ensure!(
            !workspace.starts_with(&library) && !library.starts_with(workspace),
            "compiler libraries must be separate from workspace"
        );
    }
    Ok(())
}

fn libraries(compiler: &Path) -> Result<Vec<PathBuf>> {
    let sysroot = compiler
        .parent()
        .and_then(Path::parent)
        .context("missing compiler sysroot")?;
    let mut result = Vec::new();
    for path in [
        sysroot.join("lib"),
        PathBuf::from("/lib"),
        PathBuf::from("/lib64"),
        PathBuf::from("/usr/lib"),
    ] {
        if path.is_dir() {
            let real = path.canonicalize()?;
            ensure!(
                real != Path::new("/") && !real.as_os_str().as_encoded_bytes().contains(&b':'),
                "invalid compiler library directory"
            );
            if !result.contains(&real) {
                result.push(real);
            }
        }
    }
    Ok(result)
}

pub(super) fn launch(
    scope: &Scope,
    spec: &CommandSpec,
    temp: &Path,
    confined: bool,
) -> Result<Command> {
    let mut cmd = command("/usr/bin/prlimit");
    let seconds = spec.timeout_secs.unwrap_or(15);
    let filter = filter::sealed(&filter::policy(filter::Mode::Compiler))?;
    cmd.current_dir(scope.process_cwd())
        .stdin(Stdio::from(filter))
        .env("HOME", temp)
        .env("TMPDIR", temp)
        .args([
            &format!("--cpu={seconds}:{seconds}"),
            "--as=2147483648:2147483648",
            "--core=0:0",
            "--fsize=67108864:67108864",
            "--nofile=256:256",
            "--",
            "/usr/bin/setpriv",
            "--no-new-privs",
            "--pdeathsig",
            "KILL",
            "--seccomp-filter",
            "/proc/self/fd/0",
        ]);
    if confined {
        // Explicit FS access bits (including truncate) require Landlock ABI 3.
        // Failure to install a layer must never select the weaker backend.
        cmd.args(["--landlock-access","fs:execute,write-file,read-file,read-dir,remove-dir,remove-file,make-char,make-dir,make-reg,make-sock,make-fifo,make-block,make-sym,refer,truncate"]);
        let mut grant = |rights: &str, path: &Path| -> Result<()> {
            let path = path.to_str().context("non-UTF-8 rule path")?;
            ensure!(!path.contains(':'), "invalid rule path");
            cmd.arg("--landlock-rule")
                .arg(format!("path-beneath:{rights}:{path}"));
            Ok(())
        };
        grant(
            "read-file,read-dir,write-file,make-dir,make-reg,remove-dir,remove-file,refer,truncate",
            temp,
        )?;
        grant("execute,read-file", &spec.program)?;
        for path in libraries(&spec.program)? {
            grant("execute,read-file,read-dir", &path)?;
        }
        let cache = Path::new("/etc/ld.so.cache");
        if cache.is_file() {
            grant("read-file", cache)?;
        }
    }
    cmd.arg("--").arg(&spec.program);
    Ok(cmd)
}
