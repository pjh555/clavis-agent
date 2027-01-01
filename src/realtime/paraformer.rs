//! Opt-in, utterance-level CPU recognition. The daemon pins the executable and
//! model. PCM and transcripts are neither command arguments nor named files.
use super::{
    asr_wire::{MAX_PCM, MAX_TEXT},
    resident,
};
use crate::{audio::wav, domain::text};
use anyhow::{Context, Result, ensure};
use rustix::fs::{MemfdFlags, SealFlags, fcntl_add_seals, memfd_create};
use serde_json::Value;
use std::{
    fs::File,
    io::{Seek, Write},
    os::unix::fs::PermissionsExt,
    path::PathBuf,
    process::Stdio,
    time::Duration,
};
use tokio::{io::AsyncReadExt, process::Command, time::timeout};

#[derive(Clone)]
pub(super) enum Paraformer {
    Once { program: PathBuf, dir: PathBuf },
    Resident(resident::Client),
}

enum Settings {
    Once { program: PathBuf, dir: PathBuf },
    Resident(resident::Config),
}

impl Paraformer {
    pub(super) fn validate(cfg: &Value) -> Result<()> {
        Self::config(cfg).map(|_| ())
    }

    pub(super) fn connect(
        cfg: &Value,
        pool: &resident::ResidentPool,
        shutdown: &tokio_util::sync::CancellationToken,
    ) -> Result<Self> {
        Ok(match Self::config(cfg)? {
            Settings::Once { program, dir } => Self::Once { program, dir },
            Settings::Resident(config) => Self::Resident(pool.connect(config, shutdown)),
        })
    }

    fn config(cfg: &Value) -> Result<Settings> {
        let options = &cfg["paraformer"];
        ensure!(
            options.get("resident").is_none_or(Value::is_boolean),
            "voice.paraformer.resident must be boolean"
        );
        let resident = options["resident"] == true;
        let executable = if resident {
            "clavis-asr"
        } else {
            "sherpa-onnx-offline"
        };
        let program = PathBuf::from(text(options, "program"));
        let dir = PathBuf::from(text(options, "model_dir"));
        ensure!(
            cfg["enabled"] == true
                && program.is_absolute()
                && program.ends_with(executable)
                && program.is_file()
                && program.metadata()?.permissions().mode() & 0o111 != 0
                && dir.is_absolute()
                && dir.join("tokens.txt").is_file()
                && dir.join("model.int8.onnx").is_file(),
            "configure absolute voice.paraformer.program and model_dir with {executable}, tokens.txt and model.int8.onnx"
        );
        if !resident {
            ensure!(
                options.get("library").is_none() && options.get("idle_secs").is_none(),
                "Paraformer library and idle_secs require resident=true"
            );
            return Ok(Settings::Once { program, dir });
        }
        ensure!(
            cfg!(all(
                target_os = "linux",
                target_arch = "x86_64",
                target_pointer_width = "64"
            )),
            "resident ASR requires Linux x86-64"
        );
        let library = PathBuf::from(text(options, "library"));
        ensure!(
            library.is_absolute()
                && library.ends_with("libsherpa-onnx-c-api.so")
                && library.is_file(),
            "configure absolute voice.paraformer.library with libsherpa-onnx-c-api.so"
        );
        let idle = match options.get("idle_secs") {
            Some(n) => n
                .as_u64()
                .filter(|v| (1..=3600).contains(v))
                .context("voice.paraformer.idle_secs must be 1..3600")?,
            None => 300,
        };
        Ok(Settings::Resident(resident::Config {
            program,
            dir,
            library,
            idle: Duration::from_secs(idle),
        }))
    }

    pub(super) async fn recognize(&self, pcm: &[u8]) -> Result<String> {
        ensure!(
            !pcm.is_empty() && pcm.len().is_multiple_of(2) && pcm.len() <= MAX_PCM,
            "invalid Paraformer PCM"
        );
        let (program, dir) = match self {
            Self::Resident(client) => return client.recognize(pcm).await,
            Self::Once { program, dir } => (program, dir),
        };
        let mut audio = File::from(memfd_create(
            "clavis-asr",
            MemfdFlags::CLOEXEC | MemfdFlags::ALLOW_SEALING,
        )?);
        audio.write_all(&wav(pcm))?;
        audio.rewind()?;
        fcntl_add_seals(
            &audio,
            SealFlags::WRITE | SealFlags::SHRINK | SealFlags::GROW | SealFlags::SEAL,
        )?;
        let mut child = Command::new(program)
            .env_clear()
            .current_dir(dir)
            .args([
                "--print-args=0",
                "--model-type=paraformer",
                "--num-threads=2",
                "--paraformer=model.int8.onnx",
                "--tokens=tokens.txt",
                "/proc/self/fd/0",
            ])
            .stdin(Stdio::from(audio))
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .kill_on_drop(true)
            .spawn()
            .context("cannot launch local Paraformer")?;
        timeout(Duration::from_secs(45), async {
            let mut bytes = Vec::new();
            child
                .stdout
                .take()
                .context("missing recognition output")?
                .take(262145)
                .read_to_end(&mut bytes)
                .await?;
            ensure!(bytes.len() <= 262144, "oversized recognition output");
            ensure!(child.wait().await?.success(), "local Paraformer failed");
            transcript(&bytes)
        })
        .await
        .context("Paraformer timeout")?
    }
}

