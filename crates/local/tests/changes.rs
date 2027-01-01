use anyhow::Result;
use clavis_local::Local;
use serde_json::{Value, json};
use std::{
    fs,
    os::unix::fs::{PermissionsExt, symlink},
};

fn edits() -> Value {
    json!([
        {"path":"a.rs","old_text":"Hello","new_text":"你好"},
        {"path":"b.rs","old_text":"23","new_text":"24"},
        {"path":"a.rs","old_text":"time","new_text":"day"}
    ])
}

#[tokio::test]
async fn preview_and_commit_are_bound_to_contents_and_permissions() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let host = Local::new(dir.path().into(), &json!({}))?;
    let a = dir.path().join("a.rs");
    let b = dir.path().join("b.rs");
    fs::write(&a, "Hello\ntime\n")?;
    fs::write(&b, "23\n")?;
    fs::set_permissions(&b, fs::Permissions::from_mode(0o750))?;
    let preview = host
        .call("demo", "preview_patch_set", json!({"edits":edits()}))
        .await?;
    assert_eq!(preview["files"][0]["lines"], json!([1, 2]));
    assert_eq!(preview["changed"], 0);
    let apply = json!({"edits":edits(),"base":preview["base"]});
    for (value, mode) in [
        ("23 unrelated\n", 0o750),
        ("changed\n", 0o750),
        ("23\n", 0o700),
    ] {
        fs::write(&b, value)?;
        fs::set_permissions(&b, fs::Permissions::from_mode(mode))?;
        let result = host.call("demo", "apply_patch_set", apply.clone()).await?;
        assert_eq!(result["status"], "stale");
        assert_eq!(result["changed"], 0);
        assert_eq!(fs::read_to_string(&a)?, "Hello\ntime\n");
    }
    fs::set_permissions(&b, fs::Permissions::from_mode(0o750))?;
    let mut tampered = apply.clone();
    tampered["edits"][1]["new_text"] = json!("999");
    assert_eq!(
        host.call("s", "apply_patch_set", tampered).await?["status"],
        "stale"
    );
    let result = host.call("s", "apply_patch_set", apply).await?;
    assert_eq!(result["verified"], true);
    assert_eq!(result["changed"], 2);
    assert_eq!(fs::read_to_string(&a)?, "你好\nday\n");
    assert_eq!(fs::read_to_string(&b)?, "24\n");
    assert_eq!(fs::metadata(&b)?.permissions().mode() & 0o777, 0o750);
    Ok(())
}

#[tokio::test]
async fn rejects_overlap_links_traversal_and_invalid_edit_before_writes() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let host = Local::new(dir.path().into(), &json!({}))?;
    let a = dir.path().join("a.rs");
    fs::write(&a, "Hello\ntime\n")?;
    symlink(&a, dir.path().join("b.rs"))?;
    for path in ["a.rs", "./a.rs", "../a.rs", "b.rs", "missing.rs"] {
        let mut change = edits();
        change[1] = json!({"path":path,"old_text":"ell","new_text":"other"});
        assert!(
            host.call("s", "preview_patch_set", json!({"edits":change}))
                .await
                .is_err()
        );
        assert!(
            host.call(
                "s",
                "apply_patch_set",
                json!({"edits":change,"base":"0".repeat(64)})
            )
            .await
            .is_err()
        );
        assert_eq!(fs::read_to_string(&a)?, "Hello\ntime\n");
    }
    Ok(())
}

#[tokio::test]
async fn search_text_is_bounded_unicode_aware_and_does_not_follow_links() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let outside = tempfile::tempdir()?;
    let host = Local::new(dir.path().into(), &json!({}))?;
    fs::write(outside.path().join("secret"), "找到 SECRET")?;
    symlink(outside.path(), dir.path().join("link"))?;
    fs::write(dir.path().join("source"), "first\n甲乙找到\n找到\n")?;
    fs::write(dir.path().join("binary"), b"\0\xff")?;
    let r = host
        .call("s", "search_text", json!({"query":"找到","limit":1}))
        .await?;
    assert_eq!(
        r["matches"],
        json!([{"path":"source","line":2,"column":3,"snippet":"甲乙找到"}])
    );
    assert_eq!(r["truncated"], true);
    assert!(!r.to_string().contains("SECRET"));
    assert!(
        host.call("s", "search_text", json!({"query":"找到","path":"link"}))
            .await
            .is_err()
    );
    Ok(())
}
