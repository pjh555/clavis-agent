//! The workspace is a directory descriptor, never a string prefix on a pathname.
use anyhow::{Context, Result, ensure};
use rustix::fs::{self, AtFlags, Dir, FileType, Mode, OFlags, RenameFlags, ResolveFlags};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    fs::{File, Metadata},
    io::{Read, Write},
    os::{
        fd::AsRawFd,
        unix::fs::{DirBuilderExt, MetadataExt},
    },
    path::{Component, Path, PathBuf},
};
use uuid::Uuid;

pub(crate) const FILE_CAP: usize = 8 * 1024 * 1024;
const LIST_CAP: usize = 200;
const SCAN_CAP: usize = 5000;
const PATH_CAP: usize = 1024;

pub(crate) struct Scope(File);

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Patch {
    path: PathBuf,
    old_text: String,
    new_text: String,
}

impl Patch {
    pub(crate) fn validate(&self) -> Result<()> {
        file_name(&self.path)?;
        ensure!(
            !self.old_text.is_empty() && self.old_text != self.new_text,
            "patch must change a non-empty match"
        );
        ensure!(
            [&self.old_text, &self.new_text]
                .iter()
                .all(|s| s.len() <= 256 * 1024 && !s.contains('\0')),
            "invalid patch text"
        );
        Ok(())
    }
}

/// Reject traversal before handling even a filename extension.
pub(crate) fn validate(path: &Path) -> Result<()> {
    ensure!(
        !path.as_os_str().is_empty()
            && path.as_os_str().len() <= PATH_CAP
            && path
                .components()
                .all(|part| matches!(part, Component::Normal(_) | Component::CurDir))
            && !path
                .as_os_str()
                .as_encoded_bytes()
                .iter()
                .any(u8::is_ascii_control),
        "expected a relative workspace path without traversal"
    );
    Ok(())
}

pub(crate) fn file_name(path: &Path) -> Result<&std::ffi::OsStr> {
    validate(path)?;
    let raw = path.as_os_str().as_encoded_bytes();
    ensure!(
        !raw.ends_with(b"/") && !raw.ends_with(b"/."),
        "missing filename"
    );
    path.file_name().context("missing filename")
}

mod changes;
pub(crate) use changes::Changes;

fn unique_start(text: &str, old: &str) -> Result<usize> {
    let start = text.find(old).context("patch target not found")?;
    let next = start + old.chars().next().context("empty patch")?.len_utf8();
    ensure!(!text[next..].contains(old), "ambiguous patch target");
    Ok(start)
}

impl Scope {
    pub(crate) fn new(root: &Path) -> Result<Self> {
        std::fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(root)?;
        let fd = fs::open(
            root,
            OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC,
            Mode::empty(),
        )?;
        Ok(Self(fd.into()))
    }

    pub(crate) fn identity(&self) -> Result<(u64, u64)> {
        let dir = self.0.metadata()?;
        Ok((dir.dev(), dir.ino()))
    }

    // Resolve the process CWD through the descriptor held for this entire job.
    pub(crate) fn process_cwd(&self) -> PathBuf {
        PathBuf::from(format!("/proc/self/fd/{}", self.0.as_raw_fd()))
    }
    pub(crate) fn mount_fd(&self) -> Result<File> {
        Ok(self.0.try_clone()?)
    }

    fn open(&self, path: &Path, flags: OFlags) -> Result<File> {
        validate(path)?;
        let fd = fs::openat2(
            &self.0,
            path,
            flags | OFlags::CLOEXEC | OFlags::NOFOLLOW | OFlags::NONBLOCK,
            Mode::empty(),
            ResolveFlags::BENEATH | ResolveFlags::NO_SYMLINKS | ResolveFlags::NO_XDEV,
        )
        .context("cannot open workspace path")?;
        Ok(fd.into())
    }

    pub(crate) fn read(&self, path: &Path) -> Result<Vec<u8>> {
        Ok(self.snapshot(path)?.0)
    }

    pub(crate) fn snapshot(&self, path: &Path) -> Result<(Vec<u8>, Metadata)> {
        let file = self.open(path, OFlags::RDONLY | OFlags::NOCTTY)?;
        let info = file.metadata()?;
        ensure!(
            info.is_file() && info.nlink() == 1,
            "expected a regular file without hard links"
        );
        ensure!(info.len() <= FILE_CAP as u64, "file larger than 8 MiB");
        let mut bytes = Vec::new();
        file.take(FILE_CAP as u64 + 1).read_to_end(&mut bytes)?;
        ensure!(bytes.len() <= FILE_CAP, "file larger than 8 MiB");
        Ok((bytes, info))
    }

    pub(crate) fn patch(&self, patch: Patch) -> Result<Value> {
        patch.validate()?;
        let (bytes, meta) = self.snapshot(&patch.path)?;
        let before = bytes.len();
        let mut text = String::from_utf8(bytes).context("expected UTF-8 text")?;
        ensure!(!text.contains('\0'), "binary content");
        let start = unique_start(&text, &patch.old_text)?;
        text.replace_range(start..start + patch.old_text.len(), &patch.new_text);
        self.publish(&patch.path, text.as_bytes(), true, Some(&meta))?;
        Ok(
            json!({"path":patch.path,"bytes":text.len(),"previous_bytes":before,"replacements":1,"verified":self.verify(&patch.path,text.as_bytes())}),
        )
    }

