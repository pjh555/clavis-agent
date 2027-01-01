//! Prepare a bounded set of exact text replacements. All input files are read
//! and checked before the first rename. Never blindly restore over an external edit.
use super::*;
use ring::digest::{Context as Hash, SHA256};
use std::collections::BTreeMap;
use std::os::unix::ffi::OsStrExt;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Changes {
    edits: Vec<Patch>,
    base: Option<String>,
}

fn absorb(hash: &mut Hash, data: &[u8]) {
    hash.update(&(data.len() as u64).to_be_bytes());
    hash.update(data);
}

struct Prepared {
    path: PathBuf,
    meta: Metadata,
    before: Vec<u8>,
    after: String,
    lines: Vec<usize>,
}

impl Changes {
    pub(crate) fn parse(args: &Value, apply: bool) -> Result<Self> {
        let changes: Self = serde_json::from_value(args.clone())?;
        ensure!(
            (1..=16).contains(&changes.edits.len()) && args.to_string().len() <= 256 * 1024,
            "expected 1-16 edits within 256 KiB"
        );
        ensure!(
            if apply {
                changes
                    .base
                    .as_ref()
                    .is_some_and(|b| b.len() == 64 && b.bytes().all(|c| c.is_ascii_hexdigit()))
            } else {
                args.get("base").is_none()
            },
            "use base from preview_patch_set only when applying"
        );
        ensure!(
            changes
                .edits
                .iter()
                .map(|e| &e.path)
                .collect::<std::collections::BTreeSet<_>>()
                .len()
                <= 8,
            "at most 8 files per patch set"
        );
        for edit in &changes.edits {
            edit.validate()?;
            ensure!(
                edit.path.components().collect::<PathBuf>().as_os_str() == edit.path.as_os_str()
                    && !edit.path.starts_with("."),
                "use normalized relative patch paths"
            );
        }
        Ok(changes)
    }
}

// Bind the receipt to all bytes and the relevant permissions. A subsequent
// edit must consume the exact version reviewed, not just a matching substring.
fn revision(bytes: &[u8], meta: &Metadata) -> String {
    let mut h = Hash::new(&SHA256);
    absorb(&mut h, &(meta.mode() & 0o777).to_be_bytes());
    absorb(&mut h, bytes);
    h.finish()
        .as_ref()
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect()
}

impl Scope {
    pub(crate) fn matches_edits(&self, versions: &BTreeMap<String, String>) -> Result<()> {
        for (path, hash) in versions {
            let (bytes, meta) = self.snapshot(Path::new(path))?;
            ensure!(revision(&bytes, &meta) == *hash, "reviewed file changed");
        }
        Ok(())
    }
    pub(crate) fn changes(&self, request: Changes) -> Result<Value> {
        self.guarded_changes(request, None)
    }

    pub(crate) fn guarded_changes(
        &self,
        request: Changes,
        versions: Option<&BTreeMap<String, String>>,
    ) -> Result<Value> {
        let mut files = BTreeMap::<PathBuf, Vec<Patch>>::new();
        for edit in request.edits {
            files.entry(edit.path.clone()).or_default().push(edit);
        }
        let mut digest = Hash::new(&SHA256);
        let mut plan = Vec::new();
        let mut total = 0;
        for (path, edits) in files {
            let (before, meta) = self.snapshot(&path)?;
            if let Some(hash) = versions.and_then(|v| v.get(path.to_str()?)) {
                ensure!(revision(&before, &meta) == *hash, "reviewed file changed");
            }
            total += before.len();
            ensure!(total <= 16 * 1024 * 1024, "patch inputs exceed 16 MiB");
            let original = std::str::from_utf8(&before).context("expected UTF-8")?;
            ensure!(!original.contains('\0'), "binary content");
            absorb(&mut digest, path.as_os_str().as_bytes());
            absorb(&mut digest, &(meta.mode() & 0o777).to_be_bytes());
            absorb(&mut digest, &before);
            let mut spans = Vec::new();
            for edit in edits {
                let start = match unique_start(original, &edit.old_text) {
                    Ok(start) => start,
                    Err(_) if request.base.is_some() => {
                        return Ok(
                            json!({"status":"stale","verified":false,"changed":0,"reason":"match changed, preview again"}),
                        );
                    }
                    Err(e) => {
                        return Err(e.context(format!("patch mismatch in {}", path.display())));
                    }
                };
                spans.push((start, start + edit.old_text.len(), edit.new_text));
            }
            spans.sort_by_key(|s| s.0);
            ensure!(
                spans.windows(2).all(|w| w[0].1 <= w[1].0),
                "overlapping edits"
            );
            let mut lines = Vec::new();
            let mut after = String::new();
            let mut offset = 0;
            for (start, end, replacement) in spans {
                lines.push(1 + original[..start].bytes().filter(|&c| c == b'\n').count());
                after.push_str(&original[offset..start]);
                after.push_str(&replacement);
                offset = end;
            }
            after.push_str(&original[offset..]);
            ensure!(
                after.len() <= FILE_CAP && original != after,
                "invalid resulting file size or no change"
            );
            absorb(&mut digest, after.as_bytes());
            plan.push(Prepared {
                path,
                meta,
                before,
                after,
                lines,
            });
        }
        let token = digest
            .finish()
            .as_ref()
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect::<String>();
        let summary:Vec<_>=plan.iter().map(|p|json!({"path":p.path,"lines":p.lines,"previous_bytes":p.before.len(),"bytes":p.after.len()})).collect();
        let Some(base) = request.base else {
            return Ok(json!({"status":"preview","base":token,"files":summary,"changed":0}));
        };
        if base != token {
            return Ok(
                json!({"status":"stale","verified":false,"changed":0,"reason":"inputs or edits changed, preview again"}),
            );
        }
        let mut output = self.publish_set(&plan, &summary, |_, _| Ok(()))?;
        if versions.is_some() && output["verified"] == true {
            let hashes: BTreeMap<_, _> = plan
                .iter()
                .map(|p| (&p.path, revision(p.after.as_bytes(), &p.meta)))
                .collect();
            output["versions"] = json!(hashes);
        }
        Ok(output)
    }

