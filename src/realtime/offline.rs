//! Optional CPU speech backends. Only the daemon chooses an executable,
//! filter graph or model directory. User text is never part of that graph.
use crate::domain::text;
use anyhow::{Context, Result, ensure};
use serde_json::Value;
use std::{
    os::unix::fs::{OpenOptionsExt, PermissionsExt},
    path::{Path, PathBuf},
    process::Stdio,
    time::Duration,
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    process::{Child, Command},
    time::timeout,
};

fn ffmpeg() -> Command {
    let mut cmd = Command::new("ffmpeg");
    cmd.env_clear()
        .env("PATH", "/usr/bin:/bin")
        .args([
            "-nostdin",
            "-v",
            "error",
            "-filter_threads",
            "1",
            "-threads",
            "1",
        ])
        .kill_on_drop(true)
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    cmd
}

pub(super) fn model(cfg: &Value) -> Result<PathBuf> {
    let dir = PathBuf::from(text(cfg, "pocketsphinx_dir"));
    ensure!(
        cfg["enabled"] == true
            && dir.is_absolute()
            && [
                "en-us/mdef",
                "en-us/feat.params",
                "en-us.lm.bin",
                "cmudict-en-us.dict"
            ]
            .iter()
            .all(|p| dir.join(p).is_file()),
        "configure voice.pocketsphinx_dir with an absolute en-us model directory"
    );
    Ok(dir)
}

pub(super) async fn recognize(dir: &Path, pcm: &[u8]) -> Result<String> {
    ensure!(
        !pcm.is_empty() && pcm.len() % 2 == 0 && pcm.len() <= 32_000 * 60,
        "invalid speech input"
    );
    let mut child=ffmpeg().current_dir(dir).stdin(Stdio::piped())
        .args(["-f","s16le","-ar","16000","-ac","1","-i","pipe:0",
           "-af","apad=pad_dur=1,asr=hmm=en-us:dict=cmudict-en-us.dict:lm=en-us.lm.bin,ametadata=mode=print:key=lavfi.asr.text:file=-",
           "-f","null","-"]).spawn().context("ffmpeg unavailable")?;
    let mut input = child.stdin.take().context("missing ASR input")?;
    let mut output = child
        .stdout
        .take()
        .context("missing ASR output")?
        .take(65537);
    timeout(Duration::from_secs(45), async {
        let mut bytes = Vec::new();
        let send = async move {
            input.write_all(pcm).await?;
            input.shutdown().await
        };
        let receive = async {
            output.read_to_end(&mut bytes).await?;
            ensure!(bytes.len() <= 65536, "recognition output too large");
            Ok::<_, anyhow::Error>(())
        };
        tokio::try_join!(
            async { send.await.context("ASR input interrupted") },
            receive
        )?;
        ensure!(
            child.wait().await?.success(),
            "ffmpeg asr failed, check PocketSphinx filters and models"
        );
        let words = std::str::from_utf8(&bytes)?
            .lines()
            .filter_map(|line| line.strip_prefix("lavfi.asr.text="))
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .collect::<Vec<_>>()
            .join(" ");
        ensure!(words.len() <= 16384, "transcript too large");
        Ok(words)
    })
    .await
    .context("offline ASR timed out")?
}

pub(super) struct Flite {
    child: Child,
    _scratch: tempfile::TempDir,
}

fn speech_text(words: &str) -> Result<tempfile::TempDir> {
    use std::io::Write;
    let dir = tempfile::Builder::new()
        .permissions(std::fs::Permissions::from_mode(0o700))
        .tempdir()?;
    std::fs::OpenOptions::new()
        .create_new(true)
        .write(true)
        .mode(0o600)
        .open(dir.path().join("input.txt"))?
        .write_all(words.as_bytes())?;
    Ok(dir)
}

impl Flite {
    pub(super) fn start(voice: &str, words: &str) -> Result<Self> {
        ensure!(
            matches!(voice, "slt" | "kal" | "kal16" | "awb" | "rms"),
            "unsupported Flite voice"
        );
        ensure!(
            !words.trim().is_empty() && words.len() <= 16384 && !words.contains('\0'),
            "invalid speech text"
        );
        let scratch = speech_text(words)?;
        let child = ffmpeg()
            .current_dir(scratch.path())
            .stdin(Stdio::null())
            .args([
                "-f",
                "lavfi",
                "-i",
                &format!("flite=textfile=input.txt:voice={voice}"),
                "-ac",
                "1",
                "-ar",
                "24000",
                "-f",
                "s16le",
                "pipe:1",
            ])
            .spawn()
            .context("ffmpeg unavailable")?;
        Ok(Self {
            child,
            _scratch: scratch,
        })
    }

    pub(super) async fn next(&mut self) -> Result<Option<Vec<u8>>> {
        timeout(Duration::from_secs(10), async {
            let mut buf = vec![0; 4096];
            let n = self
                .child
                .stdout
                .as_mut()
                .context("missing Flite output")?
                .read(&mut buf)
                .await?;
            if n == 0 {
                ensure!(
                    self.child.wait().await?.success(),
                    "ffmpeg flite failed, check filter availability"
                );
                return Ok(None);
            }
            buf.truncate(n);
            Ok(Some(buf))
        })
        .await
        .context("offline TTS stalled")?
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn scratch_is_private_and_scoped() -> Result<()> {
        let tmp = speech_text("test")?;
        let path = tmp.path().join("input.txt");
        for entry in [tmp.path(), path.as_path()] {
            assert_eq!(entry.metadata()?.permissions().mode() & 0o077, 0);
        }
        drop(tmp);
        assert!(!path.exists());
        Ok(())
    }
    #[test]
    fn host_validates_local_paths_and_voice_before_spawning() {
        for path in ["", "relative/model", "/missing-model"] {
            assert!(model(&serde_json::json!({"enabled":true,"pocketsphinx_dir":path})).is_err());
        }
        assert!(Flite::start("kal:voice=slt", "abc").is_err());
        assert!(Flite::start("slt", "a\0b").is_err());
    }
}
