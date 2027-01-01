//! Cargo executes dependency code, build scripts and tests. Restrict the whole
//! process tree, including the PATH and writable files that these children see.
//! A missing namespace, mount, utility or filter must never select another mode.
use super::{CommandSpec, Scope, command, filter, identity};
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Deserializer};
use std::{
    fs::{self, File},
    io::{Read, Seek},
    os::unix::fs::MetadataExt,
    path::{Path, PathBuf},
    process::Stdio,
};
use tokio::process::Command;

const ARGS: [&str; 7] = [
    "test",
    "--workspace",
    "--frozen",
    "--offline",
    "--all-targets",
    "--jobs",
    "1",
];
const CONFIG: &str = "[source.crates-io]\nreplace-with = 'clavis-offline'\n[source.clavis-offline]\ndirectory = '/vendor'\n";
const LIBRARIES: [&str; 4] = [
    "/usr/lib/x86_64-linux-gnu",
    "/usr/lib64",
    "/usr/lib/gcc",
    "/usr/libexec/gcc",
];

// Distinguish an omitted vendor tree from a missing/invalid path.
pub(super) fn vendor<'de, D: Deserializer<'de>>(d: D) -> Result<Option<PathBuf>, D::Error> {
    PathBuf::deserialize(d).map(Some)
}

pub(super) struct Toolchain {
    compiler: (u64, u64),
    libraries: PathBuf,
    vendor: Option<Vendor>,
}
struct Vendor {
    dir: PathBuf,
    id: (u64, u64, i64, i64),
}

fn separate(path: &Path, workspace: &Path) -> Result<()> {
    ensure!(
        !path.starts_with(workspace) && !workspace.starts_with(path),
        "Cargo mount overlaps workspace"
    );
    Ok(())
}

fn directory(path: &Path) -> Result<(u64, u64, i64, i64)> {
    let meta = path.symlink_metadata()?;
    ensure!(
        meta.is_dir() && meta.mode() & 0o022 == 0,
        "expected a private or read-only vendor directory"
    );
    Ok((meta.dev(), meta.ino(), meta.ctime(), meta.ctime_nsec()))
}

impl Vendor {
    fn load(path: &Path, workspace: &Path) -> Result<Self> {
        ensure!(
            path.is_absolute() && path.canonicalize()?.as_os_str() == path.as_os_str(),
            "vendor_dir requires a canonical absolute directory"
        );
        separate(path, workspace)?;
        let id = directory(path)?;
        // Avoid exposing an entire home, cache or repository by mistake.
        let mut count = 0;
        for entry in fs::read_dir(path)? {
            let crate_dir = entry?.path();
            count += 1;
            ensure!(
                count <= 4096
                    && crate_dir.symlink_metadata()?.is_dir()
                    && crate_dir.join("Cargo.toml").symlink_metadata()?.is_file()
                    && crate_dir
                        .join(".cargo-checksum.json")
                        .symlink_metadata()?
                        .is_file(),
                "vendor_dir requires vendored packages only"
            );
        }
        ensure!(count > 0, "empty vendor directory");
        Ok(Self {
            dir: path.to_owned(),
            id,
        })
    }
}

fn executable(path: &Path) -> Result<(u64, u64)> {
    let id = identity(path)?;
    let mut magic = [0u8; 4];
    File::open(path)?.read_exact(&mut magic)?;
    ensure!(&magic == b"\x7fELF", "expected a native Cargo toolchain");
    Ok(id)
}

impl Toolchain {
    pub(super) fn load(spec: &CommandSpec, workspace: &Path) -> Result<Self> {
        ensure!(
            spec.check_only && spec.program.ends_with("bin/cargo") && spec.args == ARGS,
            "isolated_cargo requires the fixed offline workspace test profile"
        );
        let snapshot = spec
            .snapshot
            .as_ref()
            .context("isolated_cargo requires a snapshot")?;
        for path in ["Cargo.toml", "Cargo.lock"] {
            snapshot.includes(Path::new(path))?;
        }
        executable(&spec.program)?;
        let bin = spec
            .program
            .parent()
            .context("missing toolchain binaries")?;
        let compiler = executable(&bin.join("rustc"))?;
        let libraries = bin
            .parent()
            .context("missing toolchain")?
            .join("lib")
            .canonicalize()?;
        separate(&libraries, workspace)?;
        ensure!(libraries.join("rustlib").is_dir(), "missing rustlib");
        for path in LIBRARIES {
            separate(&Path::new(path).canonicalize()?, workspace)?;
        }
        let vendor = spec
            .vendor_dir
            .as_deref()
            .map(|p| Vendor::load(p, workspace))
            .transpose()?;
        Ok(Self {
            compiler,
            libraries,
            vendor,
        })
    }

