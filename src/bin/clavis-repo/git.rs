//! Read only explicitly selected files at a pinned commit. Neither Git nor the
//! model is ever asked to apply anything to the user's worktree or index.
use anyhow::{Context, Result, ensure};
use rustix::fs::{Mode, OFlags, ResolveFlags, openat2};
use serde::Deserialize;
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::{self, File},
    io::{BufRead, BufReader, Read, Write},
    os::unix::fs::{MetadataExt, PermissionsExt},
    path::{Path, PathBuf},
    process::{Command, Stdio},
};

const MAX_FILE: usize = 2 * 1024 * 1024;
const MAX_TOTAL: usize = 16 * 1024 * 1024;
const WRAPPER: &str = "clavis_entry.rs";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Job {
    pub root: PathBuf,
    pub worktree: Option<super::worktree::Plan>,
    pub goal: String,
    #[serde(default)]
    pub inputs: Vec<String>,
    #[serde(default)]
    pub discover_rust: bool,
    pub cargo_scope: Option<String>,
    pub commit: Option<String>,
    pub vendor_dir: Option<PathBuf>,
    pub editable: Vec<String>,
    #[serde(default)]
    pub entry: String,
    #[serde(default)]
    pub edition: String,
    pub sandbox: String,
    #[serde(default)]
    pub module: bool,
    #[serde(default)]
    pub semantic: bool,
}

impl Job {
    pub fn cargo(&self) -> bool {
        self.sandbox == "isolated_cargo"
    }
    fn validate(&self) -> Result<()> {
        if self.cargo() {
            ensure!(
                !self.module && self.edition.is_empty() && self.entry.is_empty(),
                "Cargo determines edition and entry from manifests"
            );
            ensure!(
                self.inputs.iter().any(|p| p == "Cargo.toml")
                    && self.inputs.iter().any(|p| p == "Cargo.lock"),
                "Cargo requires Cargo.toml and Cargo.lock at the root"
            );
            ensure!(
                self.editable.iter().all(|p| p.ends_with(".rs")
                    && !p
                        .split('/')
                        .any(|part| matches!(part, "tests" | "benches" | "build.rs"))),
                "only Rust sources outside tests, benches and build.rs can be edited"
            );
            if let Some(vendor) = &self.vendor_dir {
                ensure!(
                    vendor.is_absolute() && vendor.is_dir(),
                    "expected an absolute vendor directory"
                );
                let v = vendor.canonicalize()?;
                ensure!(
                    !v.starts_with(&self.root) && !self.root.starts_with(&v),
                    "keep vendored sources separate from the repository"
                );
            }
        } else {
            ensure!(
                !self.discover_rust
                    && self.cargo_scope.is_none()
                    && self.vendor_dir.is_none()
                    && matches!(self.sandbox.as_str(), "landlock_rustc" | "seccomp_rustc"),
                "choose an explicit sandbox; discovery and vendor_dir require isolated_cargo"
            );
            ensure!(
                matches!(self.edition.as_str(), "2021" | "2024"),
                "unsupported Rust edition"
            );
            ensure!(
                self.entry.ends_with(".rs") && self.inputs.contains(&self.entry),
                "entry must be a selected Rust file"
            );
        }
        ensure!(
            !self.goal.trim().is_empty() && self.goal.len() <= 8192,
            "expected a bounded goal"
        );
        ensure!(
            (1..=if self.cargo() { 512 } else { 63 }).contains(&self.inputs.len())
                && (1..=8).contains(&self.editable.len()),
            "expected 1-63 single-crate or 1-512 Cargo inputs and 1-8 editable files"
        );
        for list in [&self.inputs, &self.editable] {
            ensure!(
                list.iter().collect::<BTreeSet<_>>().len() == list.len(),
                "duplicate path"
            );
        }
        for p in &self.inputs {
            ensure!(
                p.len() <= 1024
                    && p != WRAPPER
                    && p.split('/').count() <= 12
                    && p.split('/').all(|s| !s.is_empty()
                        && s.len() <= 255
                        && !s.starts_with(['.', '-'])
                        && s.bytes()
                            .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))),
                "invalid input path"
            );
        }
        ensure!(
            self.editable.iter().all(|p| self.inputs.contains(p)),
            "entry and editable paths must be selected inputs"
        );
        Ok(())
    }
}

fn command(root: &Path) -> Command {
    let mut cmd = Command::new("/usr/bin/git");
    cmd.env_clear()
        .env("HOME", "/nonexistent")
        .env("PATH", "/usr/bin:/bin")
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env("GIT_TERMINAL_PROMPT", "0")
        .env("GIT_NO_LAZY_FETCH", "1")
        .env("GIT_CEILING_DIRECTORIES", root.parent().unwrap_or(root))
        .current_dir(root)
        .args([
            "--no-optional-locks",
            "--no-replace-objects",
            "--literal-pathspecs",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "protocol.allow=never",
        ]);
    cmd
}

