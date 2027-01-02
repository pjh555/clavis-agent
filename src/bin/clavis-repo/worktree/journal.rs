//! Only replay model decisions. Rebuild the checkout and re-run all gates.
use super::{emit, json};
use anyhow::{Result, ensure};
use std::{
    fs::{self, DirBuilder, File},
    io::Write,
    os::unix::fs::{DirBuilderExt, MetadataExt},
    path::{Path, PathBuf},
};

pub struct Journal {
    _recording: Option<crate::host::Recording>,
    dir: PathBuf,
    lock: File,
    next: usize,
}
impl Journal {
    pub fn open(dir: &str, manifest: &[u8], root: &Path) -> Result<Self> {
        let dir = std::path::absolute(dir)?;
        let root = root.canonicalize()?;
        if !dir.exists() {
            ensure!(
                !dir.parent().unwrap().canonicalize()?.starts_with(&root),
                "session inside repository"
            );
            DirBuilder::new().mode(0o700).create(&dir)?;
        }
        let meta = dir.symlink_metadata()?;
        ensure!(
            meta.is_dir() && meta.mode() & 0o077 == 0 && !dir.canonicalize()?.starts_with(root),
            "use a private session directory outside the repository"
        );
        let lock = File::open(&dir)?;
        lock.try_lock()?;
        let mut j = Self {
            _recording: None,
            dir,
            lock,
            next: 0,
        };
        let path = j.dir.join("job.json");
        if path.exists() {
            ensure!(fs::read(path)? == manifest, "session job changed");
        } else {
            ensure!(
                fs::read_dir(&j.dir)?.next().is_none(),
                "expected empty session directory"
            );
            j.write(&path, manifest)?;
        }
        // A missing decision must never splice old replies onto a new branch.
        let mut turns = 0;
        for entry in fs::read_dir(&j.dir)? {
            let entry = entry?;
            if entry.file_name().as_encoded_bytes().starts_with(b"turn-") {
                ensure!(entry.file_type()?.is_file(), "invalid session entry");
                turns += 1;
            }
        }
        for i in 0..turns {
            ensure!(
                j.dir.join(format!("turn-{i}.json")).is_file(),
                "missing turn {i}"
            );
        }
        j._recording = Some(crate::host::record_session(&j.dir, &j.lock)?);
        emit(json!({"type":"session","turns":turns}))?;
        Ok(j)
    }
    fn write(&self, path: &Path, data: &[u8]) -> Result<()> {
        let mut f = tempfile::NamedTempFile::new_in(&self.dir)?;
        f.write_all(data)?;
        f.as_file().sync_all()?;
        f.persist_noclobber(path)?;
        self.lock.sync_all()?;
        Ok(())
    }
    pub(super) fn runtime(&self) -> PathBuf {
        self.dir.join("runtime")
    }
    fn path(&self) -> PathBuf {
        self.dir.join(format!("turn-{}.json", self.next))
    }
    pub fn replay(&mut self, goal: &str, task: &str) -> Result<Option<String>> {
        if !self.path().try_exists()? {
            return Ok(None);
        }
        let (g, t, code): (String, String, String) =
            serde_json::from_slice(&fs::read(self.path())?)?;
        ensure!(
            goal == g && task == t && (1..=8192).contains(&code.len()),
            "session diverged at turn {}",
            self.next
        );
        emit(json!({"type":"replayed","turn":self.next}))?;
        self.next += 1;
        Ok(Some(code))
    }
    pub fn save(&mut self, goal: &str, task: &str, code: &str) -> Result<()> {
        self.write(&self.path(), &serde_json::to_vec(&(goal, task, code))?)?;
        emit(json!({"type":"checkpoint","turn":self.next}))?;
        self.next += 1;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn exclusive_replay_binds_manifest_and_prompt() -> Result<()> {
        let tmp = tempfile::tempdir()?;
        let project = tempfile::tempdir()?;
        let path = tmp.path().join("journal");
        let open = |job: &[u8]| Journal::open(path.to_str().unwrap(), job, project.path());
        let mut journal = open(b"job")?;
        assert!(open(b"job").is_err());
        journal.save("goal", "first", "source")?;
        drop(journal);
        assert!(open(b"different").is_err());
        let inside = project.path().join("state");
        assert!(Journal::open(inside.to_str().unwrap(), b"job", project.path()).is_err());
        assert!(!inside.exists());
        let mut resumed = open(b"job")?;
        assert!(resumed.replay("goal", "changed").is_err());
        assert_eq!(resumed.replay("goal", "first")?.as_deref(), Some("source"));
        assert_eq!(resumed.replay("goal", "second")?, None);
        drop(resumed);
        fs::rename(path.join("turn-0.json"), path.join("turn-1.json"))?;
        assert!(open(b"job").is_err());
        Ok(())
    }
}
