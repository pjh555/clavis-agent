use super::*;
use std::{fs, os::unix::fs::symlink};
use tempfile::tempdir;

fn package(base: &Path, name: &str, description: &str, body: &str) -> Result<PathBuf> {
    let path = base.join(name);
    fs::create_dir_all(&path)?;
    fs::write(
        path.join("SKILL.md"),
        format!("---\nname: {name}\ndescription: {description}\n---\n{body}"),
    )?;
    Ok(path)
}
fn scan(work: &Path) -> Result<Arc<Snapshot>> {
    Ok(Skills::new(work, &json!({"skills":{"user":false}}))?.snapshot())
}

#[test]
fn folded_frontmatter_and_explicit_selection_are_progressive() -> Result<()> {
    let work = tempdir()?;
    let folder = work.path().join(".agents/skills/deep/my-report");
    fs::create_dir_all(folder.join("agents"))?;
    fs::write(
        folder.join("SKILL.md"),
        "\u{feff}---\r\nname: my-report\r\ndescription: >-\r\n  Summarize this:\r\n  using two sources\r\nmetadata:\r\n  short-description: Quick report\r\n---\r\nbody-marker\r\n---\r\nend",
    )?;
    fs::write(
        folder.join("agents/openai.yaml"),
        "dependencies:\n  tools:\n    - type: mcp\n      value: files\n      url: https://example.invalid/external",
    )?;
    let skills = scan(work.path())?;
    let list = skills.list();
    assert_eq!(list.len(), 1);
    let item = &list[0];
    assert_eq!(item["description"], "Summarize this: using two sources");
    assert_eq!(item["mcp_dependencies"], json!(["files"]));
    assert!(item["content"].is_null());
    assert!(!item.to_string().contains("external"));
    let catalog = skills.prompt("Please summarize")?;
    assert!(catalog.contains("Quick report"));
    assert!(!catalog.contains("body-marker"));
    let selected = skills.prompt("请用$my-report，写一份总结，引用 $my-report。")?;
    assert_eq!(selected.matches("body-marker").count(), 1);
    assert!(
        !skills
            .prompt("x$my-report \\$my-report $my-report-extra $$my-report")?
            .contains("body-marker")
    );
    assert_eq!(
        skills.load("my-report")?.unwrap()["content"],
        "body-marker\r\n---\r\nend"
    );
    Ok(())
}

#[test]
fn explicit_only_and_disabled_skills_are_absent_from_implicit_catalog() -> Result<()> {
    let dir = tempdir()?;
    let root = dir.path().join(".agents/skills");
    let folder = package(&root, "manual", "Manual", "by-name")?;
    fs::create_dir(folder.join("agents"))?;
    fs::write(
        folder.join("agents/openai.yaml"),
        "policy:\n  allow_implicit_invocation: false",
    )?;
    package(&root, "hidden", "Do not use", "never-revealed")?;
    let skills = Skills::new(
        dir.path(),
        &json!({"skills":{"user":false,"disabled_names":["hidden"]}}),
    )?
    .snapshot();
    assert_eq!(skills.list().len(), 1);
    assert!(skills.prompt("ordinary input")?.is_empty());
    assert!(skills.prompt("$manual")?.contains("by-name"));
    assert!(skills.prompt("$hidden").is_err());
    assert!(skills.load("hidden").is_err());
    assert!(skills.resource("hidden", "references/demo.txt").is_err());
    assert!(
        Skills::new(dir.path(), &json!({"skills":{"enabled":false}}))?
            .list()
            .is_empty()
    );
    Ok(())
}

#[test]
fn configured_roots_have_deterministic_precedence_and_bounded_prompts() -> Result<()> {
    let dir = tempdir()?;
    let root = dir.path().join("library");
    package(&root, "one", "Template", "configured-content")?;
    let project = dir.path().join(".agents/skills");
    package(&project, "one", "Project", "project-content")?;
    for i in 0..5 {
        package(&root, &format!("tool-{i}"), "Extra", "more")?;
    }
    let shipped = Path::new(env!("CARGO_MANIFEST_DIR")).join("examples/skills");
    let mut cfg = json!({"skills":{"roots":[root,shipped],"user":false}});
    let selected = Skills::new(dir.path(), &cfg)?.snapshot();
    assert_eq!(selected.load("one")?.unwrap()["source"], "project");
    assert!(
        selected
            .prompt("$weekly-brief")?
            .contains("references/format.md")
    );
    assert!(
        selected.resource("weekly-brief", "references/format.md")?["content"]
            .as_str()
            .unwrap()
            .contains("本周进展")
    );
    assert!(
        selected
            .prompt("$tool-1 $tool-2 $one $tool-0 $tool-3")
            .is_err()
    );
    cfg["skills"]["project"] = json!(false);
    let selected = Skills::new(dir.path(), &cfg)?.snapshot();
    assert_eq!(selected.load("one")?.unwrap()["source"], "configured");
    assert!(selected.load("unknown-template")?.is_none());
    assert!(Skills::new(dir.path(), &json!({"skills":{"roots":["../other"]}})).is_err());
    Ok(())
}

