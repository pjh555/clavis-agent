use super::files::{Directory, Stamp};
use anyhow::{Context, Result, ensure};
use serde::Deserialize;
use serde_json::{Value, json};

const SKILL_BYTES: usize = 65536;
const RESOURCE_BYTES: usize = 65536;
const YAML_BYTES: usize = 16384;

#[derive(Deserialize)]
struct Frontmatter {
    name: String,
    description: String,
    #[serde(default)]
    metadata: Metadata,
}
#[derive(Deserialize, Default)]
struct Metadata {
    #[serde(rename = "short-description")]
    short: Option<String>,
}
#[derive(Deserialize, Default)]
#[serde(default)]
struct Options {
    policy: Policy,
    interface: Interface,
    dependencies: Dependencies,
}
#[derive(Deserialize, Default)]
struct Policy {
    allow_implicit_invocation: Option<bool>,
}
#[derive(Deserialize, Default)]
struct Interface {
    display_name: Option<serde_yaml::Value>,
    default_prompt: Option<serde_yaml::Value>,
    short_description: Option<String>,
}
#[derive(Deserialize, Default)]
#[serde(default)]
struct Dependencies {
    tools: Vec<Dependency>,
}
#[derive(Deserialize)]
struct Dependency {
    #[serde(rename = "type")]
    kind: String,
    value: String,
}

fn clean(value: &str) -> Result<String> {
    let normalized = value.split_whitespace().collect::<Vec<_>>().join(" ");
    ensure!(
        !normalized.is_empty()
            && normalized.chars().count() <= 1024
            && !normalized.chars().any(char::is_control),
        "invalid skill description"
    );
    Ok(normalized)
}

fn parts(raw: &str) -> Result<(&str, &str)> {
    let (first, rest) = raw
        .trim_start_matches('\u{feff}')
        .split_once('\n')
        .context("missing skill metadata")?;
    ensure!(first.trim_end() == "---", "missing skill metadata");
    let mut offset = 0;
    for line in rest.split_inclusive('\n') {
        ensure!(offset <= YAML_BYTES, "skill metadata too large");
        if line.trim_end() == "---" {
            let body = rest[offset + line.len()..].trim();
            ensure!(!body.is_empty(), "empty skill body");
            return Ok((&rest[..offset], body));
        }
        offset += line.len();
    }
    anyhow::bail!("unterminated skill metadata")
}

pub(super) struct Entry {
    pub name: String,
    pub implicit: bool,
    description: String,
    short: Option<String>,
    display_name: Option<String>,
    default_prompt: Option<String>,
    source: &'static str,
    mcp: Vec<String>,
    dir: Directory,
    stamp: Stamp,
    options_stamp: Option<Stamp>,
}

impl Entry {
    pub fn index(dir: Directory, source: &'static str) -> Result<Self> {
        let (raw, stamp) = dir.text("SKILL.md", SKILL_BYTES)?;
        let (header, _) = parts(&raw)?;
        let front: Frontmatter = serde_yaml::from_str(header)?;
        let name = front.name;
        ensure!(
            (1..=64).contains(&name.len())
                && name.as_bytes()[0].is_ascii_alphanumeric()
                && name
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-')),
            "invalid skill name"
        );
        let mut options = Options::default();
        let mut options_stamp = None;
        if dir.contains("agents")? {
            let agents = dir.child("agents")?;
            if agents.contains("openai.yaml")? {
                let (text, stamp) = agents.text("openai.yaml", YAML_BYTES)?;
                options = serde_yaml::from_str(&text)?;
                options_stamp = Some(stamp);
            }
        }
        let description = clean(&front.description)?;
        let short = options
            .interface
            .short_description
            .or(front.metadata.short)
            .as_deref()
            .map(clean)
            .transpose()?;
        // These optional hints were ignored before 0.15. A malformed hint
        // must not hide a package or expose a lower-priority namesake.
        let hint = |value: Option<serde_yaml::Value>| clean(value.as_ref()?.as_str()?).ok();
        let display_name = hint(options.interface.display_name).filter(|n| n.chars().count() <= 64);
        let default_prompt = hint(options.interface.default_prompt);
        let implicit = options.policy.allow_implicit_invocation.unwrap_or(true);
        let mut mcp = vec![];
        for dep in options.dependencies.tools {
            if dep.kind == "mcp" {
                ensure!(
                    mcp.len() < 16
                        && dep.value.len() <= 128
                        && !dep.value.is_empty()
                        && !dep.value.chars().any(char::is_control),
                    "invalid MCP dependency"
                );
                mcp.push(dep.value);
            }
        }
        Ok(Self {
            name,
            implicit,
            description,
            short,
            display_name,
            default_prompt,
            source,
            mcp,
            dir,
            stamp,
            options_stamp,
        })
    }