fn git(root: &Path, args: &[&str]) -> Result<Vec<u8>> {
    let mut child = command(root)
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()?;
    let mut output = Vec::new();
    let read = child
        .stdout
        .take()
        .context("git unavailable")?
        .take(16 * 1024 * 1024 + 1)
        .read_to_end(&mut output);
    let status = child.wait()?;
    ensure!(
        read? <= 16 * 1024 * 1024 && status.success(),
        "git {} failed or metadata too large",
        args[0]
    );
    Ok(output)
}

fn revision(root: &Path) -> Result<String> {
    let bytes = git(root, &["rev-parse", "--verify", "HEAD^{commit}"])?;
    let id = std::str::from_utf8(&bytes)?.trim_end();
    ensure!(
        matches!(id.len(), 40 | 64) && id.bytes().all(|b| b.is_ascii_hexdigit()),
        "invalid HEAD"
    );
    Ok(id.to_owned())
}

struct Blob {
    bytes: Vec<u8>,
    mode: u32,
    index: Vec<u8>,
}

// Keep cost proportional to selected bytes, without spawning Git per blob.
// Both length and identity must match the immutable tree before reading a body.
fn read_blobs(
    root: &Path,
    inputs: &[String],
    records: &BTreeMap<&str, &str>,
    cap: usize,
) -> Result<BTreeMap<String, Blob>> {
    let mut batch = command(root)
        .args(["cat-file", "--batch"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()?;
    let result = (|| {
        let mut req = batch.stdin.take().context("missing Git input")?;
        let mut out = BufReader::new(batch.stdout.take().context("missing Git output")?);
        let mut total = 0;
        let mut blobs = BTreeMap::new();
        for path in inputs {
            let header = records
                .get(path.as_str())
                .context("expected a tracked file")?;
            let parts: Vec<_> = header.split_ascii_whitespace().collect();
            let [mode, "blob", oid, size] = parts.as_slice() else {
                anyhow::bail!("expected regular Git blob at {path}")
            };
            ensure!(
                matches!(*mode, "100644" | "100755")
                    && matches!(oid.len(), 40 | 64)
                    && oid.bytes().all(|b| b.is_ascii_hexdigit()),
                "unsupported Git mode or blob"
            );
            let size = size.parse::<usize>()?;
            ensure!(
                size <= MAX_FILE && total + size <= cap,
                "input size limit exceeded"
            );
            total += size;
            writeln!(req, "{oid}")?;
            let mut answer = String::new();
            out.read_line(&mut answer)?;
            ensure!(
                answer == format!("{oid} blob {size}\n"),
                "unexpected Git response"
            );
            let mut bytes = vec![0; size + 1];
            out.read_exact(&mut bytes)?;
            ensure!(
                bytes.pop() == Some(b'\n')
                    && !bytes.contains(&0)
                    && std::str::from_utf8(&bytes).is_ok(),
                "UTF-8 text inputs only"
            );
            let index = format!("{mode} {oid} 0\t{path}").into_bytes();
            blobs.insert(
                path.clone(),
                Blob {
                    bytes,
                    mode: if *mode == "100755" { 0o755 } else { 0o644 },
                    index,
                },
            );
        }
        Ok::<_, anyhow::Error>(blobs)
    })();
    let status = batch.wait()?;
    let blobs = result?;
    ensure!(status.success(), "Git object reader failed");
    Ok(blobs)
}

fn rows(tree: &[u8]) -> BTreeMap<&str, &str> {
    let mut records = BTreeMap::new();
    for row in tree.split(|b| *b == 0).filter(|r| !r.is_empty()) {
        let Some((header, path)) = std::str::from_utf8(row)
            .ok()
            .and_then(|r| r.split_once('\t'))
        else {
            continue;
        };
        records.insert(path, header);
    }
    records
}

pub struct Repo {
    pub head: String,
    blobs: BTreeMap<String, Blob>,
}

impl Repo {
    // A stand-alone query inspects a pinned commit, never the working tree.
    // Paths from this mode are never joined to host filesystem paths.
    pub fn for_index(path: &Path) -> Result<Self> {
        let root = path.canonicalize()?;
        ensure!(
            git(&root, &["rev-parse", "--show-toplevel"])?
                == [root.as_os_str().as_encoded_bytes(), b"\n"].concat(),
            "select the Git worktree root"
        );
        let head = revision(&root)?;
        let tree = git(&root, &["ls-tree", "-r", "-l", "-z", &head])?;
        let records = rows(&tree);
        let selected: Vec<String> = records
            .iter()
            .filter(|(path, header)| {
                (path.ends_with(".rs") || path.rsplit('/').next() == Some("Cargo.toml"))
                    && !path.split('/').any(|p| p.starts_with('.') || p == "target")
                    && (header.starts_with("100644 ") || header.starts_with("100755 "))
                    && path.len() <= 1024
                    && !path.contains(char::is_control)
            })
            .map(|(path, _)| (*path).to_owned())
            .collect();
        ensure!(
            selected.len() <= 4096,
            "index exceeds 4096 Rust files and manifests"
        );
        let blobs = read_blobs(&root, &selected, &records, 48 * 1024 * 1024)?;
        Ok(Self { head, blobs })
    }
    pub fn paths(&self) -> impl Iterator<Item = &String> {
        self.blobs.keys()
    }
    pub fn open(job: &mut Job) -> Result<Self> {
        ensure!(
            job.root.is_absolute(),
            "specify the absolute repository root"
        );
        job.root = job.root.canonicalize()?;
        let root = &job.root;
        ensure!(
            git(root, &["rev-parse", "--show-toplevel"])?
                == [root.as_os_str().as_encoded_bytes(), b"\n"].concat(),
            "select the Git worktree root"
        );
        let head = revision(root)?;
        ensure!(
            job.commit.as_ref().is_none_or(|c| *c == head),
            "requested commit differs from HEAD"
        );
        let tree = git(root, &["ls-tree", "-r", "-l", "-z", &head])?;
        let records = rows(&tree);
        if job.cargo() {
            if let Some(scope) = &job.cargo_scope {
                ensure!(
                    job.discover_rust
                        && job.worktree.is_some()
                        && !scope.is_empty()
                        && records.contains_key(format!("{scope}/Cargo.toml").as_str()),
                    "scope requires a tracked package and worktree discovery"
                );
            }
            let rust_paths = records.keys().copied().filter(|path| {
                if let Some(scope) = &job.cargo_scope
                    && !matches!(*path, "Cargo.toml" | "Cargo.lock")
                    && !Path::new(path).starts_with(scope)
                {
                    return false;
                }
                (path.ends_with(".rs")
                    || *path == "Cargo.lock"
                    || path.rsplit('/').next() == Some("Cargo.toml"))
                    && !path
                        .split('/')
                        .any(|part| part.starts_with('.') || part == "target")
            });
            if job.discover_rust {
                ensure!(
                    job.inputs.is_empty(),
                    "discover_rust requires omitted inputs"
                );
                job.inputs = rust_paths.map(str::to_owned).collect();
            } else {
                let selected: BTreeSet<_> = job.inputs.iter().map(String::as_str).collect();
                for path in rust_paths {
                    ensure!(
                        selected.contains(path),
                        "missing tracked Cargo source or manifest. Include {path} or enable discover_rust"
                    );
                }
            }
        }
        job.validate()?;
        let blobs = read_blobs(root, &job.inputs, &records, MAX_TOTAL)?;
        let repo = Self { head, blobs };
        repo.verify(job)?;
        Ok(repo)
    }

    pub fn text(&self, path: &str) -> Result<&str> {
        Ok(std::str::from_utf8(
            &self
                .blobs
                .get(path)
                .context("missing selected input")?
                .bytes,
        )?)
    }
    pub fn verify(&self, job: &Job) -> Result<()> {
        let dir = File::open(&job.root)?;
        let index = git(&job.root, &["ls-files", "--stage", "-z"])?;
        let index: BTreeSet<_> = index.split(|b| *b == 0).collect();
        for (path, blob) in &self.blobs {
            ensure!(
                index.contains(blob.index.as_slice()),
                "index differs from HEAD at {path}"
            );
            let fd = openat2(
                &dir,
                path.as_str(),
                OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC,
                Mode::empty(),
                ResolveFlags::BENEATH | ResolveFlags::NO_SYMLINKS | ResolveFlags::NO_XDEV,
            )?;
            let file = File::from(fd);
            let meta = file.metadata()?;
            ensure!(
                meta.is_file() && meta.nlink() == 1 && meta.mode() & 0o100 == blob.mode & 0o100,
                "unsupported file or changed mode at {path}"
            );
            let mut bytes = Vec::new();
            file.take((MAX_FILE + 1) as u64).read_to_end(&mut bytes)?;
            ensure!(bytes == blob.bytes, "worktree differs from HEAD at {path}");
        }
        ensure!(
            revision(&job.root)? == self.head,
            "HEAD changed during task"
        );
        Ok(())
    }

    pub fn materialize(&self, job: &Job, files: &Path) -> Result<(Vec<String>, String)> {
        for (path, blob) in &self.blobs {
            write(files, path, &blob.bytes, blob.mode)?;
        }
        // This directory contains only the selected, privately materialized inputs.
        // Group them by top-level component to keep profile metadata bounded.
        let mut snapshot = if job.cargo() {
            let roots: BTreeSet<_> = job
                .inputs
                .iter()
                .map(|s| s.split('/').next().unwrap().to_owned())
                .collect();
            ensure!(roots.len() <= 64, "too many top-level snapshot entries");
            roots.into_iter().collect()
        } else {
            job.inputs.clone()
        };
        let entry = if job.module {
            snapshot.push(WRAPPER.to_owned());
            fs::write(
                files.join(WRAPPER),
                format!("#[path = \"{}\"]\nmod subject;\n", job.entry),
            )?;
            WRAPPER.to_owned()
        } else {
            job.entry.clone()
        };
        Ok((snapshot, entry))
    }

    pub fn export(
        &self,
        job: &Job,
        files: &Path,
        base: &Path,
        worktree: Option<(&str, &[&str])>,
    ) -> Result<String> {
        let allowed: Vec<_> = job.editable.iter().map(String::as_str).collect();
        let (test, required) = match worktree {
            Some((path, selected)) => {
                ensure!(
                    !selected.is_empty() && selected.iter().all(|p| allowed.contains(p)),
                    "invalid edit scope"
                );
                (Some(path), selected)
            }
            None => (None, allowed.as_slice()),
        };
        let a = base.join("a");
        let b = base.join("b");
        for (path, blob) in &self.blobs {
            let after = fs::read(files.join(path))?;
            ensure!(
                required.contains(&path.as_str()) == (after != blob.bytes),
                "unexpected or missing change at {path}"
            );
            if after != blob.bytes {
                write(&a, path, &blob.bytes, blob.mode)?;
                write(&b, path, &after, blob.mode)?;
            }
        }
        if let Some(path) = test {
            ensure!(
                !self.blobs.contains_key(path) && !job.root.join(path).try_exists()?,
                "test path collision"
            );
            write(&b, path, &fs::read(files.join(path))?, 0o100644)?;
        }
        let out = command(base)
            .args([
                "diff",
                "--no-index",
                "--no-prefix",
                "--no-renames",
                "--no-ext-diff",
                "--no-textconv",
                "--binary",
                "--",
                "a",
                "b",
            ])
            .output()?;
        ensure!(
            out.status.code() == Some(1)
                && !out.stdout.is_empty()
                && out.stdout.len() <= 4 * 1024 * 1024,
            "missing, invalid or oversized patch"
        );
        let patch = String::from_utf8(out.stdout)?;
        fs::write(base.join("candidate.patch"), &patch)?;
        // Apply to the disposable before-image, then compare every byte.
        git(&a, &["apply", "--check", "-p1", "../candidate.patch"])?;
        git(&a, &["apply", "-p1", "../candidate.patch"])?;
        for path in required.iter().copied().chain(test) {
            ensure!(
                fs::read(a.join(path))? == fs::read(b.join(path))?,
                "patch round trip failed"
            );
        }
        self.verify(job)?;
        Ok(patch)
    }
}

fn write(root: &Path, path: &str, bytes: &[u8], mode: u32) -> Result<()> {
    let full = root.join(path);
    fs::create_dir_all(full.parent().context("missing parent")?)?;
    fs::write(&full, bytes)?;
    fs::set_permissions(&full, fs::Permissions::from_mode(mode))?;
    Ok(())
}

/// Private linked checkout. Materialize only pinned regular blobs, never run
/// checkout filters, hooks, or reset the source worktree.
pub struct Checkout<'a> {
    source: &'a Path,
    path: &'a str,
    attached: bool,
}

impl<'a> Checkout<'a> {
    pub fn create(job: &'a Job, repo: &Repo, root: &'a Path) -> Result<Self> {
        let path = root.to_str().context("non UTF-8 checkout")?;
        ensure!(
            job.cargo() && !root.starts_with(&job.root) && root.read_dir()?.next().is_none(),
            "expected empty private Cargo checkout"
        );
        git(
            &job.root,
            &[
                "worktree",
                "add",
                "--no-checkout",
                "--detach",
                path,
                &repo.head,
            ],
        )?;
        let checkout = Self {
            source: &job.root,
            path,
            attached: true,
        };
        git(root, &["read-tree", &repo.head])?;
        ensure!(revision(root)? == repo.head, "unexpected checkout revision");
        Ok(checkout)
    }

    pub fn remove(&mut self) -> Result<()> {
        if self.attached {
            git(self.source, &["worktree", "remove", "--force", self.path])?;
            self.attached = false;
        }
        Ok(())
    }
}

impl Drop for Checkout<'_> {
    fn drop(&mut self) {
        if self.remove().is_err() {
            eprintln!("failed to unregister private checkout {}", self.path);
        }
    }
}
