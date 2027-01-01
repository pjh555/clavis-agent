//! Typed queries against a private project derived from the exact source selection.
#[path = "semantic/lsp.rs"]
mod lsp;
#[path = "semantic/project.rs"]
mod project;
#[path = "semantic/rename.rs"]
mod rename;
use super::Index;
use crate::git::{Job, Repo};
use anyhow::{Context, Result, ensure};
use clavis_agent::tools::{NativeTool, Risk};
pub use rename::Rename;
use reqwest::Url;
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    path::{Path, PathBuf},
    sync::Arc,
    time::Duration,
};
use tokio::sync::Mutex;

#[derive(Deserialize, PartialEq)]
#[serde(rename_all = "snake_case")]
enum Action {
    Definition,
    TypeDefinition,
    References,
    Implementation,
    Hover,
    Callers,
    Callees,
    RenamePreview,
    RenameEdits,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Query {
    action: Action,
    path: String,
    line: usize,
    column: usize,
    limit: Option<usize>,
    new_name: Option<String>,
}

fn line(src: &str, n: usize) -> Result<&str> {
    src.lines().nth(n).context("line outside selected file")
}

fn identifier(id: &str) -> bool {
    id.len() <= 128
        && syn::parse_str::<syn::Ident>(id).is_ok()
        && id.chars().all(|c| c.is_alphanumeric() || c == '_')
}

impl Query {
    fn position(&self, idx: &Index) -> Result<Value> {
        ensure!(
            self.line > 0
                && self.column > 0
                && self.path.ends_with(".rs")
                && (1..=50).contains(&self.limit.unwrap_or(16)),
            "invalid semantic query"
        );
        let source = &idx
            .sources
            .get(&self.path)
            .context("expected selected source path")?
            .text;
        let row = line(source, self.line - 1)?;
        let (offset, _) = row
            .char_indices()
            .nth(self.column - 1)
            .context("column outside selected line")?;
        let uri = Url::from_file_path(Path::new("/project").join(&self.path))
            .map_err(|_| anyhow::anyhow!("invalid source path"))?;
        let mut params = json!({"textDocument":{"uri":uri.as_str()},"position":{"line":self.line-1,"character":row[..offset].encode_utf16().count()}});
        if matches!(self.action, Action::RenamePreview | Action::RenameEdits) {
            ensure!(
                self.action != Action::RenameEdits || idx.dir.is_some(),
                "rename_edits requires a job"
            );
            let id = self
                .new_name
                .as_deref()
                .context("new_name required for rename")?;
            ensure!(identifier(id), "invalid Rust identifier");
            params["newName"] = json!(id);
        } else {
            ensure!(self.new_name.is_none(), "new_name requires rename");
        }
        if self.action == Action::References {
            params["context"] = json!({"includeDeclaration":true});
        }
        Ok(params)
    }
}

fn number(v: &Value) -> Result<usize> {
    let n = v.as_u64().context("expected position")?;
    ensure!(n < 2_097_153, "position exceeds file limit");
    Ok(n as usize)
}

// LSP ranges are zero-based UTF-16. Expose one-based Unicode scalar positions,
// the same convention as rust_symbols, rejecting split surrogate pairs.
fn point(source: &str, pos: &Value) -> Result<(usize, usize)> {
    let n = number(&pos["line"])?;
    let target = number(&pos["character"])?;
    let row = line(source, n)?;
    let mut units = 0;
    let mut count = 0;
    for ch in row.chars() {
        if units >= target {
            break;
        }
        units += ch.len_utf16();
        count += 1;
    }
    ensure!(units == target, "invalid UTF-16 range");
    Ok((n + 1, count + 1))
}

fn location(idx: &Index, uri: &Value, range: &Value) -> Result<Value> {
    let uri = Url::parse(uri.as_str().context("invalid location")?)?;
    ensure!(
        uri.scheme() == "file"
            && uri.host().is_none()
            && uri.query().is_none()
            && uri.fragment().is_none(),
        "nonlocal location"
    );
    let full = uri
        .to_file_path()
        .map_err(|_| anyhow::anyhow!("invalid file URI"))?;
    let path = full
        .strip_prefix("/project")?
        .to_str()
        .context("non-UTF8 path")?;
    ensure!(path.ends_with(".rs"), "non-source location");
    let src = &idx
        .sources
        .get(path)
        .context("outside selected files")?
        .text;
    let start = point(src, &range["start"])?;
    let end = point(src, &range["end"])?;
    ensure!(start <= end, "invalid range");
    let mut item =
        json!({"path":path,"line":start.0,"column":start.1,"end_line":end.0,"end_column":end.1});
    if start.0 == end.0 && end.1 - start.1 <= 256 {
        item["text"] = json!(
            line(src, start.0 - 1)?
                .chars()
                .skip(start.1 - 1)
                .take(end.1 - start.1)
                .collect::<String>()
        );
    }
    if idx.dir.is_some() {
        item["editable"] = json!(idx.editable.iter().any(|s| s == path));
    }
    Ok(item)
}

async fn query(server: &mut lsp::Server, idx: &Index, q: &Query, params: Value) -> Result<Value> {
    use Action::*;
    let method = match q.action {
        Definition => "textDocument/definition",
        TypeDefinition => "textDocument/typeDefinition",
        References => "textDocument/references",
        Implementation => "textDocument/implementation",
        Hover => "textDocument/hover",
        Callers | Callees => "textDocument/prepareCallHierarchy",
        RenamePreview | RenameEdits => "textDocument/rename",
    };
    let answer = server.call(method, params).await?;
    let limit = q.limit.unwrap_or(16);
    let mut items = Vec::new();
    let mut truncated = false;
    if !answer.is_null() {
        match q.action {
            Hover => {
                let text = answer["contents"]["value"]
                    .as_str()
                    .context("expected hover text")?;
                truncated = text.chars().count() > 2048;
                items.push(json!({"text":text.chars().take(2048).collect::<String>()}));
            }
            Callers | Callees => {
                let roots = answer.as_array().context("invalid call hierarchy")?;
                ensure!(roots.len() <= 1, "ambiguous call hierarchy");
                if let Some(root) = roots.first() {
                    let (name, key) = if q.action == Callers {
                        ("callHierarchy/incomingCalls", "from")
                    } else {
                        ("callHierarchy/outgoingCalls", "to")
                    };
                    let edges = server.call(name, json!({"item":root})).await?;
                    if let Some(edges) = edges.as_array() {
                        truncated = edges.len() > limit;
                        for edge in edges.iter().take(limit) {
                            let symbol = &edge[key];
                            let mut item =
                                location(idx, &symbol["uri"], &symbol["selectionRange"])?;
                            item["calls"] =
                                json!(edge["fromRanges"].as_array().map_or(0, Vec::len));
                            items.push(item);
                        }
                    }
                }
            }
            RenamePreview | RenameEdits => {
                // Never return a partial rename or a filesystem operation.
                ensure!(
                    answer.get("changes").is_none(),
                    "unexpected alternate rename representation"
                );
                for group in answer["documentChanges"]
                    .as_array()
                    .context("expected text-only changes")?
                {
                    ensure!(
                        group.get("kind").is_none(),
                        "file operations are unsupported"
                    );
                    for edit in group["edits"].as_array().context("missing edits")? {
                        ensure!(
                            items.len() < limit,
                            "rename exceeds limit; no partial preview"
                        );
                        let mut item =
                            location(idx, &group["textDocument"]["uri"], &edit["range"])?;
                        let replacement =
                            edit["newText"].as_str().context("missing replacement")?;
                        ensure!(replacement.len() <= 512, "replacement too large");
                        item["new_text"] = json!(replacement);
                        items.push(item);
                    }
                }
            }
            _ => {
                let hits = answer
                    .as_array()
                    .map(Vec::as_slice)
                    .unwrap_or(std::slice::from_ref(&answer));
                truncated = hits.len() > limit;
                for hit in hits.iter().take(limit) {
                    items.push(location(idx, &hit["uri"], &hit["range"])?);
                }
            }
        }
    }
    if q.action == RenameEdits {
        let edits = rename::edits(idx, q, &items)?;
        return Ok(
            json!({"engine":"rust-analyzer","version":server.version,"commit":idx.commit,
            "snapshot":"session","read_only":true,"edits":edits,"sites":items.len(),"truncated":false}),
        );
    }
    let mut bytes = 0;
    let mut keep = 0;
    for item in &items {
        bytes += item.to_string().len();
        if bytes > 24000 {
            ensure!(
                !matches!(q.action, RenamePreview | RenameEdits),
                "rename too large; no partial preview"
            );
            truncated = true;
            break;
        }
        keep += 1;
    }
    items.truncate(keep);
    Ok(
        json!({"engine":"rust-analyzer","version":server.version,"commit":idx.commit,
        "snapshot":if idx.dir.is_some(){"session"}else{"git"},"read_only":true,
        "items":items,"truncated":truncated}),
    )
}

struct Session {
    program: PathBuf,
    index: Index,
    entry: Option<(String, String)>,
    server: Option<lsp::Server>,
}
impl Session {
    fn new(repo: &Repo, job: Option<(&Job, &Path)>) -> Result<Self> {
        let program = PathBuf::from(
            std::env::var_os("CLAVIS_RUST_ANALYZER")
                .context("set CLAVIS_RUST_ANALYZER to an absolute executable")?,
        );
        ensure!(
            program.is_absolute() && program.is_file(),
            "invalid rust-analyzer path"
        );
        let entry = job
            .filter(|(j, _)| !j.cargo())
            .map(|(j, _)| (j.entry.clone(), j.edition.clone()));
        Ok(Self {
            program: program.canonicalize()?,
            index: Index::new(repo, job)?,
            entry,
            server: None,
        })
    }
    async fn run(&mut self, q: &Query) -> Result<Value> {
        // A cancelled or timed out operation drops its server and pipes. This
        // also ensures no late response can be paired with the next request.
        let mut current = self.server.take();
        if self.index.sync_files()? {
            current = None
        }
        let params = q.position(&self.index)?;
        let reused = current.as_mut().is_some_and(lsp::Server::alive);
        let mut server = if reused {
            current.unwrap()
        } else {
            let project = project::stage(&self.index, self.entry.as_ref())?;
            lsp::Server::start(&self.program, project).await?
        };
        let mut result = query(&mut server, &self.index, q, params).await?;
        result["reused"] = json!(reused);
        self.server = Some(server);
        Ok(result)
    }
    async fn execute(&mut self, q: &Query) -> Result<Value> {
        tokio::time::timeout(Duration::from_secs(30), self.run(q))
            .await
            .context("rust-analyzer timeout")?
    }
}

pub async fn cli(root: &str, input: &str) -> Result<Value> {
    let repo = Repo::for_index(Path::new(root))?;
    Session::new(&repo, None)?
        .execute(&serde_json::from_str(input)?)
        .await
}

pub fn tool(repo: &Repo, job: &Job, root: &Path) -> Result<NativeTool> {
    let session = Arc::new(Mutex::new(Session::new(repo, Some((job, root)))?));
    NativeTool::new(
        "rust_semantic",
        "Read-only rust-analyzer query on selected local crates. Use 1-based line and Unicode character column at an identifier. References include declaration. Supply new_name for rename_preview (locations) or rename_edits (exact editable substitutions). Pass edits unchanged to preview_patch_set and apply_patch_set with approval.",
        Risk::Read,
        json!({"type":"object","properties":{
            "action":{"type":"string","enum":["definition","type_definition","references","implementation","hover","callers","callees","rename_preview","rename_edits"]},
            "path":{"type":"string","maxLength":1024},"line":{"type":"integer","minimum":1},
            "column":{"type":"integer","minimum":1},"new_name":{"type":"string","maxLength":128},
            "limit":{"type":"integer","minimum":1,"maximum":50}
        },"required":["action","path","line","column"],"additionalProperties":false}),
        move |r| {
            let session = session.clone();
            async move {
                let q = serde_json::from_value(r.arguments)?;
                session.lock().await.execute(&q).await
            }
        },
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn utf16_surrogates_and_unicode_columns() {
        let at = |n| point("中文😀a", &json!({"line":0,"character":n}));
        assert_eq!(at(4).unwrap(), (1, 4));
        assert!(at(3).is_err());
        assert!(at(9).is_err());
    }
}
