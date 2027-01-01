//! Static inspection only. No Cargo subcommands, config files, build scripts,
//! dependency downloads or process launches during graph construction.
use crate::git::{Job, Repo};
use anyhow::{Context, Result, ensure};
use serde::Serialize;
use std::collections::{BTreeMap, BTreeSet};
use std::path::{Component, Path, PathBuf};
use toml_edit::{DocumentMut, Item};

#[derive(Serialize)]
pub struct Workspace {
    packages: BTreeMap<String, Package>,
    locked_packages: usize,
    registry_packages: usize,
    unsupported_sources: usize,
    pub dependency_status: &'static str,
}
#[derive(Serialize)]
struct Package {
    manifest: String,
    locked_version: String,
    direct: Vec<String>,
    local: Vec<String>,
    affected: bool,
}

fn parse(repo: &Repo, path: &str) -> Result<DocumentMut> {
    repo.text(path)?
        .parse()
        .map_err(|_| anyhow::anyhow!("invalid TOML in {path}"))
}

// A project can put harness targets outside Cargo's conventional directories.
fn protect(job: &Job, manifest: &str, source: &str) -> Result<()> {
    let mut path = PathBuf::from(manifest);
    path.pop();
    for c in Path::new(source).components() {
        match c {
            Component::Normal(part) => path.push(part),
            Component::CurDir => (),
            Component::ParentDir if path.pop() => (),
            _ => anyhow::bail!("custom target must be inside the workspace"),
        }
    }
    ensure!(
        !job.editable.iter().any(|p| Path::new(p) == path),
        "cannot edit a declared test, bench or build target"
    );
    Ok(())
}

fn protect_targets(job: &Job, manifest: &str, doc: &DocumentMut) -> Result<()> {
    if let Some(source) = doc
        .get("package")
        .and_then(|p| p.get("build"))
        .and_then(Item::as_str)
    {
        protect(job, manifest, source)?;
    }
    for kind in ["test", "bench"] {
        let Some(items) = doc.get(kind) else { continue };
        if let Some(tables) = items.as_array_of_tables() {
            for row in tables {
                if let Some(source) = row.get("path").and_then(Item::as_str) {
                    protect(job, manifest, source)?;
                }
            }
        } else {
            for row in items.as_array().context("invalid Cargo target list")? {
                if let Some(source) = row
                    .as_inline_table()
                    .and_then(|t| t.get("path"))
                    .and_then(toml_edit::Value::as_str)
                {
                    protect(job, manifest, source)?;
                }
            }
        }
    }
    Ok(())
}

impl Workspace {
    pub fn inspect(repo: &Repo, job: &Job) -> Result<Self> {
        let mut manifests = BTreeMap::new();
        for path in job
            .inputs
            .iter()
            .filter(|s| s.rsplit('/').next() == Some("Cargo.toml"))
        {
            let doc = parse(repo, path)?;
            protect_targets(job, path, &doc)?;
            if let Some(package) = doc.get("package") {
                let name = package
                    .get("name")
                    .and_then(Item::as_str)
                    .context("Cargo package name required")?;
                ensure!(
                    !name.is_empty()
                        && name.len() <= 128
                        && manifests.insert(name.to_owned(), path.clone()).is_none(),
                    "ambiguous or invalid local package name"
                );
            } else {
                ensure!(
                    path == "Cargo.toml" && doc.get("workspace").is_some(),
                    "invalid workspace manifest"
                );
            }
        }
        ensure!(!manifests.is_empty(), "no selected Cargo packages");
        let lock = parse(repo, "Cargo.lock")?;
        ensure!(
            matches!(lock.get("version").and_then(Item::as_integer), Some(3 | 4)),
            "Cargo.lock v3 or v4 required"
        );
        let entries = lock
            .get("package")
            .and_then(Item::as_array_of_tables)
            .context("missing locked packages")?;
        let versions: BTreeMap<_, _> = entries
            .iter()
            .filter(|e| e.get("source").is_none())
            .filter_map(|e| Some((e.get("name")?.as_str()?, e.get("version")?.as_str()?)))
            .collect();
        let mut registry_packages = 0;
        let mut unsupported_sources = 0;
        let mut packages = BTreeMap::new();
        for entry in entries {
            let name = entry
                .get("name")
                .and_then(Item::as_str)
                .context("locked name required")?;
            let version = entry
                .get("version")
                .and_then(Item::as_str)
                .context("locked version required")?;
            if let Some(source) = entry.get("source") {
                match source.as_str() {
                    Some("registry+https://github.com/rust-lang/crates.io-index") => {
                        registry_packages += 1
                    }
                    _ => unsupported_sources += 1,
                }
                continue;
            }
            let manifest = manifests
                .get(name)
                .with_context(|| format!("missing selected manifest for {name}"))?
                .clone();
            let mut direct = Vec::new();
            let mut local = BTreeSet::new();
            if let Some(deps) = entry.get("dependencies") {
                for dep in deps.as_array().context("invalid locked dependencies")? {
                    // Exclude URLs and source credentials from the graph.
                    let mut parts = dep
                        .as_str()
                        .context("invalid locked dependency")?
                        .split_whitespace();
                    let label = parts.next().context("invalid locked dependency")?;
                    let version = parts.next();
                    // Qualified registry/Git entries can share a name with a path package.
                    if parts.next().is_none()
                        && let Some(local_version) = versions.get(label)
                        && version.is_none_or(|v| v == *local_version)
                    {
                        local.insert(label.to_owned());
                    }
                    direct.push(label.to_owned());
                }
            }
            direct.sort();
            direct.dedup();
            let local = local.into_iter().collect();
            let package = Package {
                manifest,
                locked_version: version.to_owned(),
                direct,
                local,
                affected: false,
            };
            ensure!(
                packages.insert(name.to_owned(), package).is_none(),
                "duplicate locked package"
            );
        }
        ensure!(
            packages.len() == manifests.len(),
            "selected manifests differ from Cargo.lock"
        );
        // Use the closest package root, then walk reverse local dependencies.
        let mut affected = BTreeSet::new();
        for path in &job.editable {
            let owner = manifests
                .iter()
                .filter(|(_, m)| path.starts_with(m.strip_suffix("Cargo.toml").unwrap()))
                .max_by_key(|(_, m)| m.len())
                .context("editable file has no selected package")?;
            affected.insert(owner.0.clone());
        }
        loop {
            let before = affected.len();
            for (name, pkg) in &packages {
                if pkg.local.iter().any(|n| affected.contains(n)) {
                    affected.insert(name.clone());
                }
            }
            if before == affected.len() {
                break;
            }
        }
        for name in affected {
            packages.get_mut(&name).unwrap().affected = true;
        }
        let dependency_status = match (
            unsupported_sources,
            registry_packages,
            job.vendor_dir.is_some(),
        ) {
            (1.., _, _) => "unsupported_source",
            (_, 0, _) => "local_only",
            (_, _, true) => "vendor_supplied",
            _ => "vendor_required",
        };
        Ok(Self {
            packages,
            locked_packages: entries.len(),
            registry_packages,
            unsupported_sources,
            dependency_status,
        })
    }
    pub fn ready(&self) -> Result<()> {
        ensure!(
            self.unsupported_sources == 0,
            "git and custom registry dependencies are unsupported"
        );
        ensure!(
            self.dependency_status != "vendor_required",
            "supply a trusted offline vendor_dir for crates.io dependencies"
        );
        Ok(())
    }
}
