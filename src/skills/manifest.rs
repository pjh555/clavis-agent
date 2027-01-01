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
    pub fn public(&self, generation: &str) -> Value {
        json!({"name":self.name,"generation":generation,"description":self.description,"short_description":self.short,
            "source":self.source,"allow_implicit_invocation":self.implicit,"mcp_dependencies":self.mcp,"enabled":true})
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
    pub fn resource(&self, path: &str) -> Result<String> {
        let (folder, _) = path
            .split_once('/')
            .context("expected a relative skill resource path")?;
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
        self.verify()?;
        Ok(self.dir.text(path, RESOURCE_BYTES)?.0)
    }
}
