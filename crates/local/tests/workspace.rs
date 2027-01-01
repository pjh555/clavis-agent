use anyhow::Result;
use clavis_local::Local;
use serde_json::json;
use std::{
    fs,
    io::Write,
    os::unix::fs::{PermissionsExt, symlink},
};
use tempfile::tempdir;
use zip::{ZipWriter, write::SimpleFileOptions};

#[tokio::test]
async fn file_lifecycle_and_unicode_search() -> Result<()> {
    let dir = tempdir()?;
    let local = Local::new(dir.path().join("space"), &json!({}))?;
    fs::create_dir(dir.path().join("space/docs"))?;
    let path = "docs/Test-计划.md";
    let args = json!({"path":path,"content":"中文🌟Text"});
    let written = local.call("s", "write_file", args.clone()).await?;
    assert_eq!(written["bytes"], "中文🌟Text".len());
    assert_eq!(
        fs::metadata(dir.path().join("space").join(path))?
            .permissions()
            .mode()
            & 0o777,
        0o600
    );
    assert!(local.call("s", "write_file", args).await.is_err());
    let text = local
        .call("s", "read_attachment", json!({"path":path,"limit":3}))
        .await?;
    assert_eq!(text["text"], "中文🌟");
    assert_eq!(text["truncated"], true);
    let result = local
        .call("s", "search_files", json!({"query":"test-计"}))
        .await?;
    assert_eq!(result["files"][0]["path"], path);
    local
        .call(
            "s",
            "write_file",
            json!({"path":path,"content":"new","overwrite":true}),
        )
        .await?;
    assert_eq!(
        local.call("s", "read_file", json!({"path":path})).await?["text"],
        "new"
    );
    assert_eq!(fs::read_dir(dir.path().join("space/docs"))?.count(), 1);
    Ok(())
}

#[tokio::test]
async fn no_escape_through_links_absolute_paths_or_traversal() -> Result<()> {
    let dir = tempdir()?;
    let root = dir.path().join("space");
    let local = Local::new(root.clone(), &json!({}))?;
    let outside = dir.path().join("outside");
    fs::write(&outside, "unchanged")?;
    symlink(dir.path(), root.join("parent"))?;
    symlink(&outside, root.join("link"))?;
    fs::hard_link(&outside, root.join("hard"))?;
    for path in [
        "../outside",
        "parent/outside",
        "link",
        "hard",
        outside.to_str().unwrap(),
    ] {
        assert!(
            local
                .call("s", "read_file", json!({"path":path}))
                .await
                .is_err(),
            "{path}"
        );
        assert!(
            local
                .call(
                    "s",
                    "write_file",
                    json!({"path":path,"overwrite":true,"content":"changed"})
                )
                .await
                .is_err(),
            "{path}"
        );
    }
    assert_eq!(
        local
            .call("s", "list_files", json!({"recursive":true}))
            .await?["files"],
        json!([])
    );
    assert!(
        local
            .call("s", "list_files", json!({"path":"parent"}))
            .await
            .is_err()
    );
    assert_eq!(fs::read_to_string(outside)?, "unchanged");
    Ok(())
}

#[tokio::test]
async fn refuse_invalid_or_oversized_inputs() -> Result<()> {
    let dir = tempdir()?;
    let local = Local::new(dir.path().into(), &json!({}))?;
    fs::File::create(dir.path().join("huge"))?.set_len(8 * 1024 * 1024 + 1)?;
    assert!(
        local
            .call("s", "read_file", json!({"path":"huge"}))
            .await
            .is_err()
    );
    assert!(
        local
            .call("s", "read_file", json!({"path":"huge","cmd":"bad"}))
            .await
            .is_err()
    );
    for extra in [
        json!({"open":true}),
        json!({"format":"../txt"}),
        json!({"filename":"../../bad.html"}),
    ] {
        let mut request = json!({"format":"html","content":"draft"});
        for (key, value) in extra.as_object().unwrap() {
            request[key] = value.clone();
        }
        assert!(local.call("s", "create_document", request).await.is_err());
    }
    Ok(())
}

#[tokio::test]
async fn concurrent_creates_have_one_winner() -> Result<()> {
    let dir = tempdir()?;
    let local = Local::new(dir.path().into(), &json!({}))?;
    let a = json!({"path":"note","content":"first"});
    let b = json!({"path":"note","content":"second"});
    let (first, second) = tokio::join!(
        local.call("a", "write_file", a),
        local.call("b", "write_file", b)
    );
    assert_ne!(first.is_ok(), second.is_ok());
    assert_eq!(
        fs::read_to_string(dir.path().join("note"))?,
        if first.is_ok() { "first" } else { "second" }
    );
    Ok(())
}

#[tokio::test]
async fn html_is_standalone_and_user_markup_is_inert() -> Result<()> {
    let dir = tempdir()?;
    let local = Local::new(dir.path().into(), &json!({}))?;
    let doc=local.call("s","create_document",json!({"filename":"报告.md","format":"html","title":"分析","content":"## 项目\n- **软件**\n<script>doSomething()</script>"})).await?;
    assert_eq!(doc["path"], "报告.html");
    let html = fs::read_to_string(dir.path().join("报告.html"))?;
    assert!(html.contains("<strong>软件</strong>"));
    assert!(!html.contains("<script>"));
    assert!(html.contains("&lt;script&gt;"));
    Ok(())
}

