//! A profile can mirror an explicit set of source files in a disposable tree.
//! This keeps relative build products separate from the original workspace.
//! Bubblewrap and isolated_cargo add a separate filesystem namespace.
use crate::scope::{Scope, file_name};
use anyhow::{Context, Result, ensure};
use ring::digest::{Context as Digest, SHA256};
use rustix::fs::{self, Dir, Mode, OFlags, ResolveFlags};
use serde::{Deserialize, Deserializer};
use serde_json::{Value, json};
use std::{
    collections::BTreeSet,
    fs::{self as stdfs, File, OpenOptions},
    io::Write,
    os::unix::{
        ffi::OsStrExt,
        fs::{MetadataExt, OpenOptionsExt, PermissionsExt},
    },
    path::{Path, PathBuf},
};
use tempfile::{Builder, TempDir};

const MAX_INPUTS: usize = 64;
const MAX_ENTRIES: usize = 1024;
const MAX_DEPTH: usize = 12;
const MAX_BYTES: usize = 32 * 1024 * 1024;

#[derive(Clone)]
pub(super) struct Inputs(Vec<PathBuf>);

// An explicit null or an empty list must not silently select the live workspace.
pub(super) fn parse<'de, D: Deserializer<'de>>(d: D) -> Result<Option<Inputs>, D::Error> {
    let paths = Vec::<PathBuf>::deserialize(d)?;
    validate(paths).map(Some).map_err(serde::de::Error::custom)
}

fn validate(mut paths: Vec<PathBuf>) -> Result<Inputs> {
    ensure!(
        (1..=MAX_INPUTS).contains(&paths.len()),
        "snapshot requires 1 to 64 input paths"
    );
    paths.sort();
    for (i, path) in paths.iter().enumerate() {
        validate_path(path)?;
        ensure!(
            !paths[..i].iter().any(|other| path.starts_with(other)),
            "overlapping snapshot paths"
        );
    }
    Ok(Inputs(paths))
}

fn validate_path(path: &Path) -> Result<()> {
    file_name(path)?;
    ensure!(
        path.components().count() <= MAX_DEPTH
            && path.components().collect::<PathBuf>().as_os_str() == path.as_os_str()
            && !path.starts_with(".")
            && !path
                .iter()
                .any(|part| part.as_bytes().starts_with(b".clavis-")),
        "snapshot needs normalized input paths up to 12 components"
    );
    Ok(())
}

pub(super) struct Snapshot {
    root: TempDir,
    pub(super) workspace: Scope,
    manifest: Manifest,
}

#[derive(PartialEq)]
pub(super) struct Manifest {
    digest: String,
    files: usize,
    bytes: usize,
}

impl Snapshot {
    pub(super) fn create(source: &Scope, inputs: &Inputs) -> Result<Self> {
        // Use a fixed private parent rather than inheriting a caller's TMPDIR,
        // which could point to the very workspace being mirrored.
        let temp_parent = stdfs::canonicalize("/tmp")?;
        ensure!(
            !temp_parent.starts_with(source.process_cwd().canonicalize()?),
            "snapshot temporary directory must be outside workspace"
        );
        let root = Builder::new()
            .prefix("clavis-build-")
            .permissions(stdfs::Permissions::from_mode(0o700))
            .tempdir_in(temp_parent)?;
        let work = root.path().join("source");
        let workspace = Scope::new(&work)?;
        let manifest = inputs.walk(source, Some(&work))?;
        ensure!(manifest.files > 0, "snapshot contains no regular files");
        Ok(Self {
            root,
            workspace,
            manifest,
        })
    }

    pub(super) fn temp(&self) -> &Path {
        self.root.path()
    }