    pub fn same_package(&self, previous: &Self) -> bool {
        self.source == previous.source
            && self.stamp == previous.stamp
            && self.options_stamp == previous.options_stamp
    }
    fn verify_options(&self) -> Result<()> {
        ensure!(
            self.options_stamp == self.dir.stamp("agents/openai.yaml")?,
            "skill policy changed; refresh required"
        );
        Ok(())
    }
    pub fn verify(&self) -> Result<()> {
        ensure!(
            self.dir.stamp("SKILL.md")?.as_ref() == Some(&self.stamp),
            "skill changed; refresh required"
        );
        self.verify_options()
    }
    pub fn catalog(&self, generation: &str) -> Value {
        // Presentation hints are for the caller. Never append a suggested
        // prompt to the user's selection or to the model's instructions.
        let mut entry = self.public(generation);
        if let Some(name) = &self.display_name {
            entry["display_name"] = json!(name);
        }
        if let Some(prompt) = &self.default_prompt {
            entry["default_prompt"] = json!(prompt);
        }
        entry
    }
    fn public(&self, generation: &str) -> Value {
        json!({"name":self.name,"generation":generation,"description":self.description,"short_description":self.short,
            "source":self.source,"allow_implicit_invocation":self.implicit,"mcp_dependencies":self.mcp,"enabled":true})
    }
    pub(super) fn matches_query(&self, q: &str) -> bool {
        self.name.to_lowercase().contains(q)
            || self.description.to_lowercase().contains(q)
            || self
                .short
                .as_ref()
                .is_some_and(|s| s.to_lowercase().contains(q))
    }
    pub fn hint(&self) -> Value {
        json!({"name":self.name,"description":self.short.as_ref().unwrap_or(&self.description)})
    }
    pub fn load(&self, generation: &str) -> Result<Value> {
        let (raw, stamp) = self.dir.text("SKILL.md", SKILL_BYTES)?;
        ensure!(self.stamp == stamp, "skill changed; refresh required");
        self.verify_options()?;
        let (_, body) = parts(&raw)?;
        let mut data = self.public(generation);
        data["content"] = json!(body);
        data["untrusted"] = json!(true);
        Ok(data)
    }
    fn validate_path(&self, path: &str) -> Result<()> {
        let folder = path.split('/').next().unwrap_or_default();
        ensure!(
            path.len() <= 1024
                && matches!(folder, "assets" | "references" | "scripts")
                && !path.contains('\\')
                && !path.chars().any(char::is_control)
                && path
                    .split('/')
                    .all(|s| !s.is_empty() && !s.starts_with('.')),
            "expected a relative path below references, assets or scripts"
        );
        self.verify()
    }
    pub fn resources(&self, directory: &str, after: &str, limit: usize) -> Result<Value> {
        self.validate_path(directory)?;
        ensure!(
            (1..=32).contains(&limit)
                && after.len() <= 255
                && !after.contains(['/', '\\'])
                && !after.starts_with('.')
                && !after.chars().any(char::is_control),
            "invalid resource page"
        );
        let mut entries = vec![];
        let mut next = None;
        let mut bytes = 0;
        for (name, size) in self.dir.resources(directory, RESOURCE_BYTES as u64)? {
            if name.as_str() <= after {
                continue;
            }
            let item =
                json!({"name":name,"kind":if size.is_some(){"file"}else{"directory"},"bytes":size});
            bytes += serde_json::to_vec(&item)?.len() + 1;
            if entries.len() == limit || bytes > 8192 {
                next = entries.last().map(|v: &Value| v["name"].clone());
                break;
            }
            entries.push(item);
        }
        self.verify()?;
        Ok(
            json!({"name":self.name,"directory":directory,"entries":entries,"next_after":next,"untrusted":true}),
        )
    }
    pub fn resource(&self, path: &str) -> Result<String> {
        ensure!(
            path.contains('/'),
            "expected a relative skill resource path"
        );
        self.validate_path(path)?;
        Ok(self.dir.text(path, RESOURCE_BYTES)?.0)
    }
}