fn package(path: &std::path::Path, parts: &[(&str, &str)]) -> Result<()> {
    let mut zip = ZipWriter::new(fs::File::create(path)?);
    for (name, contents) in parts {
        zip.start_file(*name, SimpleFileOptions::default())?;
        zip.write_all(contents.as_bytes())?;
    }
    zip.finish()?;
    Ok(())
}

#[tokio::test]
async fn office_text_numeric_order_shared_strings_and_no_dtd() -> Result<()> {
    let dir = tempdir()?;
    let local = Local::new(dir.path().into(), &json!({}))?;
    package(
        &dir.path().join("a.xlsx"),
        &[
            (
                "xl/sharedStrings.xml",
                "<sst><si><r><t>人</t></r><r><t>数</t></r></si></sst>",
            ),
            (
                "xl/worksheets/sheet1.xml",
                r#"<worksheet><sheetData><row><c t="s"><v>0</v></c><c><v>10</v></c><c t="inlineStr"><is><t>甲</t></is></c></row></sheetData></worksheet>"#,
            ),
        ],
    )?;
    package(
        &dir.path().join("a.pptx"),
        &[
            ("ppt/slides/slide10.xml", "<p><t>last</t></p>"),
            ("ppt/slides/slide2.xml", "<p><t>A &amp; B</t></p>"),
        ],
    )?;
    package(
        &dir.path().join("a.docx"),
        &[(
            "word/document.xml",
            "<doc><p><t>第一</t><t>行</t></p><p><t>第二行</t></p></doc>",
        )],
    )?;
    package(
        &dir.path().join("a.odt"),
        &[(
            "content.xml",
            "<doc><body><h>Title</h><p>First<span> line</span></p></body></doc>",
        )],
    )?;
    for (path, expected) in [
        ("a.odt", "Title\nFirst line"),
        ("a.xlsx", "[Sheet 1]\n人数\t10\t甲\n"),
        ("a.pptx", "[Slide 1] A & B\n[Slide 2] last"),
        ("a.docx", "第一行\n第二行"),
    ] {
        let result = local.call("s", "read_file", json!({"path":path})).await?;
        assert_eq!(result["text"], expected);
    }
    package(
        &dir.path().join("bad.docx"),
        &[(
            "word/document.xml",
            "<!DOCTYPE doc [<!ENTITY text 'x'>]><doc><p><t>&text;</t></p></doc>",
        )],
    )?;
    assert!(
        local
            .call("s", "read_file", json!({"path":"bad.docx"}))
            .await
            .is_err()
    );
    Ok(())
}

#[tokio::test]
#[ignore = "requires /usr/bin/pandoc, inkscape 1.2+, pdftotext and CJK fonts"]
async fn real_document_round_trip() -> Result<()> {
    let dir = tempdir()?;
    let local = Local::new(dir.path().into(), &json!({}))?;
    for format in ["docx", "pptx", "pdf"] {
        let mut content = String::from("# 测试\n数字 1234\n# Summary\n");
        if format == "pdf" {
            content.push_str(&"multi page\n".repeat(100));
        }
        content.push_str("Final");
        let doc = local
            .call(
                "s",
                "create_document",
                json!({"format":format,"filename":"report","content":content}),
            )
            .await?;
        let output = local
            .call("s", "read_file", json!({"path":doc["path"]}))
            .await?;
        let text = output["text"].as_str().unwrap();
        assert!(
            text.contains("测试") && text.contains("1234") && text.contains("Final"),
            "{format}: {text}"
        );
    }
    Ok(())
}

#[tokio::test]
async fn ocr_rejects_file_lists_and_oversized_dimensions() -> Result<()> {
    let dir = tempdir()?;
    let local = Local::new(dir.path().into(), &json!({}))?;
    fs::write(dir.path().join("fake.png"), "/tmp/other-image.png")?;
    fs::write(
        dir.path().join("huge.png"),
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\xff\xff\xff\xff\xff\xff\xff",
    )?;
    for path in ["fake.png", "huge.png"] {
        assert!(
            local
                .call("s", "ocr_image", json!({"path":path}))
                .await
                .is_err()
        );
    }
    Ok(())
}

#[tokio::test]
#[ignore = "requires Tesseract (eng), ImageMagick and DejaVu Sans"]
async fn real_local_ocr() -> Result<()> {
    let dir = tempdir()?;
    let local = Local::new(dir.path().into(), &json!({}))?;
    for path in ["sample.png", "sample.jpg"] {
        let status = std::process::Command::new("/usr/bin/convert")
            .args([
                "-size",
                "640x160",
                "xc:white",
                "-font",
                "DejaVu-Sans",
                "-pointsize",
                "52",
                "-gravity",
                "center",
                "-annotate",
                "0",
                "CLAVIS 2027",
            ])
            .arg(dir.path().join(path))
            .status()?;
        assert!(status.success());
        let output = local.call("s", "ocr_image", json!({"path":path})).await?;
        assert!(output["text"].as_str().unwrap().contains("CLAVIS"));
    }
    Ok(())
}