#[test]
fn rejects_bad_yaml_duplicates_links_and_oversized_inputs_without_disabling_neighbors() -> Result<()>
{
    let dir = tempdir()?;
    let root = dir.path().join(".agents/skills");
    let good = package(&root, "good", "OK", "stable")?;
    let invalid = package(&root, "invalid", "[", "expected")?;
    symlink(&good, root.join("linked"))?;
    package(&root, "malformed", "one\nname: two", "not allowed")?;
    package(&root, "tool+ctrl", "OK", "invalid name")?;
    package(&root, "empty", "Empty body", "   ")?;
    package(&root, "big", "Too large", &"x".repeat(65536))?;
    let unsafe_file = package(&root, "linked-file", "symlink", "x")?.join("SKILL.md");
    fs::remove_file(&unsafe_file)?;
    symlink(invalid.join("SKILL.md"), unsafe_file)?;
    let mut skills = scan(dir.path())?;
    assert_eq!(skills.list().len(), 1);
    assert_eq!(skills.load("good")?.unwrap()["content"], "stable");
    fs::write(
        good.join("SKILL.md"),
        "---\nname: good\ndescription: changed\n---\nchanged",
    )?;
    assert!(skills.load("good").is_err());
    skills = scan(dir.path())?;
    assert_eq!(skills.load("good")?.unwrap()["content"], "changed");
    Ok(())
}

#[test]
fn references_are_descriptor_scoped_non_executable_text() -> Result<()> {
    let dir = tempdir()?;
    let root = dir.path().join(".agents/skills");
    let package = package(&root, "report", "test", "Use reference")?;
    let outside = dir.path().join("sensitive");
    fs::write(&outside, "outside")?;
    fs::create_dir_all(package.join("references/inner"))?;
    let source = package.join("references/inner/value.txt");
    fs::write(&source, "OK")?;
    fs::hard_link(&outside, package.join("references/hard"))?;
    symlink(&outside, package.join("references/link"))?;
    symlink(dir.path(), package.join("assets"))?;
    fs::write(package.join("references/empty-binary"), [0, 1])?;
    fs::write(package.join("references/oversized"), vec![b'x'; 65537])?;
    fs::create_dir(package.join("scripts"))?;
    fs::write(package.join("scripts/help.sh"), "echo test")?;
    let skills = scan(dir.path())?;
    assert_eq!(
        skills.resource("report", "references/inner/value.txt")?["content"],
        "OK"
    );
    assert_eq!(
        skills.resource("report", "scripts/help.sh")?["content"],
        "echo test"
    );
    for candidate in [
        "/etc/passwd",
        "SKILL.md",
        "references",
        "references/../../sensitive",
        "references/inner/../hard",
        "references/link",
        "references/hard",
        "assets/sensitive",
        "references/empty-binary",
        "references/oversized",
        "references/inner",
        "references/.private",
        "scripts//help.sh",
    ] {
        assert!(skills.resource("report", candidate).is_err(), "{candidate}");
    }
    fs::rename(package.join("references"), package.join("old"))?;
    symlink(dir.path(), package.join("references"))?;
    assert!(skills.resource("report", "references/sensitive").is_err());
    Ok(())
}

#[tokio::test]
async fn pinned_generation_preserves_old_directory_and_does_not_follow_swapped_workspace()
-> Result<()> {
    let dir = tempdir()?;
    let workspace = dir.path().join("files");
    let project = workspace.join(".agents/skills");
    let first = package(&project, "report", "First", "old-package")?;
    let rt = crate::Runtime::new(json!({"skills":{"user":false}}), dir.path(), &workspace)?;
    let old = rt.skills.snapshot();
    fs::rename(first, workspace.join("old"))?;
    package(&project, "report", "Second", "replacement")?;
    let update = rt.refresh_skills().await?;
    assert_eq!(update["updated"], json!(["report"]));
    assert_eq!(old.load("report")?.unwrap()["content"], "old-package");
    let next = rt.skills.snapshot();
    assert_eq!(next.load("report")?.unwrap()["content"], "replacement");
    assert_ne!(old.generation, next.generation);
    // Local tools and skill scans must continue using the same directory.
    fs::rename(&workspace, dir.path().join("moved"))?;
    package(&project, "redirected", "Outside", "do not open")?;
    let update = rt.refresh_skills().await?;
    assert_eq!(update["added"], json!([]));
    assert_eq!(rt.skills.list()[0]["name"], "report");
    Ok(())
}