fn transcript(bytes: &[u8]) -> Result<String> {
    let result: Value = serde_json::from_slice(bytes).context("invalid recognition result")?;
    let words = result["text"]
        .as_str()
        .context("missing recognition text")?
        .trim();
    ensure!(
        words.len() <= MAX_TEXT && !words.contains('\0'),
        "invalid transcript"
    );
    Ok(words.to_owned())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn configuration_is_host_only_and_requires_local_files() {
        for program in [
            "/usr/bin/true",
            "sherpa-onnx-offline",
            "/tmp/missing/sherpa-onnx-offline",
        ] {
            assert!(
                Paraformer::validate(
                    &json!({"enabled":true,"paraformer":{"program":program,"model_dir":"."}})
                )
                .is_err()
            );
        }
    }
    #[test]
    #[cfg(all(
        target_os = "linux",
        target_arch = "x86_64",
        target_pointer_width = "64"
    ))]
    fn resident_config_requires_an_explicit_host_library_and_bounded_idle() -> Result<()> {
        use std::fs;
        let root = tempfile::tempdir()?;
        let dir = root.path();
        let program = dir.join("clavis-asr");
        for file in [
            "model.int8.onnx",
            "tokens.txt",
            "libsherpa-onnx-c-api.so",
            "clavis-asr",
        ] {
            fs::write(dir.join(file), "")?;
        }
        fs::set_permissions(&program, fs::Permissions::from_mode(0o700))?;
        let valid = json!({"enabled":true,"paraformer":{"resident":true,"program":program,
            "library":dir.join("libsherpa-onnx-c-api.so"), "model_dir":dir}});
        Paraformer::validate(&valid)?;
        for (key, value) in [
            ("resident", json!("true")),
            ("resident", json!(false)),
            ("library", Value::Null),
            ("library", json!("libsherpa-onnx-c-api.so")),
            ("library", json!(program)),
            ("idle_secs", json!(0)),
            ("idle_secs", json!(3601)),
            ("idle_secs", json!("300")),
        ] {
            let mut cfg = valid.clone();
            cfg["paraformer"][key] = value;
            assert!(Paraformer::validate(&cfg).is_err(), "{cfg}");
        }
        Ok(())
    }
    #[test]
    fn only_one_bounded_json_transcript() {
        assert_eq!(
            transcript(r#"{"text":" 你好 世界 ","tokens":["你","好"]}"#.as_bytes()).unwrap(),
            "你好 世界"
        );
        for invalid in [
            r#"{"text":42}"#,
            r#"{"text":"one"}{"text":"two"}"#,
            r#"{"text":"a\u0000b"}"#,
            "{}",
            "",
        ] {
            assert!(transcript(invalid.as_bytes()).is_err());
        }
        assert!(transcript(json!({"text":"a".repeat(16385)}).to_string().as_bytes()).is_err());
    }

    #[tokio::test]
    #[ignore = "requires a local Sherpa-ONNX Paraformer model and 16kHz mono s16le audio"]
    async fn local_chinese_pcm() -> Result<()> {
        let var = std::env::var;
        let recognizer = Paraformer::connect(
            &json!({"enabled":true,"paraformer":{
                "program":var("CLAVIS_TEST_PARAFORMER_BIN")?,"model_dir":var("CLAVIS_TEST_PARAFORMER_DIR")?
            }}),
            &Default::default(),
            &Default::default(),
        )?;
        let audio = std::fs::read(var("CLAVIS_TEST_PARAFORMER_PCM")?)?;
        assert!(recognizer.recognize(&[1]).await.is_err());
        assert_eq!(
            recognizer.recognize(&audio).await?,
            var("CLAVIS_TEST_PARAFORMER_EXPECT")?
        );
        Ok(())
    }
}