    pub(super) fn finish(
        self,
        source: &Scope,
        inputs: &Inputs,
        output: &mut Value,
        backend: &str,
    ) -> Result<()> {
        // Check against the source, never the build products. The command may
        // freely modify its disposable copies, but an external source change
        // must invalidate even a zero exit code.
        self.root
            .close()
            .context("could not clean build directory")?;
        let unchanged = inputs
            .walk(source, None)
            .is_ok_and(|after| after == self.manifest);
        self.manifest.report(output, backend, unchanged);
        Ok(())
    }
}

impl Manifest {
    fn new(hash: Digest, files: usize, bytes: usize) -> Self {
        let digest = hash
            .finish()
            .as_ref()
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect();
        Self {
            digest,
            files,
            bytes,
        }
    }
    fn report(self, output: &mut Value, backend: &str, unchanged: bool) {
        output["snapshot"] = json!({"backend":backend,"files":self.files,"bytes":self.bytes,
             "source_sha256":self.digest,"unchanged":unchanged});
        if !unchanged {
            output["status"] = json!("stale");
            output["verified"] = json!(false);
            // No failed-check retry on an obsolete set of diagnostics.
            output["exit_code"] = Value::Null;
            output["stdout"] = json!("");
            output["stderr"] = json!("snapshot sources changed during the check");
        }
    }
}

fn absorb(hash: &mut Digest, data: &[u8]) {
    hash.update(&(data.len() as u64).to_be_bytes());
    hash.update(data);
}

// Preserve the same owner-execute bit in disk and stdin manifests.
fn absorb_file(hash: &mut Digest, meta: &stdfs::Metadata, data: &[u8]) -> u32 {
    let mode = if meta.mode() & 0o100 != 0 {
        0o700u32
    } else {
        0o600
    };
    hash.update(b"f");
    hash.update(&mode.to_be_bytes());
    absorb(hash, data);
    mode
}

#[cfg(all(
    target_os = "linux",
    target_arch = "x86_64",
    target_pointer_width = "64"
))]
impl Inputs {
    pub(super) fn single_path(&self) -> Result<&Path> {
        ensure!(
            self.0.len() == 1,
            "seccomp_stdin requires exactly one snapshot file"
        );
        Ok(&self.0[0])
    }

    fn single(&self, source: &Scope) -> Result<(Manifest, Vec<u8>)> {
        let path = self.single_path()?;
        let probe = inspect(&source.mount_fd()?, path)?;
        let before = probe.metadata()?;
        ensure!(
            before.is_file() && before.nlink() == 1,
            "expected a single-link snapshot file"
        );
        let (data, meta) = source.snapshot(path)?;
        ensure!(
            (before.dev(), before.ino()) == (meta.dev(), meta.ino()),
            "snapshot input changed during capture"
        );
        let mut hash = Digest::new(&SHA256);
        absorb(&mut hash, path.as_os_str().as_bytes());
        absorb_file(&mut hash, &meta, &data);
        Ok((Manifest::new(hash, 1, data.len()), data))
    }

    pub(super) fn stream(&self, source: &Scope) -> Result<(Manifest, File)> {
        use std::io::Seek;
        let (manifest, data) = self.single(source)?;
        let mut input = super::filter::sealed(&data)?;
        fs::fchmod(&input, Mode::RUSR)?;
        input.rewind()?;
        Ok((manifest, input))
    }

    pub(super) fn finish_stream(
        &self,
        source: &Scope,
        manifest: Manifest,
        output: &mut Value,
        backend: &str,
    ) {
        let unchanged = self
            .single(source)
            .is_ok_and(|(after, _)| after == manifest);
        manifest.report(output, backend, unchanged);
    }
}

