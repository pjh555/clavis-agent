//! Fixed, host-trusted static checker. The launcher fetches a sealed filter
//! through /proc before installing it. The only input is a sealed descriptor
//! at fd 0. Neither a copied tree nor the live workspace becomes the cwd.
use super::{CommandSpec, command, filter, identity};
use anyhow::{Context, Result, ensure};
use std::{
    fs::{File, OpenOptions},
    os::{
        fd::AsRawFd,
        unix::fs::{FileExt, MetadataExt, OpenOptionsExt},
    },
    process::Stdio,
};
use tokio::process::Command;

pub(super) struct Checker {
    program: File,
    change: (i64, i64),
}

pub(super) struct Launcher {
    filter: File,
    program: File,
}

fn change_time(file: &File) -> Result<(i64, i64)> {
    let meta = file.metadata()?;
    Ok((meta.ctime(), meta.ctime_nsec()))
}

fn descriptor(file: &File) -> String {
    format!("/proc/{}/fd/{}", std::process::id(), file.as_raw_fd())
}

impl Checker {
    pub(super) fn load(profile: &CommandSpec) -> Result<Self> {
        let program = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK | libc::O_NOCTTY)
            .open(&profile.program)
            .context("cannot pin static checker")?;
        let meta = program.metadata()?;
        ensure!(
            (meta.dev(), meta.ino()) == profile.identity
                && meta.nlink() == 1
                && meta.mode() & 0o6022 == 0,
            "checker must be a single-link, non-setid file without group or world write access"
        );
        let change = (meta.ctime(), meta.ctime_nsec());
        validate_static(&program).context("seccomp_stdin requires a static x86-64 ELF checker")?;
        Ok(Self { program, change })
    }
}

impl Launcher {
    pub(super) fn new() -> Result<Self> {
        let filter = filter::sealed(&filter::policy(filter::Mode::Stdin))?;
        let launcher = filter::sealed(include_bytes!(concat!(env!("OUT_DIR"), "/stdin-launcher")))?;
        rustix::fs::fchmod(&launcher, rustix::fs::Mode::RUSR | rustix::fs::Mode::XUSR)?;
        Ok(Self {
            program: launcher,
            filter,
        })
    }

    pub(super) fn launch(
        &self,
        checker: &Checker,
        profile: &CommandSpec,
        input: File,
    ) -> Result<Command> {
        ensure!(
            identity(&profile.program)? == profile.identity
                && change_time(&checker.program)? == checker.change,
            "configured executable changed"
        );
        let seconds = profile.timeout_secs.unwrap_or(15);
        let mut cmd = command("/usr/bin/prlimit");
        cmd.stdin(Stdio::from(input)).args([
            &format!("--cpu={seconds}:{seconds}"),
            "--core=0:0",
            "--fsize=0:0",
            "--nofile=128:128",
            "--as=1073741824:1073741824",
            "--",
            &descriptor(&self.program),
            &descriptor(&self.filter),
            &descriptor(&checker.program),
        ]);
        Ok(cmd)
    }
}

// Reject scripts and dynamically loaded tools up front. This checks the
// native ELF layout and interpreter requirement, not trust in the checker.
fn validate_static(program: &File) -> Result<()> {
    let mut header = [0_u8; 64];
    program.read_exact_at(&mut header, 0)?;
    let field = |i: usize| u16::from_le_bytes([header[i], header[i + 1]]);
    let count = field(56);
    ensure!(
        &header[..7] == b"\x7fELF\x02\x01\x01"
            && matches!(field(16), 2 | 3)
            && field(18) == 62
            && field(52) == 64
            && field(54) == 56
            && (1..=128).contains(&count),
        "invalid executable header"
    );
    let size = program.metadata()?.len();
    let offset = u64::from_le_bytes(header[32..40].try_into()?);
    ensure!(
        offset >= 64
            && offset
                .checked_add(56 * u64::from(count))
                .is_some_and(|end| end <= size),
        "invalid program header range"
    );
    let mut has_load = false;
    for index in 0..u64::from(count) {
        let mut bytes = [0; 4];
        program.read_exact_at(&mut bytes, offset + index * 56)?;
        let kind = u32::from_le_bytes(bytes);
        ensure!(kind != 3, "ELF interpreter prohibited");
        has_load |= kind == 1;
    }
    ensure!(has_load, "no loadable segment");
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    #[ignore = "requires executable memfd and procfs"]
    async fn rejected_filter_never_executes_target() -> Result<()> {
        let directory = tempfile::tempdir()?;
        let marker = directory.path().join("unexpected");
        let launcher = Launcher::new()?;
        for bytes in [&[0; 7][..], &[0; 8][..]] {
            let invalid = filter::sealed(bytes)?;
            let result = command(&descriptor(&launcher.program))
                .arg(descriptor(&invalid))
                .arg("/usr/bin/touch")
                .arg(&marker)
                .stderr(Stdio::piped())
                .output()
                .await?;
            assert_eq!(result.status.code(), Some(125), "{result:?}");
            assert!(result.stderr.starts_with(b"clavis-stdin:"));
            assert!(!marker.exists());
        }
        Ok(())
    }
}