    pub(super) fn verify(&self, spec: &CommandSpec) -> Result<()> {
        ensure!(
            identity(&spec.program)? == spec.identity
                && identity(&spec.program.with_file_name("rustc"))? == self.compiler,
            "configured Cargo toolchain changed"
        );
        if let Some(vendor) = &self.vendor {
            ensure!(
                vendor.id == directory(&vendor.dir)?,
                "configured vendor directory changed"
            );
        }
        Ok(())
    }

    pub(super) fn launch(&self, scope: &Scope, spec: &CommandSpec, temp: &Path) -> Result<Command> {
        self.verify(spec)?;
        // RLIMIT_NPROC does not constrain a host process with real UID 0.
        ensure!(
            !rustix::process::getuid().is_root(),
            "isolated_cargo requires an unprivileged account"
        );
        let cwd = scope.process_cwd();
        let compiler = spec.program.with_file_name("rustc");
        ensure!(
            !cwd.join(".cargo").try_exists()?,
            "workspace Cargo configuration is disabled"
        );
        for path in ["Cargo.toml", "Cargo.lock"] {
            ensure!(
                cwd.join(path).is_file(),
                "expected a regular manifest and lockfile"
            );
        }
        let seconds = spec.timeout_secs.unwrap_or(15);
        let mut rules = filter::sealed(&filter::policy(filter::Mode::Cargo))?;
        rules.rewind()?;
        let mut cmd = command("/usr/bin/prlimit");
        cmd.current_dir(cwd).stdin(Stdio::from(rules)).args([
            &format!("--cpu={seconds}:{seconds}"),
            "--core=0:0",
            "--as=2147483648:2147483648",
            "--nofile=512:512",
            "--nproc=128:128",
            "--fsize=67108864:67108864",
            "--",
            "/usr/bin/setpriv",
            "--no-new-privs",
            "--pdeathsig",
            "KILL",
            "--",
            // Create an empty network namespace before entering Bubblewrap.
            // No loopback setup or external network is needed for Cargo.
            "/usr/bin/unshare",
            "--user",
            "--map-root-user",
            "--net",
            "--",
            "/usr/bin/bwrap",
            "--unshare-pid",
            "--unshare-uts",
            "--unshare-ipc",
            "--die-with-parent",
            "--new-session",
            "--cap-drop",
            "ALL",
            "--hostname",
            "isolated-cargo",
            "--seccomp",
            "0",
        ]);
        for path in LIBRARIES.into_iter().chain(["/usr/bin/cc", "/usr/bin/ld"]) {
            cmd.args(["--ro-bind", path, path]);
        }
        for (from, to) in [
            (&spec.program, "/rust/bin/cargo"),
            (&compiler, "/rust/bin/rustc"),
            (&self.libraries, "/rust/lib"),
        ] {
            cmd.arg("--ro-bind").arg(from).arg(to);
        }
        for dev in ["/dev/null", "/dev/zero", "/dev/random", "/dev/urandom"] {
            cmd.args(["--dev-bind", dev, dev]);
        }
        for (from, to) in [
            ("usr/lib", "/lib"),
            ("usr/lib64", "/lib64"),
            ("usr/bin", "/bin"),
        ] {
            cmd.args(["--symlink", from, to]);
        }
        cmd.args(["--proc", "/proc", "--remount-ro", "/proc"])
            .args(["--size", "268435456", "--tmpfs", "/tmp"])
            .args([
                "--dir",
                "/tmp/home",
                "--dir",
                "/tmp/cargo",
                "--dir",
                "/tmp/target",
            ])
            // The working directory is the already-open snapshot root.
            .args(["--ro-bind", ".", "/workspace", "--chdir", "/workspace"]);
        for (key, value) in [
            ("PATH", "/rust/bin:/usr/bin"),
            ("HOME", "/tmp/home"),
            ("TMPDIR", "/tmp"),
            ("CARGO_HOME", "/tmp/cargo"),
            ("CARGO_NET_OFFLINE", "true"),
            ("CARGO_TARGET_DIR", "/tmp/target"),
            ("CARGO_INCREMENTAL", "0"),
            ("RUSTC", "/rust/bin/rustc"),
            ("CARGO_PROFILE_TEST_DEBUG", "0"),
        ] {
            cmd.args(["--setenv", key, value]);
        }
        if let Some(vendor) = &self.vendor {
            let config = temp.join("config.toml");
            fs::write(&config, CONFIG)?;
            cmd.arg("--ro-bind")
                .arg(&vendor.dir)
                .arg("/vendor")
                .arg("--ro-bind")
                .arg(config)
                .arg("/tmp/cargo/config.toml");
        }
        cmd.args(["--remount-ro", "/", "--", "/rust/bin/cargo"]);
        Ok(cmd)
    }
}
