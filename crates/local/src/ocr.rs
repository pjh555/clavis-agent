//! Only pass actual image data to the OCR program. Its file-list mode would
//! otherwise let arbitrary text redirect reads outside the workspace.
use crate::{TEXT_CAP, process::convert};
use anyhow::{Context, Result, ensure};
use serde::Deserialize;
use serde_json::{Value, json};
use std::path::PathBuf;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Request {
    pub path: PathBuf,
    pub language: Option<String>,
    pub purpose: Option<String>,
}

fn dimensions(bytes: &[u8]) -> Option<(u32, u32)> {
    if bytes.starts_with(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR") {
        return Some((
            u32::from_be_bytes(bytes.get(16..20)?.try_into().ok()?),
            u32::from_be_bytes(bytes.get(20..24)?.try_into().ok()?),
        ));
    }
    let mut data = bytes.strip_prefix(b"\xff\xd8")?;
    while let [0xff, marker, hi, lo, ..] = data {
        let len = u16::from_be_bytes([*hi, *lo]) as usize;
        if len < 2 || *marker == 0xda {
            return None;
        }
        if matches!(*marker, 0xc0..=0xc2) && len >= 8 {
            let frame = data.get(5..9)?;
            return Some((
                u16::from_be_bytes([frame[2], frame[3]]) as u32,
                u16::from_be_bytes([frame[0], frame[1]]) as u32,
            ));
        }
        data = data.get(2 + len..)?;
    }
    None
}

pub(crate) async fn recognize(input: Request, bytes: &[u8]) -> Result<Value> {
    let (w, h) = dimensions(bytes).context("expected a PNG or JPEG")?;
    ensure!(
        (1..=8192).contains(&w) && (1..=8192).contains(&h) && w * h <= 16_000_000,
        "image too large or invalid"
    );
    let language = input.language.as_deref().unwrap_or("eng");
    ensure!(
        language.len() <= 48
            && language.split('+').all(|name| !name.is_empty()
                && name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')),
        "unsupported OCR language"
    );
    let purpose = input.purpose.as_deref().unwrap_or("text_recognition");
    ensure!(
        purpose == "text_recognition",
        "only plain text OCR supported"
    );
    let raw = convert(
        "/usr/bin/tesseract",
        &["stdin", "stdout", "-l", language],
        bytes,
        1024 * 1024,
    )
    .await?;
    let text = String::from_utf8(raw)?;
    let text = text.trim();
    ensure!(!text.is_empty(), "no text recognized");
    let end = text.char_indices().nth(TEXT_CAP).map(|(pos, _)| pos);
    Ok(
        json!({"path":input.path,"purpose":purpose,"source":"tesseract","language":language,
        "text":&text[..end.unwrap_or(text.len())],"truncated":end.is_some()}),
    )
}
