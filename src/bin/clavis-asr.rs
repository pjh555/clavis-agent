//! Model process for one trusted local voice configuration. Keep native code
//! out of the multithreaded agent. No sockets or per-request path arguments.
#[cfg(all(
    target_os = "linux",
    target_arch = "x86_64",
    target_pointer_width = "64"
))]
#[path = "clavis-asr/native.rs"]
mod native;
#[path = "../realtime/asr_wire.rs"]
mod wire;

#[cfg(all(
    target_os = "linux",
    target_arch = "x86_64",
    target_pointer_width = "64"
))]
fn run() -> anyhow::Result<()> {
    use anyhow::{Context, ensure};
    use std::io::{self, Read, Write};
    let mut args = std::env::args_os().skip(1).peekable();
    let vits = args.peek().is_some_and(|v| v == "--vits");
    if vits {
        args.next();
    }
    let library = std::path::PathBuf::from(args.next().context("missing library")?);
    ensure!(
        args.next().is_none() && library.is_absolute(),
        "invalid library"
    );
    if vits {
        let mut text = String::new();
        io::stdin().take(8193).read_to_string(&mut text)?;
        ensure!(
            !text.is_empty() && text.len() <= 8192,
            "invalid speech input"
        );
        return io::stdout()
            .write_all(&native::speak(&library, &text)?)
            .map_err(Into::into);
    }
    let mut model = native::Model::open(&library)?;
    let mut input = io::stdin().lock();
    let mut output = io::stdout().lock();
    output.write_all(wire::READY)?;
    output.flush()?;
    let mut header = [0; 8];
    loop {
        // A clean EOF between utterances is an orderly shutdown.
        if input.read(&mut header[..1])? == 0 {
            return Ok(());
        }
        input.read_exact(&mut header[1..])?;
        let id = u32::from_le_bytes(header[..4].try_into()?);
        let n = u32::from_le_bytes(header[4..].try_into()?) as usize;
        ensure!(
            id != 0 && (2..=wire::MAX_PCM).contains(&n) && n.is_multiple_of(2),
            "invalid frame"
        );
        let mut pcm = vec![0; n];
        input.read_exact(&mut pcm)?;
        let samples: Vec<f32> = pcm
            .as_chunks::<2>()
            .0
            .iter()
            .map(|&bytes| f32::from(i16::from_le_bytes(bytes)) / 32768.)
            .collect();
        let text = model.recognize(&samples)?;
        ensure!(
            text.len() <= wire::MAX_TEXT && !text.contains('\0'),
            "invalid transcript"
        );
        output.write_all(&id.to_le_bytes())?;
        output.write_all(&(text.len() as u32).to_le_bytes())?;
        output.write_all(text.as_bytes())?;
        output.flush()?;
    }
}

#[cfg(all(
    target_os = "linux",
    target_arch = "x86_64",
    target_pointer_width = "64"
))]
fn main() {
    if let Err(error) = run() {
        eprintln!("clavis-asr: {error}");
        std::process::exit(1)
    }
}

#[cfg(not(all(
    target_os = "linux",
    target_arch = "x86_64",
    target_pointer_width = "64"
)))]
fn main() {
    eprintln!("clavis-asr requires Linux x86-64");
    std::process::exit(1)
}