    fn publish_set(
        &self,
        plan: &[Prepared],
        summary: &[Value],
        mut before_publish: impl FnMut(usize, &Path) -> Result<()>,
    ) -> Result<Value> {
        // The hook lets tests inject a concurrent edit between two renames.
        let mut written = Vec::new();
        for (index, change) in plan.iter().enumerate() {
            let attempt = before_publish(index, &change.path).and_then(|()| {
                self.publish(
                    &change.path,
                    change.after.as_bytes(),
                    true,
                    Some(&change.meta),
                )
            });
            if attempt.is_err() || !self.verify(&change.path, change.after.as_bytes()) {
                // A failed directory fsync can happen after a successful rename.
                // Do not guess whether the last file was touched.
                let last_unchanged = self.verify(&change.path, &change.before);
                let restored = self.restore_set(&written);
                return Ok(
                    json!({"status":if last_unchanged && restored {"rolled_back"}else{"uncertain"},
                    "failed_path":change.path,"verified":false,"files":summary}),
                );
            }
            written.push(change);
        }
        if !plan
            .iter()
            .all(|p| self.verify(&p.path, p.after.as_bytes()))
        {
            let restored = self.restore_set(&written);
            return Ok(
                json!({"status":if restored{"rolled_back"}else{"uncertain"},"verified":false,"files":summary}),
            );
        }
        Ok(json!({"status":"applied","files":summary,"verified":true,"changed":plan.len()}))
    }

    fn restore_set(&self, written: &[&Prepared]) -> bool {
        let mut ok = true;
        for change in written.iter().rev() {
            let restored = self.snapshot(&change.path).is_ok_and(|(bytes, meta)| {
                bytes == change.after.as_bytes()
                    && (meta.mode() & 0o777) == (change.meta.mode() & 0o777)
                    && self
                        .publish(&change.path, &change.before, true, Some(&meta))
                        .is_ok()
                    && self.verify(&change.path, &change.before)
            });
            ok &= restored;
        }
        ok
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn rollback_preserves_an_external_edit_and_reports_uncertainty() -> Result<()> {
        for external in [false, true] {
            let dir = tempfile::tempdir()?;
            let scope = Scope::new(dir.path())?;
            let mut plan = vec![];
            for file in ["a", "b"] {
                let path = PathBuf::from(file);
                scope.write(&path, b"old", false)?;
                let (before, meta) = scope.snapshot(&path)?;
                plan.push(Prepared {
                    path,
                    meta,
                    before,
                    after: "new".into(),
                    lines: vec![1],
                });
            }
            let result = scope.publish_set(&plan, &[], |index, _| {
                if index == 1 {
                    if external {
                        scope.write(Path::new("a"), b"other", true)?;
                    }
                    anyhow::bail!("injected failure");
                }
                Ok(())
            })?;
            assert_eq!(
                result["status"],
                if external { "uncertain" } else { "rolled_back" }
            );
            assert_eq!(
                scope.read(Path::new("a"))?,
                if external {
                    b"other".as_slice()
                } else {
                    b"old".as_slice()
                }
            );
            assert_eq!(scope.read(Path::new("b"))?, b"old");
        }
        Ok(())
    }
}