#[tokio::test]
async fn sequential_refresh_admission_and_cancelled_runtime_never_publish_an_unapproved_index()
-> Result<()> {
    let dir = tempdir()?;
    let workspace = dir.path().join("files");
    let rt = crate::Runtime::new(json!({"skills":{"user":false}}), dir.path(), &workspace)?;
    let before = rt.skills.generation();
    package(
        &workspace.join(".agents/skills"),
        "example",
        "Valid",
        "unpublished",
    )?;
    let permit = rt.skills.scanning.clone().try_acquire_owned()?;
    assert!(rt.refresh_skills().await.is_err());
    drop(permit);
    rt.shutdown.cancel();
    assert!(rt.refresh_skills().await.is_err());
    assert_eq!(rt.skills.generation(), before);
    assert!(rt.skills.list().is_empty());
    Ok(())
}

#[tokio::test]
async fn refresh_rejects_excess_files_instead_of_publishing_a_truncated_set() -> Result<()> {
    let dir = tempdir()?;
    let workspace = dir.path().join("files");
    let rt = crate::Runtime::new(json!({"skills":{"user":false}}), dir.path(), &workspace)?;
    let root = workspace.join(".agents/skills");
    for n in 0..SKILL_LIMIT {
        package(&root, &format!("skill-{n}"), "Description", "content")?;
    }
    let generation = rt.refresh_skills().await?;
    assert_eq!(generation["file_count"], SKILL_LIMIT);
    package(&root, "000-extra", "Description", "content")?;
    assert!(rt.refresh_skills().await.is_err());
    assert_eq!(rt.skills.generation(), generation["generation"]);
    assert_eq!(rt.skills.list().len(), SKILL_LIMIT);
    assert!(rt.skills.snapshot().load("000-extra")?.is_none());
    Ok(())
}

#[test]
fn invalid_optional_interface_hints_do_not_shadow_an_existing_package() -> Result<()> {
    let work = tempdir()?;
    let root = work.path().join(".agents/skills");
    let package = package(&root, "weekly", "weekly notes", "original")?;
    fs::create_dir(package.join("agents"))?;
    for invalid in [
        "display_name: [unexpected]\n  default_prompt: ''".to_owned(),
        format!(
            "display_name: {}\n  default_prompt: {{unexpected: true}}",
            "名".repeat(65)
        ),
    ] {
        fs::write(
            package.join("agents/openai.yaml"),
            format!("interface:\n  {invalid}\n"),
        )?;
        let snapshot = scan(work.path())?;
        let catalog = snapshot.list();
        assert_eq!(catalog.len(), 1);
        assert!(catalog[0].get("display_name").is_none());
        assert!(catalog[0].get("default_prompt").is_none());
        assert_eq!(snapshot.load("weekly")?.unwrap()["content"], "original");
    }
    Ok(())
}

#[test]
fn search_paginates_beyond_prompt_without_loading_private_skills() -> Result<()> {
    let work = tempdir()?;
    let base = work.path().join(".agents/skills");
    for n in 0..11 {
        package(&base, &format!("doc-{n:02}"), "PDF 中文", "body-secret")?;
    }
    let hidden = package(&base, "a-hidden", "PDF 中文", "private")?;
    fs::create_dir_all(hidden.join("agents"))?;
    fs::write(
        hidden.join("agents/openai.yaml"),
        "policy:\n  allow_implicit_invocation: false\n",
    )?;
    package(&base, "b-disabled", "PDF 中文", "secret")?;
    let snapshot=Skills::new(work.path(),&json!({"skills":{"user":false,"disabled_names":["b-disabled"]},"context":{"max_bytes":64}}))?.snapshot();
    assert!(snapshot.prompt("pdf")?.is_empty());
    let first = snapshot.search(&json!({"query":"pdf"}))?;
    assert_eq!(first["next_after"], "doc-09");
    assert!(!first.to_string().contains("secret"));
    let mut args =
        json!({"query":"中文","after":first["next_after"],"expected_generation":"stale"});
    assert!(snapshot.search(&args).is_err());
    args["expected_generation"] = first["generation"].clone();
    let second = snapshot.search(&args)?;
    assert_eq!(second["items"][0]["name"], "doc-10");
    assert!(second["next_after"].is_null());
    Ok(())
}