impl Inputs {
    #[cfg(all(
        target_os = "linux",
        target_arch = "x86_64",
        target_pointer_width = "64"
    ))]
    pub(super) fn includes(&self, path: &Path) -> Result<()> {
        validate_path(path)?;
        ensure!(
            self.0.iter().any(|item| path.starts_with(item)),
            "entry point must be in snapshot"
        );
        Ok(())
    }
    fn walk(&self, source: &Scope, destination: Option<&Path>) -> Result<Manifest> {
        let root = source.mount_fd()?;
        let mut pending: BTreeSet<PathBuf> = self.0.iter().cloned().collect();
        let mut entries = pending.len();
        let (mut files, mut bytes) = (0, 0);
        let mut hash = Digest::new(&SHA256);
        while let Some(path) = pending.pop_first() {
            let probe = inspect(&root, &path)?;
            let meta = probe.metadata()?;
            absorb(&mut hash, path.as_os_str().as_bytes());
            if meta.is_dir() {
                hash.update(b"d");
                if let Some(base) = destination {
                    stdfs::create_dir_all(base.join(&path))?;
                }
                let dir = fs::openat(
                    &probe,
                    ".",
                    OFlags::DIRECTORY | OFlags::CLOEXEC,
                    Mode::empty(),
                )?;
                for entry in Dir::read_from(&dir)? {
                    let entry = entry?;
                    let name = entry
                        .file_name()
                        .to_str()
                        .context("non UTF-8 snapshot entry")?;
                    if name == "." || name == ".." {
                        continue;
                    }
                    entries += 1;
                    ensure!(entries <= MAX_ENTRIES, "snapshot exceeds 1024 entries");
                    let child = path.join(name);
                    validate_path(&child)?;
                    ensure!(pending.insert(child), "duplicate snapshot entry");
                }
            } else {
                ensure!(
                    meta.is_file() && meta.nlink() == 1,
                    "snapshot refuses symlinks, hard links and special files"
                );
                ensure!(
                    meta.len() <= (MAX_BYTES - bytes) as u64,
                    "snapshot exceeds 32 MiB"
                );
                let data = source.read(&path)?;
                bytes += data.len();
                ensure!(bytes <= MAX_BYTES, "snapshot exceeds 32 MiB");
                files += 1;
                let mode = absorb_file(&mut hash, &meta, &data);
                if let Some(base) = destination {
                    let dest = base.join(&path);
                    stdfs::create_dir_all(dest.parent().context("missing scratch parent")?)?;
                    OpenOptions::new()
                        .create_new(true)
                        .write(true)
                        .mode(mode)
                        .open(dest)?
                        .write_all(&data)?;
                }
            }
        }
        Ok(Manifest::new(hash, files, bytes))
    }
}

// Inspect before I/O so pipes, devices and sockets cannot block the walker.
// Every path starts at the pinned root. Directory entries are not trusted.
fn inspect(root: &File, path: &Path) -> Result<File> {
    Ok(File::from(
        fs::openat2(
            root,
            path,
            OFlags::PATH | OFlags::CLOEXEC | OFlags::NOFOLLOW,
            Mode::empty(),
            ResolveFlags::BENEATH | ResolveFlags::NO_SYMLINKS | ResolveFlags::NO_XDEV,
        )
        .context("cannot open snapshot input")?,
    ))
}

#[cfg(all(
    test,
    target_os = "linux",
    target_arch = "x86_64",
    target_pointer_width = "64"
))]
mod tests {
    use super::*;

    #[test]
    fn stdin_and_tree_manifest_match_and_deleted_input_is_stale() -> Result<()> {
        let root = tempfile::tempdir()?;
        let source = Scope::new(root.path())?;
        let path = root.path().join("data");
        stdfs::write(&path, b"binary\x00\xff")?;
        let inputs = validate(vec!["data".into()])?;
        let (manifest, bytes) = inputs.single(&source)?;
        assert_eq!(bytes, b"binary\x00\xff");
        assert!(manifest == inputs.walk(&source, None)?);
        stdfs::remove_file(path)?;
        let mut output = json!({"verified":true,"stdout":"old","exit_code":0});
        inputs.finish_stream(&source, manifest, &mut output, "seccomp_stdin");
        assert_eq!(output["status"], "stale");
        assert_eq!(output["verified"], false);
        assert_eq!(output["stdout"], "");
        assert!(output["exit_code"].is_null());
        Ok(())
    }
}
