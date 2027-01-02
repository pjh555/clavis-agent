//! Read-only Rust source navigation for the selected snapshot.
#[path = "index/query.rs"]
mod query;
#[path = "index/scan.rs"]
pub(super) mod scan;
#[path = "index/semantic.rs"]
pub mod semantic;

use super::git::{Job, Repo};
use anyhow::{Context, Result, ensure};
use clavis_agent::tools::{NativeTool, Risk};
use query::Query;
use rustix::fs::{Mode, OFlags, ResolveFlags, openat2};
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    fs::File,
    io::Read,
    path::Path,
    sync::{Arc, Mutex},
};

struct Source {
    text: String,
    facts: Option<scan::Facts>,
}
struct Index {
    commit: String,
    sources: BTreeMap<String, Source>,
    editable: Vec<String>,
    dir: Option<File>,
}

fn absolute(scope: &str, path: &str, receiver: Option<&str>) -> String {
    let mut base = scope;
    let mut rest = path;
    while let Some((head, tail)) = rest.split_once("::") {
        match head {
            "crate" => base = scope.split("::").next().unwrap(),
            "self" => {}
            "super" => base = base.rsplit_once("::").map_or(base, |p| p.0),
            "Self" if receiver.is_some() => base = receiver.unwrap(),
            _ => break,
        }
        rest = tail;
    }
    format!("{base}::{rest}")
}

fn package(text: &str) -> Option<String> {
    let doc = text.parse::<toml_edit::DocumentMut>().ok()?;
    let name = doc
        .get("lib")
        .and_then(|lib| lib.get("name"))
        .or_else(|| doc.get("package")?.get("name"))?
        .as_str()?;
    (name.len() <= 128
        && name
            .chars()
            .all(|c| c.is_alphanumeric() || matches!(c, '-' | '_')))
    .then(|| name.replace('-', "_"))
}

fn module(path: &str, packages: &BTreeMap<std::path::PathBuf, String>) -> String {
    let path = Path::new(path);
    let (dir, name) = path
        .ancestors()
        .skip(1)
        .find_map(|d| Some((d, packages.get(d)?.as_str())))
        .unwrap_or((Path::new(""), "crate"));
    let short = path.strip_prefix(dir).unwrap().with_extension("");
    let short = short.strip_prefix("src").unwrap_or(&short);
    let mut parts = short.to_str().unwrap().split('/').collect::<Vec<_>>();
    if parts.last() == Some(&"mod") || matches!(parts.as_slice(), ["lib" | "main"]) {
        parts.pop();
    }
    std::iter::once(name)
        .chain(parts)
        .collect::<Vec<_>>()
        .join("::")
}

