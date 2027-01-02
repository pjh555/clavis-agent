//! The caller selects a configured job. It never supplies command text, a
//! program, arguments, extra environment variables or a working directory.
use super::{
    blocking::CallLease,
    process::{Job, command},
    scope::Scope,
    spec,
};
use anyhow::{Context, Result, ensure};
use rustix::process::{Pid, Signal, kill_process_group};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    os::unix::fs::MetadataExt,
    path::{Path, PathBuf},
    process::Stdio,
    sync::Arc,
    time::Duration,
};
use tokio::{
    io::{AsyncRead, AsyncReadExt},
    time::timeout,
};

#[cfg(all(
    target_os = "linux",
    target_arch = "x86_64",
    target_pointer_width = "64"
))]
mod cargo;
#[cfg(all(
    target_os = "linux",
    target_arch = "x86_64",
    target_pointer_width = "64"
))]
mod filter;
#[cfg(all(
    target_os = "linux",
    target_arch = "x86_64",
    target_pointer_width = "64"
))]
mod readonly;
#[cfg(all(
    target_os = "linux",
    target_arch = "x86_64",
    target_pointer_width = "64"
))]
mod rustc;

mod snapshot;
#[cfg(all(
    target_os = "linux",
    target_arch = "x86_64",
    target_pointer_width = "64"
))]
mod stdin;

const CAP: usize = 32768;

#[derive(Default, Deserialize, PartialEq)]
#[serde(rename_all = "lowercase")]
enum Sandbox {
    #[default]
    Bubblewrap,
    #[cfg(all(
        target_os = "linux",
        target_arch = "x86_64",
        target_pointer_width = "64"
    ))]
    #[serde(rename = "seccomp_readonly")]
    SeccompReadonly,
    #[cfg(all(
        target_os = "linux",
        target_arch = "x86_64",
        target_pointer_width = "64"
    ))]
    #[serde(rename = "seccomp_stdin")]
    SeccompStdin,
    #[cfg(all(
        target_os = "linux",
        target_arch = "x86_64",
        target_pointer_width = "64"
    ))]
    #[serde(rename = "seccomp_rustc")]
    SeccompRustc,
    #[cfg(all(
        target_os = "linux",
        target_arch = "x86_64",
        target_pointer_width = "64"
    ))]
    #[serde(rename = "landlock_rustc")]
    LandlockRustc,
    #[cfg(all(
        target_os = "linux",
        target_arch = "x86_64",
        target_pointer_width = "64"
    ))]
    #[serde(rename = "isolated_cargo")]
    IsolatedCargo,
    Trusted,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct CommandSpec {
    program: PathBuf,
    #[serde(default)]
    args: Vec<String>,
    timeout_secs: Option<u64>,
    #[serde(default)]
    check_only: bool,
    #[serde(default, deserialize_with = "snapshot::parse")]
    snapshot: Option<snapshot::Inputs>,
    #[cfg(all(
        target_os = "linux",
        target_arch = "x86_64",
        target_pointer_width = "64"
    ))]
    #[serde(default, deserialize_with = "cargo::vendor")]
    vendor_dir: Option<PathBuf>,
    #[cfg(all(
        target_os = "linux",
        target_arch = "x86_64",
        target_pointer_width = "64"
    ))]
    #[serde(skip)]
    cargo: Option<cargo::Toolchain>,
    #[serde(skip)]
    identity: (u64, u64),
    #[cfg(all(
        target_os = "linux",
        target_arch = "x86_64",
        target_pointer_width = "64"
    ))]
    #[serde(skip)]
    checker: Option<stdin::Checker>,
}

#[derive(Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub(crate) struct Profiles {
    enabled: bool,
    sandbox: Sandbox,
    commands: BTreeMap<String, CommandSpec>,
    #[cfg(all(
        target_os = "linux",
        target_arch = "x86_64",
        target_pointer_width = "64"
    ))]
    #[serde(skip)]
    launcher: Option<stdin::Launcher>,
}

