//! CPU VITS lives in the same pinned, isolated executable as Paraformer.
//! The child accepts UTF-8 over stdin, never model paths from a transcript.
use super::codec::MAX_PCM;
use crate::domain::text;
use anyhow::{Context, Result, ensure};
use serde_json::Value;
use std::{path::PathBuf, process::Stdio, time::Duration};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    process::Command,
    time::timeout,
};

#[derive(Clone)]
pub(super) struct Vits {
    program: PathBuf,
    library: PathBuf,
    dir: PathBuf,
}
impl Vits {
    pub(super) fn load(cfg: &Value) -> Result<Self> {
        let spec = &cfg["tts"];
        let program = PathBuf::from(text(spec, "program"));
        let library = PathBuf::from(text(spec, "library"));
        let dir = PathBuf::from(text(spec, "model_dir"));
        ensure!(
            cfg["enabled"] == true
                && cfg!(all(target_arch = "x86_64", target_os = "linux"))
                && program.is_absolute()
                && program.ends_with("clavis-asr")
                && program.is_file()
                && library.is_absolute()
                && library.ends_with("libsherpa-onnx-c-api.so")
                && library.is_file()
                && dir.is_absolute()
                && [
                    "tokens.txt",
                    "lexicon.txt",
                    "vits-aishell3.onnx",
                    "phone.fst",
                    "date.fst",
                    "number.fst"
                ]
                .iter()
                .all(|f| dir.join(f).is_file()),
            "configure trusted VITS helper, library and AISHELL3 model_dir"
        );
        Ok(Self {
            program,
            library,
            dir,
        })
    }
    pub(super) async fn render(&self, words: &str) -> Result<Vec<u8>> {
        ensure!(
            !words.is_empty() && words.len() <= 8192 && !words.contains('\0'),
            "invalid VITS phrase"
        );
        timeout(Duration::from_secs(45), async {
            let mut child = Command::new(&self.program)
                .args(["--vits"])
                .arg(&self.library)
                .current_dir(&self.dir)
                .env_clear()
                .env("OMP_NUM_THREADS", "2")
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::null())
                .kill_on_drop(true)
                .spawn()?;
            let mut input = child.stdin.take().context("missing VITS input")?;
            input.write_all(words.as_bytes()).await?;
            drop(input);
            let mut bytes = Vec::new();
            child
                .stdout
                .take()
                .context("missing VITS output")?
                .take((MAX_PCM + 1) as u64)
                .read_to_end(&mut bytes)
                .await?;
            ensure!(
                !bytes.is_empty()
                    && bytes.len() <= MAX_PCM
                    && bytes.len().is_multiple_of(2)
                    && child.wait().await?.success(),
                "VITS synthesis failed"
            );
            Ok(bytes)
        })
        .await
        .context("VITS timeout")?
    }
}