impl Index {
    fn new(repo: &Repo, workspace: Option<(&Job, &Path)>) -> Result<Self> {
        let mut sources = BTreeMap::new();
        for p in repo
            .paths()
            .filter(|p| p.ends_with(".rs") || p.rsplit('/').next() == Some("Cargo.toml"))
        {
            sources.insert(
                p.clone(),
                Source {
                    text: repo.text(p)?.to_owned(),
                    facts: None,
                },
            );
        }
        let (editable, dir) = match workspace {
            Some((job, root)) => (job.editable.clone(), Some(File::open(root)?)),
            None => (vec![], None),
        };
        Ok(Self {
            commit: repo.head.clone(),
            sources,
            editable,
            dir,
        })
    }
    fn sync_files(&mut self) -> Result<bool> {
        let mut changed = false;
        // No path from a tool request is ever opened. Reload only files the
        // host selected as editable, rooted at a pinned directory descriptor.
        if let Some(dir) = &self.dir {
            for p in &self.editable {
                let Some(source) = self.sources.get_mut(p) else {
                    continue;
                };
                let fd = openat2(
                    dir,
                    p.as_str(),
                    OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC,
                    Mode::empty(),
                    ResolveFlags::BENEATH | ResolveFlags::NO_SYMLINKS | ResolveFlags::NO_XDEV,
                )?;
                let f = File::from(fd);
                ensure!(f.metadata()?.is_file(), "invalid source file");
                let mut text = String::new();
                f.take(2097153).read_to_string(&mut text)?;
                ensure!(text.len() <= 2097152, "edited file exceeds index limit");
                if text != source.text {
                    changed = true;
                    source.text = text;
                    source.facts = None;
                    if !p.ends_with(".rs") {
                        for s in self.sources.values_mut() {
                            s.facts = None;
                        }
                    }
                }
            }
        }
        Ok(changed)
    }
    fn refresh(&mut self) -> Result<usize> {
        self.sync_files()?;
        let packages = self
            .sources
            .iter()
            .filter_map(|(p, s)| {
                if !p.ends_with("Cargo.toml") {
                    return None;
                }
                Some((Path::new(p).parent()?.to_owned(), package(&s.text)?))
            })
            .collect::<BTreeMap<_, _>>();
        let mut parsed = 0;
        for (p, source) in &mut self.sources {
            if p.ends_with(".rs") && source.facts.is_none() {
                source.facts = Some(scan::file(&source.text, module(p, &packages)));
                parsed += 1;
            }
        }
        Ok(parsed)
    }
    fn facts(&self) -> impl Iterator<Item = (&str, &scan::Facts)> {
        self.sources
            .iter()
            .filter_map(|(p, s)| Some((p.as_str(), s.facts.as_ref()?)))
    }
    fn run(&mut self, query: Option<Query>) -> Result<Value> {
        let parsed = self.refresh()?;
        let files = self.facts().count();
        let failures = self
            .facts()
            .filter_map(|(p, s)| Some(json!({"path":p,"line":s.error?})))
            .collect::<Vec<_>>();
        let mut out = json!({"commit":self.commit,"snapshot":if self.dir.is_some(){"session"}else{"git"},
            "files":files,"parsed":parsed,"reused":files-parsed,
            "definitions":self.facts().map(|(_,s)|s.definitions.len()).sum::<usize>(),
            "references":self.facts().map(|(_,s)|s.references.len()).sum::<usize>(),
            "parse_errors":failures.len(),"errors":&failures[..failures.len().min(8)]});
        if let Some(query) = query {
            query.execute(self, &mut out)?;
        }
        Ok(out)
    }
}

fn run(index: Arc<Mutex<Index>>, request: Option<Value>) -> Result<Value> {
    let q = request.map(serde_json::from_value::<Query>).transpose()?;
    if let Some(q) = &q {
        q.validate()?
    }
    // Parsing large, deeply nested Rust items needs more than Tokio's stack.
    std::thread::Builder::new()
        .name("rust-symbols".into())
        .stack_size(32 << 20)
        .spawn(move || {
            index
                .lock()
                .ok()
                .context("symbol cache unavailable")?
                .run(q)
        })?
        .join()
        .map_err(|_| anyhow::anyhow!("Rust parser failed"))?
}

pub fn cli(root: &str, query: Option<&str>) -> Result<Value> {
    let repo = Repo::for_index(Path::new(root))?;
    let index = Arc::new(Mutex::new(Index::new(&repo, None)?));
    run(index, query.map(serde_json::from_str).transpose()?)
}

pub fn tool(repo: &Repo, job: &Job, root: &Path) -> Result<NativeTool> {
    let index = Arc::new(Mutex::new(Index::new(repo, Some((job, root)))?));
    NativeTool::new(
        "rust_symbols",
        "Search Rust definitions or trace references, callers, callees and impact by name or crate::module::name. Results are syntax evidence, not type resolution. Only selected files, including approved edits. Use path to filter returned sites.",
        Risk::Read,
        json!({"type":"object","properties":{
            "action":{"type":"string","enum":["search","definitions","references","callers","callees","impact"]},
            "query":{"type":"string","minLength":1,"maxLength":256},
            "path":{"type":"string","maxLength":1024},
            "depth":{"type":"integer","minimum":1,"maximum":5},
            "limit":{"type":"integer","minimum":1,"maximum":50}
        },"required":["action","query"],"additionalProperties":false}),
        move |request| {
            let index = index.clone();
            async move {
                tokio::task::spawn_blocking(move || run(index, Some(request.arguments))).await?
            }
        },
    )
}