    fn verify(&self, path: &Path, bytes: &[u8]) -> bool {
        self.read(path).is_ok_and(|actual| actual == bytes)
    }

    /// Write once into a private sibling. No truncation through a link and no
    /// partially written document is observable at the destination.
    pub(crate) fn write(&self, path: &Path, bytes: &[u8], overwrite: bool) -> Result<bool> {
        self.publish(path, bytes, overwrite, None)?;
        Ok(self.verify(path, bytes))
    }

    fn publish(
        &self,
        path: &Path,
        bytes: &[u8],
        overwrite: bool,
        prior: Option<&Metadata>,
    ) -> Result<()> {
        let name = file_name(path)?;
        ensure!(bytes.len() <= FILE_CAP, "file larger than 8 MiB");
        let parent = path
            .parent()
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or(Path::new("."));
        let dir = self.open(parent, OFlags::DIRECTORY)?;
        let tmp = format!(".clavis-{}.tmp", Uuid::new_v4());
        let mut file = File::from(fs::openat(
            &dir,
            &tmp,
            OFlags::WRONLY | OFlags::CLOEXEC | OFlags::CREATE | OFlags::EXCL | OFlags::NOFOLLOW,
            Mode::RUSR | Mode::WUSR,
        )?);
        let mut publish = || -> Result<()> {
            file.write_all(bytes)?;
            if let Some(meta) = prior {
                fs::fchmod(&file, Mode::from_raw_mode(meta.mode() & 0o777))?;
            }
            file.sync_all()?;
            let flags = if overwrite {
                match fs::statat(&dir, name, AtFlags::SYMLINK_NOFOLLOW) {
                    Ok(stat) => {
                        if let Some(meta) = prior {
                            ensure!(
                                stat.st_dev == meta.dev()
                                    && stat.st_ino == meta.ino()
                                    && stat.st_size == meta.size() as i64
                                    && stat.st_ctime == meta.ctime()
                                    && stat.st_ctime_nsec as i64 == meta.ctime_nsec(),
                                "patch target changed"
                            );
                        }
                        ensure!(
                            FileType::from_raw_mode(stat.st_mode) == FileType::RegularFile
                                && stat.st_nlink == 1,
                            "cannot replace links or special files"
                        );
                    }
                    Err(rustix::io::Errno::NOENT) if prior.is_none() => (),
                    Err(e) => return Err(e.into()),
                }
                RenameFlags::empty()
            } else {
                RenameFlags::NOREPLACE
            };
            fs::renameat_with(&dir, &tmp, &dir, name, flags)?;
            Ok(())
        };
        if let Err(e) = publish() {
            let _ = fs::unlinkat(&dir, &tmp, AtFlags::empty());
            return Err(e);
        }
        dir.sync_all()
            .context("file published, directory sync failed")
    }

    pub(crate) fn list(&self, path: &Path, query: &str, recursive: bool) -> Result<Value> {
        ensure!(query.len() <= 256, "query too long");
        let query = query.to_lowercase();
        let mut result = vec![];
        let mut dirs = vec![(path.to_owned(), 0)];
        let mut inspected = 0;
        let mut truncated = false;
        'scan: while let Some((folder, depth)) = dirs.pop() {
            let dir = match self.open(&folder, OFlags::DIRECTORY) {
                Ok(d) => d,
                Err(e) if depth == 0 => return Err(e),
                Err(_) => {
                    truncated = true;
                    continue;
                }
            };
            for entry in Dir::read_from(&dir)? {
                let entry = entry?;
                let Ok(name) = entry.file_name().to_str() else {
                    continue;
                };
                if name == "." || name == ".." || name.starts_with(".clavis-") {
                    continue;
                }
                inspected += 1;
                if inspected > SCAN_CAP {
                    truncated = true;
                    break 'scan;
                }
                let child = if folder == Path::new(".") {
                    PathBuf::from(name)
                } else {
                    folder.join(name)
                };
                if validate(&child).is_err() {
                    continue;
                }
                let Ok(stat) = fs::statat(&dir, name, AtFlags::SYMLINK_NOFOLLOW) else {
                    continue;
                };
                let kind = match FileType::from_raw_mode(stat.st_mode) {
                    FileType::Directory => {
                        if recursive {
                            if depth < 12 {
                                dirs.push((child.clone(), depth + 1));
                            } else {
                                truncated = true;
                            }
                        }
                        "directory"
                    }
                    FileType::RegularFile if stat.st_nlink == 1 => "file",
                    _ => continue,
                };
                if !name.to_lowercase().contains(&query) {
                    continue;
                }
                if result.len() == LIST_CAP {
                    truncated = true;
                    break 'scan;
                }
                result.push(json!({"name":name,"path":child,"kind":kind,"bytes":stat.st_size}));
            }
        }
        result.sort_by(|a, b| a["path"].as_str().cmp(&b["path"].as_str()));
        Ok(json!({"files":result,"truncated":truncated}))
    }
}
