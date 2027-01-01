//! Emit a closed subset of HTML/SVG: user text never supplies raw tags,
//! filesystem references, CSS, media, or arguments to the external programs.
use crate::{process::convert, scope::FILE_CAP};
use anyhow::{Result, bail, ensure};
use serde_json::{Value, json};
use std::{fmt::Write, path::Path};

const PANDOC: &str = "/usr/bin/pandoc";
const INKSCAPE: &str = "/usr/bin/inkscape";
const PDFTOTEXT: &str = "/usr/bin/pdftotext";

pub(crate) fn status() -> Value {
    let installed = |path: &str| Path::new(path).is_file();
    json!({
        "scope":"workspace","read":{"docx":true,"pptx":true,"xlsx":true,"odt":true,"ods":true,"odp":true,"pdf":installed(PDFTOTEXT)},
        "create":{"docx":installed(PANDOC),"pptx":installed(PANDOC),"html":true,"pdf":installed(INKSCAPE)},
        "live_edit":false
    })
}

pub(crate) async fn pdf_text(bytes: &[u8]) -> Result<Vec<u8>> {
    convert(PDFTOTEXT, &["-enc", "UTF-8", "-", "-"], bytes, FILE_CAP).await
}

fn escape(s: &str) -> String {
    s.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
}

fn inline(s: &str) -> String {
    let mut html = String::new();
    let mut rest = s;
    while let Some(i) = rest.find('*') {
        html.push_str(&escape(&rest[..i]));
        rest = &rest[i..];
        let (marker, tag) = if rest.starts_with("**") {
            ("**", "strong")
        } else {
            ("*", "em")
        };
        rest = &rest[marker.len()..];
        if let Some(end) = rest.find(marker) {
            write!(html, "<{tag}>{}</{tag}>", escape(&rest[..end])).unwrap();
            rest = &rest[end + marker.len()..];
        } else {
            html.push_str(marker);
        }
    }
    html.push_str(&escape(rest));
    html
}

fn blocks<'a>(title: &'a str, content: &'a str) -> impl Iterator<Item = (&'static str, &'a str)> {
    let title =
        (!title.is_empty() && !content.trim_start().starts_with("# ")).then_some(("h1", title));
    title.into_iter().chain(content.lines().map(|line| {
        let line = line.trim();
        for (prefix, kind) in [
            ("# ", "h1"),
            ("## ", "h2"),
            ("### ", "h3"),
            ("#### ", "h4"),
            ("- ", "li"),
            ("* ", "li"),
            ("> ", "blockquote"),
        ] {
            if let Some(s) = line.strip_prefix(prefix) {
                return (kind, s);
            }
        }
        ("p", line)
    }))
}

fn html(title: &str, content: &str) -> String {
    let mut out = format!(
        r#"<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'"><title>{}</title><style>body{{font:17px/1.7 system-ui;color:#172740;max-width:46rem;padding:2rem;margin:auto;overflow-wrap:anywhere}}h1,h2{{line-height:1.3}}blockquote{{border-left:3px solid #278069;padding-left:1rem;margin-left:0}}</style></head><body>"#,
        escape(title)
    );
    let mut list = false;
    for (tag, line) in blocks(title, content) {
        if line.is_empty() {
            continue;
        }
        if list && tag != "li" {
            out.push_str("</ul>");
            list = false;
        }
        if !list && tag == "li" {
            out.push_str("<ul>");
            list = true;
        }
        writeln!(out, "<{tag}>{}</{tag}>", inline(line)).unwrap();
    }
    if list {
        out.push_str("</ul>");
    }
    out.push_str("</body></html>");
    out
}

// Inkscape's multi-page SVG dialect lets Cairo embed the fonts available on
// this machine, including CJK. Bound pages and line lengths before spawning it.
fn svg(title: &str, content: &str) -> Result<String> {
    let mut body = String::new();
    let mut page = 0;
    let mut y = 60;
    for (tag, line) in blocks(title, content) {
        let size = match tag {
            "h1" => 30,
            "h2" => 24,
            "h3" | "h4" => 20,
            _ => 16,
        };
        let weight = if size > 16 { "bold" } else { "normal" };
        let x = if matches!(tag, "li" | "blockquote") {
            100
        } else {
            72
        };
        if size > 16 {
            y += 12;
        }
        if line.is_empty() {
            y += 8;
            continue;
        }
        let line = line.replace("**", "");
        let mut rest = line.as_str();
        let mut bullet = if tag == "li" { "• " } else { "" };
        while !rest.is_empty() {
            let mut width = 0;
            let mut split = rest.len();
            for (pos, ch) in rest.char_indices() {
                width += if ch.is_ascii() { size * 7 / 10 } else { size };
                if width > 680 - x {
                    split = pos;
                    break;
                }
            }
            y += size * 3 / 2;
            if y > 1050 {
                page += 1;
                ensure!(page < 100, "document exceeds 100 pages");
                y = 60 + size;
            }
            writeln!(body,r#"<text x="{x}" y="{}" font-size="{size}" font-weight="{weight}">{bullet}{}</text>"#, y + 1123*page,escape(&rest[..split])).unwrap();
            rest = &rest[split..];
            bullet = "";
        }
        y += 6;
    }
    let mut doc = String::from(
        r#"<svg xmlns="http://www.w3.org/2000/svg" xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape" xmlns:sodipodi="http://sodipodi.sourceforge.net/DTD/sodipodi-0.dtd" width="794" height="1123" viewBox="0 0 794 1123"><sodipodi:namedview>"#,
    );
    for p in 0..=page {
        write!(
            doc,
            r#"<inkscape:page x="0" y="{}" width="794" height="1123"/>"#,
            p * 1123
        )
        .unwrap();
    }
    doc.push_str(
        r##"</sodipodi:namedview><g font-family="Noto Sans CJK SC, sans-serif" fill="#172740">"##,
    );
    doc.push_str(&body);
    doc.push_str("</g></svg>");
    Ok(doc)
}

pub(crate) async fn render(format: &str, title: &str, content: &str) -> Result<Vec<u8>> {
    ensure!(
        title.len() <= 1024
            && !content.trim().is_empty()
            && content.len() <= 256 * 1024
            && content.lines().count() <= 5000,
        "invalid document or size limit exceeded"
    );
    ensure!(
        !title
            .chars()
            .chain(content.chars())
            .any(|ch| ch.is_control() && !matches!(ch, '\t' | '\n' | '\r')),
        "control character in document"
    );
    match format {
        "html" => Ok(html(title, content).into_bytes()),
        "docx" | "pptx" => {
            let html = html(title, content);
            let mut args = vec!["--from", "html", "--to", format, "--output", "-"];
            if format == "pptx" {
                args.push("--slide-level=1");
            }
            let bytes = convert(PANDOC, &args, html.as_bytes(), FILE_CAP).await?;
            ensure!(bytes.starts_with(b"PK"), "invalid Office output");
            Ok(bytes)
        }
        "pdf" => {
            let svg = svg(title, content)?;
            let bytes = convert(
                INKSCAPE,
                &["--pipe", "--export-type=pdf", "--export-filename=-"],
                svg.as_bytes(),
                FILE_CAP,
            )
            .await?;
            ensure!(bytes.starts_with(b"%PDF-"), "invalid PDF output");
            Ok(bytes)
        }
        _ => bail!("expected html, docx, pptx or pdf"),
    }
}