fn valid_name(name: &str) -> bool {
    (1..=64).contains(&name.len())
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_'))
}

pub(crate) fn profile_name(args: &Value) -> Result<&str> {
    let name = args["name"]
        .as_str()
        .context("expected a command profile name")?;
    ensure!(
        args.as_object().is_some_and(|a| a.len() == 1) && valid_name(name),
        "only a command profile name is accepted"
    );
    Ok(name)
}

fn identity(path: &Path) -> Result<(u64, u64)> {
    let meta = path.symlink_metadata().context("command unavailable")?;
    ensure!(
        meta.is_file() && meta.mode() & 0o111 != 0,
        "expected an executable file"
    );
    Ok((meta.dev(), meta.ino()))
}

impl Sandbox {
    fn snapshot_backend(&self) -> Option<&'static str> {
        match self {
            Self::Bubblewrap => Some("bubblewrap"),
            Self::Trusted => Some("trusted"),
            #[cfg(all(
                target_os = "linux",
                target_arch = "x86_64",
                target_pointer_width = "64"
            ))]
            Self::IsolatedCargo => Some("isolated_cargo"),
            #[cfg(all(
                target_os = "linux",
                target_arch = "x86_64",
                target_pointer_width = "64"
            ))]
            Self::SeccompReadonly => None,
            #[cfg(all(
                target_os = "linux",
                target_arch = "x86_64",
                target_pointer_width = "64"
            ))]
            Self::SeccompStdin => Some("seccomp_stdin"),
            #[cfg(all(
                target_os = "linux",
                target_arch = "x86_64",
                target_pointer_width = "64"
            ))]
            Self::SeccompRustc => Some("seccomp_rustc"),
            #[cfg(all(
                target_os = "linux",
                target_arch = "x86_64",
                target_pointer_width = "64"
            ))]
            Self::LandlockRustc => Some("landlock_rustc"),
        }
    }
}
impl Profiles {
    pub(crate) fn new(root: &Path, cfg: &Value) -> Result<Self> {
        let Some(data) = cfg.get("execution") else {
            return Ok(Self::default());
        };
        let mut profiles: Self =
            serde_json::from_value(data.clone()).context("invalid execution configuration")?;
        if !profiles.enabled || cfg["permissions"]["commands"] != true {
            return Ok(Self::default());
        }
        ensure!(
            (1..=64).contains(&profiles.commands.len()),
            "configure 1 to 64 command profiles"
        );
        let workspace = root.canonicalize()?;
        for (name, item) in &mut profiles.commands {
            ensure!(valid_name(name), "invalid command profile name");
            ensure!(
                item.program.is_absolute(),
                "expected absolute executable path"
            );
            item.program = item.program.canonicalize().context("command unavailable")?;
            ensure!(
                !item.program.starts_with(&workspace),
                "keep executable outside workspace"
            );
            let basename = item
                .program
                .file_name()
                .and_then(|p| p.to_str())
                .context("invalid program")?;
            ensure!(
                !matches!(
                    basename,
                    "sh" | "bash"
                        | "dash"
                        | "zsh"
                        | "ksh"
                        | "fish"
                        | "csh"
                        | "tcsh"
                        | "ash"
                        | "busybox"
                        | "env"
                        | "xargs"
                        | "sudo"
                        | "bwrap"
                ),
                "direct shell and launcher profiles are disabled"
            );
            item.identity = identity(&item.program)?;
            if profiles.sandbox == Sandbox::Bubblewrap {
                ensure!(
                    item.program.starts_with("/usr"),
                    "sandboxed programs must be under /usr"
                );
            }
            #[cfg(all(
                target_os = "linux",
                target_arch = "x86_64",
                target_pointer_width = "64"
            ))]
            if profiles.sandbox == Sandbox::SeccompReadonly {
                ensure!(
                    item.check_only,
                    "seccomp_readonly requires check_only profiles"
                );
            }
            #[cfg(all(
                target_os = "linux",
                target_arch = "x86_64",
                target_pointer_width = "64"
            ))]
            if matches!(
                profiles.sandbox,
                Sandbox::SeccompRustc | Sandbox::LandlockRustc
            ) {
                rustc::validate(item, &workspace)?;
            }
            #[cfg(all(
                target_os = "linux",
                target_arch = "x86_64",
                target_pointer_width = "64"
            ))]
            if profiles.sandbox == Sandbox::SeccompStdin {
                item.snapshot
                    .as_ref()
                    .context("seccomp_stdin requires snapshot")?
                    .single_path()?;
                item.checker = Some(stdin::Checker::load(item)?);
            }
            #[cfg(all(
                target_os = "linux",
                target_arch = "x86_64",
                target_pointer_width = "64"
            ))]
            if profiles.sandbox == Sandbox::IsolatedCargo {
                item.cargo = Some(cargo::Toolchain::load(item, &workspace)?);
            } else {
                ensure!(
                    item.vendor_dir.is_none(),
                    "vendor_dir requires isolated_cargo"
                );
            }
            if item.snapshot.is_some() {
                ensure!(
                    item.check_only
                        && cfg["permissions"]["files_read"] == true
                        && profiles.sandbox.snapshot_backend().is_some(),
                    "snapshot requires files_read, check_only and a supported build backend"
                );
            }
            // Each isolated Cargo invocation rebuilds its frozen snapshot from scratch.
            let max_secs = if profiles.sandbox.snapshot_backend() == Some("isolated_cargo") {
                180
            } else {
                40
            };
            ensure!(
                (1..=max_secs).contains(&item.timeout_secs.unwrap_or(15)),
                "command timeout must be between 1 and {max_secs} seconds"
            );
            ensure!(
                item.args.len() <= 64
                    && item
                        .args
                        .iter()
                        .all(|a| a.len() <= 4096 && !a.contains('\0'))
                    && item.args.iter().map(String::len).sum::<usize>() <= 32768,
                "invalid command arguments"
            );
        }
        #[cfg(all(
            target_os = "linux",
            target_arch = "x86_64",
            target_pointer_width = "64"
        ))]
        if profiles.sandbox == Sandbox::SeccompStdin {
            profiles.launcher = Some(stdin::Launcher::new()?);
        }
        Ok(profiles)
    }
    pub(crate) fn check_only(&self, name: &str) -> bool {
        self.commands.get(name).is_some_and(|job| job.check_only)
    }
    pub(crate) fn tools(&self, tools: &mut Vec<Value>) {
        if self.commands.is_empty() {
            return;
        }
        let names: Vec<_> = self.commands.keys().collect();
        tools.push(spec("run_command","Run a fixed host command profile in the workspace. Check verified, exit_code, stdout and stderr. Arguments are fixed by the host.","commands","write",json!({"name":{"type":"string","enum":names}}), &["name"]));
    }

    pub(crate) async fn run(
        &self,
        scope: Arc<Scope>,
        name: &str,
        lease: &CallLease,
    ) -> Result<Value> {
        let profile = self
            .commands
            .get(name)
            .context("command profile not available")?;
        let Some(inputs) = &profile.snapshot else {
            return self.execute(&scope, name, profile, None).await;
        };
        let backend = self
            .sandbox
            .snapshot_backend()
            .context("unsupported snapshot backend")?;
        timeout(
            Duration::from_secs(profile.timeout_secs.unwrap_or(15)),
            async {
                let source = scope.clone();
                let selected = inputs.clone();
                #[cfg(all(
                    target_os = "linux",
                    target_arch = "x86_64",
                    target_pointer_width = "64"
                ))]
                if self.sandbox == Sandbox::SeccompStdin {
                    let checker = profile.checker.as_ref().context("missing pinned checker")?;
                    let (digest, file) = lease.run(move || selected.stream(&source)).await?;
                    let launcher = self.launcher.as_ref().context("missing stdin launcher")?;
                    let child = launcher.launch(checker, profile, file)?;
                    let mut output = self.collect_child(child, name, profile).await?;
                    let selected = inputs.clone();
                    return lease
                        .run(move || {
                            selected.finish_stream(&scope, digest, &mut output, backend);
                            Ok(output)
                        })
                        .await;
                }
                let copy = lease
                    .run(move || snapshot::Snapshot::create(&source, &selected))
                    .await?;
                let mut output = self
                    .execute(&copy.workspace, name, profile, Some(copy.temp()))
                    .await?;
                let selected = inputs.clone();
                lease
                    .run(move || {
                        copy.finish(&scope, &selected, &mut output, backend)?;
                        Ok(output)
                    })
                    .await
            },
        )
        .await
        .context("tool timeout, snapshot command cancelled")?
    }

    async fn execute(
        &self,
        scope: &Scope,
        name: &str,
        profile: &CommandSpec,
        temp: Option<&Path>,
    ) -> Result<Value> {
        ensure!(
            identity(&profile.program)? == profile.identity,
            "configured executable changed"
        );
        let program = profile.program.to_str().context("invalid executable")?;
        let launch = |exe: &str| {
            if temp.is_none() {
                return command(exe);
            }
            let seconds = profile.timeout_secs.unwrap_or(15);
            let mut cmd = command("/usr/bin/prlimit");
            cmd.args([
                &format!("--cpu={seconds}:{seconds}"),
                "--core=0:0",
                "--fsize=67108864:67108864",
                "--nofile=512:512",
                "--",
            ])
            .arg(exe);
            cmd
        };
        let child = match self.sandbox {
            #[cfg(all(
                target_os = "linux",
                target_arch = "x86_64",
                target_pointer_width = "64"
            ))]
            Sandbox::SeccompStdin => anyhow::bail!("missing stdin snapshot"),
            #[cfg(all(
                target_os = "linux",
                target_arch = "x86_64",
                target_pointer_width = "64"
            ))]
            Sandbox::SeccompReadonly => {
                readonly::launch(scope, program, profile.timeout_secs.unwrap_or(15))?
            }
            #[cfg(all(
                target_os = "linux",
                target_arch = "x86_64",
                target_pointer_width = "64"
            ))]
            Sandbox::SeccompRustc | Sandbox::LandlockRustc => rustc::launch(
                scope,
                profile,
                temp.context("missing rustc snapshot")?,
                self.sandbox == Sandbox::LandlockRustc,
            )?,
            #[cfg(all(
                target_os = "linux",
                target_arch = "x86_64",
                target_pointer_width = "64"
            ))]
            Sandbox::IsolatedCargo => profile
                .cargo
                .as_ref()
                .context("missing Cargo configuration")?
                .launch(scope, profile, temp.context("missing Cargo snapshot")?)?,
            Sandbox::Trusted => {
                let mut cmd = launch(program);
                if let Some(dir) = temp {
                    cmd.env("HOME", dir)
                        .env("TMPDIR", dir)
                        .env("CARGO_NET_OFFLINE", "true");
                }
                cmd.current_dir(scope.process_cwd()).stdin(Stdio::null());
                cmd
            }
            Sandbox::Bubblewrap => {
                let mut cmd = launch("/usr/bin/bwrap");
                // Pass the already-open workspace root via descriptor 0. The
                // path cannot be redirected by replacing the workspace name.
                if temp.is_some() {
                    cmd.args(["--setenv", "CARGO_NET_OFFLINE", "true"]);
                }
                cmd.stdin(Stdio::from(scope.mount_fd()?)).args([
                    "--unshare-all",
                    "--unshare-net",
                    "--die-with-parent",
                    "--new-session",
                    "--cap-drop",
                    "ALL",
                    "--ro-bind",
                    "/usr",
                    "/usr",
                    "--ro-bind-try",
                    "/lib",
                    "/lib",
                    "--ro-bind-try",
                    "/lib64",
                    "/lib64",
                    "--ro-bind-try",
                    "/bin",
                    "/bin",
                    "--proc",
                    "/proc",
                    "--dev",
                    "/dev",
                    "--tmpfs",
                    "/tmp",
                    "--setenv",
                    "HOME",
                    "/tmp",
                    "--bind-fd",
                    "0",
                    "/workspace",
                    "--chdir",
                    "/workspace",
                    "--",
                    program,
                ]);
                cmd
            }
        };
        let output = self.collect_child(child, name, profile).await?;
        #[cfg(all(
            target_os = "linux",
            target_arch = "x86_64",
            target_pointer_width = "64"
        ))]
        if let Some(toolchain) = &profile.cargo {
            toolchain.verify(profile)?;
        }
        Ok(output)
    }

    async fn collect_child(
        &self,
        mut child: tokio::process::Command,
        name: &str,
        profile: &CommandSpec,
    ) -> Result<Value> {
        let mut job = Job(child
            .args(&profile.args)
            .stderr(Stdio::piped())
            .spawn()
            .context("could not start command")?);
        let group = job
            .0
            .id()
            .and_then(|raw| Pid::from_raw(raw as i32))
            .context("command did not start")?;
        let out = job.0.stdout.take().context("missing stdout")?;
        let err = job.0.stderr.take().context("missing stderr")?;
        // Job also kills the process group on cancellation or timeout. After
        // reaping the leader, stop any remaining helpers holding pipes open.
        let wait = async {
            let status = job.0.wait().await?;
            let _ = kill_process_group(group, Signal::KILL);
            std::io::Result::Ok(status)
        };
        let (status, (stdout, out_cap), (stderr, err_cap)) = timeout(
            Duration::from_secs(profile.timeout_secs.unwrap_or(15)),
            async { tokio::try_join!(wait, collect(out), collect(err)) },
        )
        .await
        .context("tool timeout, check command effects before retry")??;
        #[cfg(all(
            target_os = "linux",
            target_arch = "x86_64",
            target_pointer_width = "64"
        ))]
        if self.sandbox == Sandbox::SeccompStdin
            && !status.success()
            && (stderr.starts_with("prlimit:") || stderr.starts_with("clavis-stdin:"))
        {
            anyhow::bail!(
                "stdin launcher failed, check seccomp, executable memfd, procfs and prlimit support"
            );
        }
        #[cfg(all(
            target_os = "linux",
            target_arch = "x86_64",
            target_pointer_width = "64"
        ))]
        if matches!(
            self.sandbox,
            Sandbox::SeccompReadonly | Sandbox::SeccompRustc | Sandbox::LandlockRustc
        ) && (stderr.starts_with("prlimit:") || stderr.starts_with("setpriv:"))
        {
            anyhow::bail!("restricted launcher failed, check kernel, prlimit and setpriv support");
        }
        if profile.snapshot.is_some()
            && !status.success()
            && ["prlimit:", "bwrap:", "unshare:", "setpriv:"]
                .iter()
                .any(|prefix| stderr.starts_with(prefix))
        {
            anyhow::bail!("snapshot launcher failed, verify the configured backend");
        }
        Ok(
            json!({"name":name,"exit_code":status.code(),"verified":status.success(),
            "stdout":stdout,"stderr":stderr,"truncated":out_cap || err_cap}),
        )
    }
}

/// Drain both streams concurrently even after reaching the retention cap.
/// A full pipe must never cause a child process to stall on output.
async fn collect(mut source: impl AsyncRead + Unpin) -> std::io::Result<(String, bool)> {
    let mut data = Vec::new();
    let mut buf = [0; 8192];
    let mut truncated = false;
    loop {
        let n = source.read(&mut buf).await?;
        if n == 0 {
            break;
        }
        let keep = n.min(CAP - data.len());
        data.extend_from_slice(&buf[..keep]);
        truncated |= keep < n;
    }
    Ok((String::from_utf8_lossy(&data).into_owned(), truncated))
}
