//! Translate a selected source set into a closed rust-project.json graph.
//! Neither Cargo manifests nor repository configuration enter the LSP process.
use super::super::Index;
use anyhow::{Result, ensure};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    path::{Component, Path},
};
use tempfile::TempDir;
use toml_edit::{DocumentMut, Item};

fn local(dir: &str, relative: &str) -> Option<String> {
    let mut parts = vec![];
    let path = Path::new(dir).join(relative);
    for component in path.components() {
        match component {
            Component::Normal(name) => parts.push(name.to_str()?),
            Component::CurDir => {}
            Component::ParentDir => {
                parts.pop()?;
            }
            _ => return None,
        }
    }
    Some(parts.join("/"))
}
fn label(s: &str) -> String {
    s.replace('-', "_")
}
fn ident(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 128
        && s.chars()
            .all(|c| c.is_alphanumeric() || matches!(c, '_' | '-'))
}

#[derive(Default)]
struct Package {
    name: String,
    edition: String,
    lib: Option<String>,
    targets: Vec<String>,
    deps: BTreeMap<String, String>,
}

fn packages(index: &Index) -> Result<BTreeMap<String, Package>> {
    let mut manifests = BTreeMap::new();
    for (p, src) in &index.sources {
        if Path::new(p).file_name().is_some_and(|n| n == "Cargo.toml") {
            let doc = src
                .text
                .parse::<DocumentMut>()
                .map_err(|_| anyhow::anyhow!("invalid Cargo manifest at {p}"))?;
            manifests.insert(p.rsplit_once('/').map_or("", |e| e.0), doc);
        }
    }
    let mut all = BTreeMap::new();
    for (&dir, doc) in &manifests {
        let Some(pkg) = doc.get("package") else {
            continue;
        };
        let name = doc
            .get("lib")
            .and_then(|l| l.get("name"))
            .or_else(|| pkg.get("name"))
            .and_then(Item::as_str)
            .filter(|n| ident(n))
            .map(label)
            .unwrap_or_else(|| "crate".into());
        let base = manifests.get("").and_then(|d| d.get("workspace"));
        let edition = pkg
            .get("edition")
            .and_then(Item::as_str)
            .or_else(|| base?.get("package")?.get("edition")?.as_str())
            .unwrap_or("2021");
        ensure!(
            matches!(edition, "2015" | "2018" | "2021" | "2024"),
            "unsupported edition"
        );
        let lib = doc
            .get("lib")
            .and_then(|i| i.get("path")?.as_str())
            .unwrap_or("src/lib.rs");
        let lib = local(dir, lib).filter(|s| s.ends_with(".rs") && index.sources.contains_key(s));
        let mut targets = BTreeSet::new();
        for p in index.sources.keys().filter(|s| s.ends_with(".rs")) {
            let Ok(short) = Path::new(p).strip_prefix(dir) else {
                continue;
            };
            let short = short.to_str().unwrap();
            if short == "src/main.rs"
                || ["src/bin/", "tests/", "examples/", "benches/"]
                    .iter()
                    .any(|pre| {
                        short.strip_prefix(pre).is_some_and(|s| {
                            !s.contains('/')
                                || s.split_once('/').is_some_and(|(_, f)| f == "main.rs")
                        })
                    })
            {
                targets.insert(p.clone());
            }
        }
        for section in ["bin", "test", "example", "bench"] {
            if let Some(tables) = doc.get(section).and_then(Item::as_array_of_tables) {
                for node in tables {
                    if let Some(p) = node
                        .get("path")
                        .and_then(Item::as_str)
                        .and_then(|p| local(dir, p))
                        && p.ends_with(".rs")
                        && index.sources.contains_key(&p)
                    {
                        targets.insert(p);
                    }
                }
            }
        }
        let mut deps = BTreeMap::new();
        for section in ["dependencies", "dev-dependencies"] {
            let Some(table) = doc.get(section).and_then(Item::as_table_like) else {
                continue;
            };
            for (alias, entry) in table.iter() {
                if !ident(alias) {
                    continue;
                }
                let link = if entry.get("workspace").and_then(Item::as_bool) == Some(true) {
                    base.and_then(|b| b.get("dependencies")?.get(alias))
                        .map(|e| ("", e))
                } else {
                    Some((dir, entry))
                };
                if let Some((root, dep)) = link
                    && let Some(p) = dep.get("path").and_then(Item::as_str)
                    && let Some(path) = local(root, p)
                {
                    deps.insert(label(alias), path);
                }
            }
        }
        all.insert(
            dir.to_string(),
            Package {
                name,
                edition: edition.to_owned(),
                lib,
                targets: targets.into_iter().collect(),
                deps,
            },
        );
    }
    Ok(all)
}

