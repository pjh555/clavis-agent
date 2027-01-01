//! Open the package once. Every subsequent read stays inside that descriptor,
//! including every parent component of nested reference paths.
use anyhow::{Context, Result, ensure};
use rustix::fs::{self, AtFlags, Dir, FileType, Mode, OFlags, ResolveFlags};
use std::{
    fs::{File, Metadata},
    io::Read,
    os::unix::fs::MetadataExt,
    path::Path,
};

pub(super) struct Directory(File);

#[derive(PartialEq, Eq)]
pub(super) struct Stamp {
    dev: u64,
    inode: u64,
    len: u64,
    changed: (i64, i64),
}
impl From<&Metadata> for Stamp {
    fn from(m: &Metadata) -> Self {
        Self {
            dev: m.dev(),
            inode: m.ino(),
            len: m.len(),
            changed: (m.ctime(), m.ctime_nsec()),
        }
    }
}

impl Directory {
    pub fn root(path: &Path) -> rustix::io::Result<Self> {
        let fd = fs::openat2(
            fs::CWD,
            path,
            OFlags::DIRECTORY | OFlags::CLOEXEC | OFlags::NOFOLLOW,
            Mode::empty(),
            ResolveFlags::NO_SYMLINKS,
        )?;
        Ok(Self(fd.into()))
    }
    fn open(&self, path: &str, flags: OFlags) -> rustix::io::Result<File> {
        Ok(fs::openat2(
            &self.0,
            path,
            flags | OFlags::CLOEXEC | OFlags::NOFOLLOW,
            Mode::empty(),
            ResolveFlags::BENEATH | ResolveFlags::NO_SYMLINKS | ResolveFlags::NO_XDEV,
        )?
        .into())
    }
    pub fn child(&self, name: &str) -> rustix::io::Result<Self> {
        self.open(name, OFlags::DIRECTORY | OFlags::NONBLOCK)
            .map(Self)
    }
    pub fn identity(&self) -> Result<(u64, u64)> {
        let metadata = self.0.metadata()?;
        Ok((metadata.dev(), metadata.ino()))
    }

    pub fn contains(&self, name: &str) -> Result<bool> {
        match fs::statat(&self.0, name, AtFlags::SYMLINK_NOFOLLOW) {
            Ok(_) => Ok(true),
            Err(rustix::io::Errno::NOENT) => Ok(false),
            Err(e) => Err(e.into()),
        }
    }
    pub fn stamp(&self, path: &str) -> Result<Option<Stamp>> {
        match self.open(path, OFlags::PATH) {
            Ok(file) => {
                let m = file.metadata()?;
                ensure!(m.is_file() && m.nlink() == 1, "skill metadata unsafe");
                Ok(Some(Stamp::from(&m)))
            }
            Err(rustix::io::Errno::NOENT) => Ok(None),
            Err(e) => Err(e.into()),
        }
    }
    pub fn subdirs(&self, left: &mut usize, strict: bool) -> Result<Vec<String>> {
        let mut dirs = vec![];
        for item in Dir::read_from(&self.0)? {
            if *left == 0 {
                ensure!(!strict, "skill scan exceeded directory budget");
                break;
            }
            let item = item?;
            *left -= 1;
            let Ok(name) = item.file_name().to_str() else {
                continue;
            };
            if name.starts_with('.') {
                continue;
            }
            let stat = match fs::statat(&self.0, name, AtFlags::SYMLINK_NOFOLLOW) {
                Ok(stat) => stat,
                Err(_) if !strict => continue,
                Err(e) => return Err(e.into()),
            };
            let kind = FileType::from_raw_mode(stat.st_mode);
            ensure!(
                !strict || kind != FileType::Symlink,
                "unsafe skill directory"
            );
            if kind == FileType::Directory {
                dirs.push(name.to_owned());
            }
        }
        dirs.sort();
        Ok(dirs)
    }
    /// Enumerate a single pinned resource directory. Inspect children using
    /// O_PATH so a FIFO, device or malicious link is never opened for reading.
    pub fn resources(&self, directory: &str, cap: u64) -> Result<Vec<(String, Option<u64>)>> {
        let dir = self.child(directory)?;
        let mut entries = vec![];
        for (i, item) in Dir::read_from(&dir.0)?.enumerate() {
            ensure!(i < 1026, "skill directory exceeds scan limit");
            let item = item?;
            let Ok(name) = item.file_name().to_str() else {
                continue;
            };
            if name.starts_with('.')
                || name.contains('\\')
                || name.chars().any(char::is_control)
                || directory.len() + 1 + name.len() > 1024
            {
                continue;
            }
            let Ok(fd) = dir.open(name, OFlags::PATH) else {
                continue;
            };
            let meta = fd.metadata()?;
            if meta.is_dir() {
                entries.push((name.to_owned(), None));
            } else if meta.is_file() && meta.nlink() == 1 && meta.len() <= cap {
                entries.push((name.to_owned(), Some(meta.len())));
            }
        }
        entries.sort_unstable();
        Ok(entries)
    }
    pub fn text(&self, path: &str, limit: usize) -> Result<(String, Stamp)> {
        let file = self
            .open(path, OFlags::RDONLY | OFlags::NOCTTY | OFlags::NONBLOCK)
            .context("skill file missing or unsafe")?;
        let meta = file.metadata()?;
        ensure!(
            meta.is_file() && meta.nlink() == 1 && meta.len() <= limit as u64,
            "expected a bounded regular skill file without hard links"
        );
        let stamp = Stamp::from(&meta);
        let mut body = String::new();
        (&file)
            .take(limit as u64 + 1)
            .read_to_string(&mut body)
            .context("skill files must be UTF-8 text")?;
        ensure!(
            body.len() == stamp.len as usize
                && !body.contains('\0')
                && stamp == Stamp::from(&file.metadata()?),
            "invalid or changed skill file"
        );
        Ok((body, stamp))
    }
}
