//! Bounded literal search using the same descriptor and no-link policy as read_file.
use super::*;
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct TextSearch {
    path: Option<PathBuf>,
    query: String,
    limit: Option<usize>,
}

impl TextSearch {
    pub(super) fn validate(&self) -> Result<()> {
        ensure!(
            (1..=256).contains(&self.query.len()) && !self.query.contains(['\n', '\0', '\r']),
            "expected a single-line literal"
        );
        ensure!(
            (1..=100).contains(&self.limit.unwrap_or(40)),
            "invalid result limit"
        );
        if let Some(p) = &self.path {
            scope::validate(p)?;
        }
        Ok(())
    }
    pub(super) fn run(&self, root: &scope::Scope) -> Result<Value> {
        let dir = self.path.as_deref().unwrap_or(Path::new("."));
        let index = root.list(dir, "", true)?;
        let mut truncated = index["truncated"] == true;
        let mut hits = vec![];
        let mut scanned = 0;
        let mut skipped = 0;
        let mut bytes = 0;
        let limit = self.limit.unwrap_or(40);
        'files: for entry in index["files"].as_array().into_iter().flatten() {
            if entry["kind"] != "file" {
                continue;
            }
            let Some(path) = entry["path"].as_str() else {
                continue;
            };
            const CAP: u64 = 16 * 1024 * 1024;
            if entry["bytes"].as_u64().unwrap_or(u64::MAX) > CAP - bytes {
                truncated = true;
                skipped += 1;
                continue;
            }
            let Ok(data) = root.read(Path::new(path)) else {
                truncated = true;
                skipped += 1;
                continue;
            };
            bytes += data.len() as u64;
            if bytes > CAP {
                truncated = true;
                break;
            }
            let Ok(text) = std::str::from_utf8(&data) else {
                skipped += 1;
                continue;
            };
            if text.contains('\0') {
                skipped += 1;
                continue;
            }
            scanned += 1;
            for (idx, line) in text.lines().enumerate() {
                if let Some(at) = line.find(&self.query) {
                    if hits.len() >= limit {
                        truncated = true;
                        break 'files;
                    }
                    let col = line[..at].chars().count();
                    let snippet: String = line
                        .chars()
                        .skip(col.saturating_sub(80))
                        .take(360)
                        .collect();
                    hits.push(json!({"path":path,"line":idx+1,"column":col+1,"snippet":snippet}));
                }
            }
        }
        Ok(json!({"matches":hits,"truncated":truncated,"files_read":scanned,"skipped":skipped}))
    }
}