fn node(name: &str, root: &str, edition: &str, deps: Vec<Value>) -> Value {
    json!({"display_name":name,"root_module":format!("/project/{root}"),"edition":edition,
        "deps":deps,"cfg":["unix","target_os=\"linux\"","target_arch=\"x86_64\"","target_pointer_width=\"64\""],
        "is_workspace_member":true,"env":{}})
}

fn graph(index: &Index, entry: Option<&(String, String)>) -> Result<Value> {
    let mut crates = vec![];
    if let Some((path, edition)) = entry {
        crates.push(node("subject", path, edition, vec![]));
    } else {
        let packages = packages(index)?;
        let libs = packages
            .iter()
            .filter(|(_, p)| p.lib.is_some())
            .enumerate()
            .map(|(i, (key, _))| (key, i))
            .collect::<BTreeMap<_, _>>();
        for library in [true, false] {
            for (dir, pkg) in &packages {
                let mut deps = pkg
                    .deps
                    .iter()
                    .filter_map(|(alias, path)| {
                        if path == dir {
                            return None;
                        }
                        Some(json!({"crate":libs.get(path)?,"name":alias}))
                    })
                    .collect::<Vec<_>>();
                if library {
                    if let Some(root) = &pkg.lib {
                        crates.push(node(&pkg.name, root, &pkg.edition, deps));
                    }
                } else {
                    if let Some(id) = libs.get(dir) {
                        deps.push(json!({"crate":id,"name":pkg.name}));
                    }
                    for path in &pkg.targets {
                        let name = Path::new(path).file_stem().unwrap().to_str().unwrap();
                        let name = if ident(name) {
                            label(name)
                        } else {
                            "target".into()
                        };
                        crates.push(node(&name, path, &pkg.edition, deps.clone()));
                    }
                }
            }
        }
        if crates.is_empty() {
            for path in ["src/lib.rs", "lib.rs", "src/main.rs", "main.rs"] {
                if index.sources.contains_key(path) {
                    crates.push(node("subject", path, "2021", vec![]));
                    break;
                }
            }
        }
    }
    ensure!(
        !crates.is_empty() && crates.len() <= 512,
        "expected 1-512 selected Rust roots"
    );
    Ok(json!({"crates":crates}))
}

pub(super) fn stage(index: &Index, entry: Option<&(String, String)>) -> Result<TempDir> {
    let output = tempfile::Builder::new()
        .prefix("clavis-analysis-")
        .tempdir_in("/tmp")?;
    let project = graph(index, entry)?;
    for (p, source) in &index.sources {
        if !p.ends_with(".rs") {
            continue;
        }
        ensure!(
            p.split('/').all(|s| !s.is_empty() && !s.starts_with('.')),
            "invalid project path"
        );
        let dest = output.path().join(p);
        fs::create_dir_all(dest.parent().unwrap())?;
        fs::write(dest, &source.text)?;
    }
    fs::write(
        output.path().join("rust-project.json"),
        serde_json::to_vec(&project)?,
    )?;
    Ok(output)
}
