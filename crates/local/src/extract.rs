//! Parse selected OOXML parts in memory. Archive entries never become paths.
use anyhow::{Context, Result, bail, ensure};
use roxmltree::{Document, Node, ParsingOptions};
use std::io::{Cursor, Read};
use zip::ZipArchive;

type Package<'a> = ZipArchive<Cursor<&'a [u8]>>;
const XML_CAP: usize = 16 * 1024 * 1024;

struct Text {
    value: String,
    remaining: usize,
    truncated: bool,
}

impl Text {
    fn push(&mut self, s: &str) {
        for ch in s.chars() {
            if self.remaining == 0 {
                self.truncated = true;
                break;
            }
            self.value.push(ch);
            self.remaining -= 1;
        }
    }
}

fn parse(xml: &str) -> Result<Document<'_>> {
    Document::parse_with_options(
        xml,
        ParsingOptions {
            allow_dtd: false,
            nodes_limit: 250_000,
            ..Default::default()
        },
    )
    .context("invalid or oversized Office XML")
}

fn part(archive: &mut Package<'_>, name: &str, budget: &mut usize) -> Result<String> {
    let file = archive.by_name(name).context("Office part not found")?;
    ensure!(
        file.size() <= *budget as u64,
        "uncompressed Office data too large"
    );
    let mut xml = String::new();
    file.take(*budget as u64 + 1).read_to_string(&mut xml)?;
    *budget = budget
        .checked_sub(xml.len())
        .context("uncompressed Office data too large")?;
    Ok(xml)
}

fn text_runs(cell: Node<'_, '_>) -> String {
    cell.descendants()
        .filter(|n| n.tag_name().name() == "t")
        .filter_map(|n| n.text())
        .collect()
}

fn sheet(xml: &str, shared: &[String], out: &mut Text) -> Result<()> {
    let doc = parse(xml)?;
    let data = doc
        .root_element()
        .children()
        .find(|n| n.tag_name().name() == "sheetData")
        .context("missing worksheet data")?;
    for row in data.children().filter(|n| n.tag_name().name() == "row") {
        for (col, c) in row
            .children()
            .filter(|n| n.tag_name().name() == "c")
            .enumerate()
        {
            if col > 0 {
                out.push("\t");
            }
            let value = c
                .children()
                .find(|n| n.tag_name().name() == "v")
                .and_then(|n| n.text())
                .unwrap_or_default();
            match c.attribute("t") {
                Some("inlineStr") => out.push(&text_runs(c)),
                Some("s") => {
                    let i: usize = value.parse().context("invalid shared string index")?;
                    out.push(shared.get(i).context("missing shared string")?);
                }
                _ => out.push(value),
            }
            if out.truncated {
                return Ok(());
            }
        }
        out.push("\n");
    }
    Ok(())
}

fn paragraphs(xml: &str, out: &mut Text) -> Result<()> {
    let doc = parse(xml)?;
    let mut paragraph = false;
    for node in doc.descendants().filter(Node::is_element) {
        match node.tag_name().name() {
            "p" => {
                if paragraph {
                    out.push("\n");
                }
                paragraph = true;
            }
            "t" => out.push(node.text().unwrap_or_default()),
            "tab" => out.push("\t"),
            "br" | "cr" => out.push("\n"),
            _ => (),
        }
        if out.truncated {
            break;
        }
    }
    Ok(())
}

fn open_document(xml: &str, out: &mut Text) -> Result<()> {
    let doc = parse(xml)?;
    let body = doc
        .root_element()
        .children()
        .find(|n| n.tag_name().name() == "body")
        .context("missing OpenDocument body")?;
    let mut walked = 0;
    for node in body
        .descendants()
        .filter(|n| matches!(n.tag_name().name(), "p" | "h"))
    {
        if !out.value.is_empty() {
            out.push("\n");
        }
        for part in node.descendants() {
            walked += 1;
            ensure!(walked < 250_000, "OpenDocument nesting exceeds limit");
            match part.tag_name().name() {
                "line-break" => out.push("\n"),
                "tab" => out.push("\t"),
                "s" => out.push(" "),
                _ if part.is_text() => out.push(part.text().unwrap_or_default()),
                _ => (),
            }
            if out.truncated {
                return Ok(());
            }
        }
    }
    Ok(())
}

pub(crate) fn office(data: &[u8], extension: &str, limit: usize) -> Result<(String, bool)> {
    let mut archive = ZipArchive::new(Cursor::new(data)).context("invalid Office archive")?;
    ensure!(archive.len() <= 4096, "too many Office parts");
    let mut budget = XML_CAP;
    let mut shared = vec![];
    if extension == "xlsx" && archive.index_for_name("xl/sharedStrings.xml").is_some() {
        let xml = part(&mut archive, "xl/sharedStrings.xml", &mut budget)?;
        let document = parse(&xml)?;
        shared = document
            .root_element()
            .children()
            .filter(|n| n.tag_name().name() == "si")
            .map(text_runs)
            .collect();
    }
    let names = match extension {
        "docx" => vec![(1, "word/document.xml".to_owned())],
        "odt" | "odp" | "ods" => vec![(1, "content.xml".to_owned())],
        "xlsx" | "pptx" => {
            let prefix = if extension == "xlsx" {
                "xl/worksheets/sheet"
            } else {
                "ppt/slides/slide"
            };
            let mut numbered = archive
                .file_names()
                .filter_map(|name| {
                    let n = name
                        .strip_prefix(prefix)?
                        .strip_suffix(".xml")?
                        .parse::<u32>()
                        .ok()?;
                    Some((n, name.to_owned()))
                })
                .collect::<Vec<_>>();
            numbered.sort_unstable();
            numbered
        }
        _ => bail!("unsupported Office format"),
    };
    let mut out = Text {
        value: String::new(),
        remaining: limit,
        truncated: false,
    };
    for (index, (_, name)) in names.into_iter().enumerate() {
        let xml = part(&mut archive, &name, &mut budget)?;
        match extension {
            "xlsx" => {
                out.push(&format!("[Sheet {}]\n", index + 1));
                sheet(&xml, &shared, &mut out)?;
            }
            "pptx" => {
                if index > 0 {
                    out.push("\n");
                }
                out.push(&format!("[Slide {}] ", index + 1));
                paragraphs(&xml, &mut out)?;
            }
            "docx" => paragraphs(&xml, &mut out)?,
            _ => open_document(&xml, &mut out)?,
        }
        if out.truncated {
            break;
        }
    }
    ensure!(!out.value.trim().is_empty(), "no document text found");
    Ok((out.value, out.truncated))
}
