use super::{
    Index, absolute,
    scan::{Facts, Reference},
};
use anyhow::{Result, ensure};
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};

#[derive(Deserialize, PartialEq)]
#[serde(rename_all = "snake_case")]
enum Action {
    Search,
    Definitions,
    References,
    Callers,
    Callees,
    Impact,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Query {
    action: Action,
    query: String,
    path: Option<String>,
    depth: Option<usize>,
    limit: Option<usize>,
}

fn matches(symbol: &str, key: &str) -> bool {
    symbol == key
        || symbol
            .strip_suffix(key)
            .is_some_and(|prefix| prefix.ends_with("::"))
}

type Names<'a> = BTreeMap<&'a str, usize>;

// Follow exact module aliases, including re-exports across source files.
// A duplicate path or a cycle cannot establish a unique edge.
type Imports<'a> = BTreeMap<&'a str, Option<String>>;

fn aliases(index: &Index) -> Imports<'_> {
    let mut aliases = Imports::new();
    for (_, file) in index.facts() {
        for (key, paths) in &file.aliases {
            let scope = key.rsplit_once("::").unwrap().0;
            let source = match paths.as_slice() {
                [p] if p.starts_with("crate::")
                    || p.starts_with("super::")
                    || p.starts_with("self::") =>
                {
                    Some(absolute(scope, p, None))
                }
                [p] => Some(p.clone()),
                _ => None,
            };
            aliases
                .entry(key)
                .and_modify(|s| *s = None)
                .or_insert(source);
        }
    }
    aliases
}

fn lookup<'a>(path: &str, names: &Names<'a>, aliases: &Imports<'_>) -> Option<&'a str> {
    let mut key = path;
    for _ in 0..=8 {
        if let Some((name, n)) = names.get_key_value(key) {
            return (*n == 1).then_some(*name);
        }
        key = aliases.get(key)?.as_deref()?;
    }
    None
}

fn resolve<'a>(
    r: &Reference,
    file: &Facts,
    names: &Names<'a>,
    aliases: &Imports<'_>,
) -> Option<&'a str> {
    if r.kind == "method" && !r.spelling.starts_with("Self::") {
        return None;
    }
    let get = |key: &str| lookup(key, names, aliases);
    let expand = |path: &str| absolute(&r.scope, path, r.receiver.as_deref());
    if r.kind != "import" {
        let (first, tail) = r.spelling.split_once("::").unwrap_or((&r.spelling, ""));
        if let Some(imports) = file.aliases.get(&format!("{}::{first}", r.scope)) {
            let [source] = imports.as_slice() else {
                return None;
            };
            let path = if tail.is_empty() {
                source.clone()
            } else {
                format!("{source}::{tail}")
            };
            return get(&expand(&path)).or_else(|| get(&path));
        }
    }
    let local = expand(&r.spelling);
    if names.contains_key(local.as_str()) || aliases.contains_key(local.as_str()) {
        get(&local)
    } else {
        get(&r.spelling)
    }
}

struct Page<'a> {
    query: &'a Query,
    items: Vec<Value>,
    bytes: usize,
    more: bool,
}
impl Page<'_> {
    fn add(&mut self, path: &str, mut item: Value) {
        if self.query.path.as_deref().is_some_and(|p| p != path) {
            return;
        }
        item["path"] = json!(path);
        let size = item.to_string().len();
        if self.items.len() >= self.query.limit.unwrap_or(16) || self.bytes + size > 24000 {
            self.more = true;
            return;
        }
        self.bytes += size;
        self.items.push(item);
    }
}

impl Query {
    pub fn validate(&self) -> Result<()> {
        ensure!(
            (1..=256).contains(&self.query.len())
                && !self.query.contains(char::is_control)
                && !self.query.trim().is_empty()
                && self.path.as_ref().is_none_or(|p| p.len() <= 1024)
                && (1..=5).contains(&self.depth.unwrap_or(3))
                && (1..=50).contains(&self.limit.unwrap_or(16)),
            "invalid Rust symbol query"
        );
        Ok(())
    }
    pub fn execute(&self, index: &Index, out: &mut Value) -> Result<()> {
        let mut names = Names::new();
        let aliases = aliases(index);
        let mut page = Page {
            query: self,
            items: vec![],
            bytes: 0,
            more: false,
        };
        for (p, file) in index.facts() {
            for d in &file.definitions {
                *names.entry(&d.name).or_default() += 1;
                let include = match self.action {
                    Action::Search => d.name.contains(&self.query),
                    Action::Definitions => matches(&d.name, &self.query),
                    _ => false,
                };
                if include && !page.more {
                    page.add(
                        p,
                        json!({"symbol":d.name,"kind":d.kind,"line":d.line,"end_line":d.end_line}),
                    );
                }
            }
        }
        let targets = names
            .keys()
            .copied()
            .filter(|n| matches(n, &self.query))
            .collect::<BTreeSet<_>>();
        out["matching_definitions"] = json!(targets.iter().map(|s| names[s]).sum::<usize>());
        let calls_only = matches!(
            self.action,
            Action::Callers | Action::Callees | Action::Impact
        );
        if self.action == Action::Impact {
            ensure!(
                targets.len() == 1 && names[targets.first().unwrap()] == 1,
                "impact requires a unique definition; use definitions to disambiguate"
            );
            // Reverse traversal follows unique syntax paths only. Unqualified
            // receiver guesses never become transitive edges.
            let mut edges = BTreeMap::<&str, Vec<(&str, &Reference)>>::new();
            for (p, file) in index.facts() {
                for r in file
                    .references
                    .iter()
                    .filter(|r| matches!(r.kind, "call" | "method"))
                {
                    if let Some(target) = resolve(r, file, &names, &aliases) {
                        edges.entry(target).or_default().push((p, r));
                    }
                }
            }
            let mut frontier = targets.clone();
            let mut seen = targets;
            for depth in 1..=self.depth.unwrap_or(3) {
                let mut next = BTreeSet::new();
                for target in frontier {
                    for &(p, r) in edges.get(target).into_iter().flatten() {
                        let Some(caller) = r.owner.as_deref() else {
                            continue;
                        };
                        if seen.insert(caller) {
                            page.add(p,json!({"caller":caller,"target":target,"depth":depth,"line":r.line,"column":r.column}));
                            if names.get(caller) == Some(&1) {
                                next.insert(caller);
                            }
                        }
                    }
                }
                frontier = next;
                if frontier.is_empty() || page.more {
                    break;
                }
            }
        } else if !matches!(self.action, Action::Definitions | Action::Search) {
            'files: for (p, file) in index.facts() {
                for r in &file.references {
                    if calls_only && !matches!(r.kind, "call" | "method") {
                        continue;
                    }
                    let target = resolve(r, file, &names, &aliases);
                    let include = if self.action == Action::Callees {
                        r.owner.as_deref().is_some_and(|s| matches(s, &self.query))
                    } else {
                        target.map_or_else(
                            || matches(&r.spelling, &self.query),
                            |t| targets.contains(t),
                        )
                    };
                    if include {
                        page.add(p,json!({"caller":r.owner,"spelling":r.spelling,"kind":r.kind,
                           "target":target,"resolution":if target.is_some(){"syntax"}else{"candidate"},
                           "line":r.line,"column":r.column}));
                        if page.more {
                            break 'files;
                        }
                    }
                }
            }
        }
        out["items"] = Value::Array(page.items);
        out["truncated"] = json!(page.more);
        Ok(())
    }
}
