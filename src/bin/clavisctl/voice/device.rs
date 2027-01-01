//! Local PulseAudio / pipewire-pulse bridge. Only the explicit CLI command
//! owns devices. A transcript, daemon command or model cannot choose a device.
use super::{echo::Echo, *};
use std::cell::RefCell;
use std::{collections::VecDeque, process::Stdio};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    process::{Child, Command},
    signal::unix::{SignalKind, signal},
};

const PACTL: &str = "/usr/bin/pactl";
const PACAT: &str = "/usr/bin/pacat";
const MAX_PCM: usize = 90 * 24_000 * 2; // Same ceiling as the server, no unbounded backlog.

fn pulse(program: &str) -> Command {
    let mut cmd = Command::new(program);
    // Do not pass model keys or agent configuration to the audio utilities.
    cmd.env_clear();
    for key in [
        "HOME",
        "XDG_RUNTIME_DIR",
        "XDG_CONFIG_HOME",
        "PULSE_RUNTIME_PATH",
        "PULSE_SERVER",
        "PULSE_COOKIE",
        "PULSE_SOURCE",
        "PULSE_SINK",
    ] {
        if let Some(value) = env::var_os(key) {
            cmd.env(key, value);
        }
    }
    cmd.stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .kill_on_drop(true);
    cmd
}

async fn query(args: &[&str]) -> Result<String> {
    let mut child = pulse(PACTL)
        .args(args)
        .stdout(Stdio::piped())
        .spawn()
        .context("install /usr/bin/pactl to enumerate audio devices")?;
    timeout(Duration::from_secs(3), async {
        let mut output = Vec::new();
        let max = 64 * 1024;
        child
            .stdout
            .take()
            .unwrap()
            .take(max + 1)
            .read_to_end(&mut output)
            .await?;
        ensure!(output.len() <= max as usize, "audio device list too large");
        ensure!(
            child.wait().await?.success(),
            "cannot query PulseAudio, check PulseAudio or pipewire-pulse"
        );
        Ok(String::from_utf8(output)?)
    })
    .await
    .context("PulseAudio device query timed out")?
}

fn valid(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= 255
        && !name.starts_with('-')
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._:-".contains(&b))
}

fn names(table: &str) -> Vec<&str> {
    table
        .lines()
        .filter_map(|line| line.split('\t').nth(1))
        .filter(|name| valid(name))
        .collect()
}

struct Devices {
    sources: String,
    sinks: String,
    source: String,
    sink: String,
}

impl Devices {
    async fn discover() -> Result<Self> {
        let (sources, sinks, source, sink) = tokio::try_join!(
            query(&["list", "short", "sources"]),
            query(&["list", "short", "sinks"]),
            query(&["get-default-source"]),
            query(&["get-default-sink"])
        )?;
        Ok(Self {
            sources,
            sinks,
            source,
            sink,
        })
    }

    fn select<'a>(&'a self, args: &'a [String]) -> Result<(&'a str, &'a str)> {
        let (source, sink) = match args {
            [] => {
                ensure!(
                    !self.source.trim().ends_with(".monitor"),
                    "default source is a monitor, specify SOURCE SINK explicitly"
                );
                (self.source.trim(), self.sink.trim())
            }
            [source, sink] => (source.as_str(), sink.as_str()),
            _ => {
                bail!(
                    "usage: clavisctl voice-live [--feedback | --schedule] [--aec | --native [--auto-route]] [SOURCE SINK]"
                )
            }
        };
        ensure!(
            names(&self.sources).contains(&source),
            "unknown audio source, run voice-devices"
        );
        ensure!(
            names(&self.sinks).contains(&sink),
            "unknown audio sink, run voice-devices"
        );
        Ok((source, sink))
    }
}

pub(in super::super) async fn devices() -> Result<()> {
    let list = Devices::discover().await?;
    println!(
        "{}",
        json!({
            "backend":"pulse","sources":names(&list.sources),"sinks":names(&list.sinks),
            "default_source": list.source.trim(), "default_sink":list.sink.trim(),
            "pacat_available":fs::metadata(PACAT).is_ok_and(|m|m.is_file() && m.permissions().mode() & 0o111 != 0)
        })
    );
    Ok(())
}

fn start(name: &str, record: bool, native: bool) -> Result<Child> {
    let mut cmd = pulse(PACAT);
    cmd.args([
        "--raw",
        "--format=s16le",
        "--channels=1",
        "--latency-msec=40",
        "--process-time-msec=10",
        "--client-name=Clavis",
    ])
    .arg(format!("--device={name}"));
    if record {
        cmd.args([
            "--record",
            if native {
                "--rate=24000"
            } else {
                "--rate=16000"
            },
        ])
        .stdout(Stdio::piped());
    } else {
        cmd.args(["--playback", "--rate=24000"])
            .stdin(Stdio::piped());
    }
    cmd.spawn().context("cannot start /usr/bin/pacat")
}

async fn stop(child: &mut Child) -> Result<()> {
    if child.try_wait()?.is_none() {
        timeout(Duration::from_secs(1), child.kill())
            .await
            .context("pacat failed to stop")??;
    }
    Ok(())
}

async fn prepare(
    cfg: ClientConfig,
    args: &[String],
    native: bool,
    route: bool,
    schedule: bool,
) -> Result<(String, String, LiveSocket)> {
    let devices = Devices::discover().await?;
    let (source, sink) = devices.select(args)?;
    let socket = if native {
        let (mut socket, ready) = connect_live(cfg).await?;
        ensure!(
            ready["native_available"] == true,
            "enable voice.native first"
        );
        let command = json!({"type":"native.start","auto_route":route});
        timeout(
            Duration::from_secs(5),
            socket.send(Message::Text(command.to_string().into())),
        )
        .await??;
        let Some(Ok(Message::Text(raw))) = timeout(Duration::from_secs(15), socket.next()).await?
        else {
            bail!("native startup failed")
        };
        let ready = decode_event(&raw)?;
        ensure!(
            ready["type"] == "native.started"
                && ready["rate"] == 24000
                && ready["format"] == "pcm16le"
                && ready["channels"] == 1
                && (if route {
                    matches!(ready["routing"].as_str(), Some("model" | "rules"))
                } else {
                    ready["routing"] == "off"
                }),
            "unexpected native session"
        );
        socket
    } else {
        open(cfg, schedule).await?
    };
    Ok((source.to_owned(), sink.to_owned(), socket))
}

pub(in super::super) async fn live(cfg: ClientConfig, args: &[String]) -> Result<()> {
    let schedule = args.first().is_some_and(|s| s == "--schedule");
    let (feedback, args) = match args {
        [flag, rest @ ..] if flag == "--feedback" || schedule => (true, rest),
        _ => (false, args),
    };
    let (native, route, args) = match args {
        [flag, opt, rest @ ..] if flag == "--native" && opt == "--auto-route" => (true, true, rest),
        [flag, rest @ ..] if flag == "--native" => (true, false, rest),
        _ => (false, false, args),
    };
    ensure!(
        !native || args.first().is_none_or(|a| a != "--aec"),
        "native mode needs headphones or external AEC"
    );
    ensure!(!feedback || !native, "feedback requires local PCM mode");
    let (echo, args) = match args {
        [flag, rest @ ..] if flag == "--aec" => (Some(RefCell::new(Echo::new())), rest),
        _ => (None, args),
    };
    ensure!(
        args.is_empty() || args.len() == 2,
        "usage: clavisctl voice-live [--feedback | --schedule] [--aec | --native [--auto-route]] [SOURCE SINK]"
    );
    ensure!(
        args.iter().all(|arg| valid(arg)),
        "invalid audio device name"
    );
    let mut interrupt = signal(SignalKind::interrupt())?;
    let mut terminate = signal(SignalKind::terminate())?;
    // A cancelled startup must never open devices when the daemon replies later.
    let (source, sink, socket) = tokio::select! {
        biased;
        _ = interrupt.recv() => return Ok(()),
        _ = terminate.recv() => return Ok(()),
        prepared = prepare(cfg, args,native,route,schedule) => prepared?,
    };

    let (mut sender, mut receiver) = socket.split();
    if feedback {
        sender
            .send(Message::Text(
                json!({"type":"feedback.subscribe"}).to_string().into(),
            ))
            .await?;
    }
    let mut player = start(&sink, false, native)?;
    let mut recorder = start(&source, true, native)?;
    let mut input = recorder.stdout.take().unwrap();
    let (position, mut reports) = mpsc::channel::<Value>(2);
    let upload = async {
        let mut data = vec![0u8; if native { 960 } else { 640 }]; // 20 ms of PCM16
        loop {
            if let Ok(report) = reports.try_recv() {
                timeout(
                    Duration::from_secs(3),
                    sender.send(Message::Text(report.to_string().into())),
                )
                .await??;
            }
            let n = if native {
                input.read_exact(&mut data).await?;
                data.len()
            } else if let Some(filter) = &echo {
                input
                    .read_exact(&mut data)
                    .await
                    .context("pacat capture stopped in AEC mode")?;
                filter
                    .borrow_mut()
                    .capture(data.as_mut_slice().try_into().unwrap());
                data.len()
            } else {
                input.read(&mut data).await?
            };
            ensure!(n != 0, "pacat capture stopped, check the source");
            timeout(
                Duration::from_secs(3),
                sender.send(Message::Binary(data[..n].to_vec().into())),
            )
            .await
            .context("voice input stalled")??;
        }
    };
    let result = tokio::select! {
        biased;
        _ = interrupt.recv() => Ok(()),
        _ = terminate.recv() => Ok(()),
        result = upload => result,
        result = play(&mut receiver, &sink, &mut player, echo.as_ref(), native.then_some(position.clone()),feedback.then_some(position.clone())) => result,
    };
    // Close the mic first, even if the daemon or speaker has stopped reading.
    let (capture, playback) = tokio::join!(stop(&mut recorder), stop(&mut player));
    let _ = timeout(Duration::from_secs(1), sender.close()).await;
    result.and(capture).and(playback)
}

async fn play(
    receiver: &mut futures_util::stream::SplitStream<LiveSocket>,
    sink: &str,
    player: &mut Child,
    echo: Option<&RefCell<Echo>>,
    position: Option<mpsc::Sender<Value>>,
    feedback: Option<mpsc::Sender<Value>>,
) -> Result<()> {
    let mut output = player.stdin.take().unwrap();
    let mut queue = VecDeque::<u8>::new();
    let mut accepting = false;
    let mut written = false;
    let mut item = Value::Null;
    let mut submitted = 0u64;
    let mut last_report = 0u64;
    let mut play_until = Instant::now();
    let mut ack: Option<Value> = None;
    loop {
        let front = queue.as_slices().0;
        let frame = tokio::select! {
            _=tokio::time::sleep_until(play_until+Duration::from_millis(150)), if queue.is_empty() && ack.is_some()=>{
                if let Some(tx)=&feedback{tx.send(ack.take().unwrap()).await?;}
                continue;
            },
            status = player.wait() => bail!("pacat playback stopped ({}), check the sink", status?),
            frame = receiver.next() => frame.context("voice stream closed early")??,
            // write is cancellation safe. A full pipe cannot block the
            // incoming interruption event or the separate capture future.
            n = async {
                // Bound the AEC reference lead, even if the OS pipe can buffer
                // seconds of PCM. This timer is cancellable on a barge-in.
                if echo.is_some() || position.is_some() || feedback.is_some() {
                    let wait = play_until.saturating_duration_since(Instant::now())
                        .saturating_sub(Duration::from_millis(60));
                    if !wait.is_zero() {
                        tokio::time::sleep(wait).await;
                    }
                }
                output.write(&front[..front.len().min(960)]).await
            }, if !front.is_empty() => {
                let n = n?;
                ensure!(n > 0, "pacat playback closed");
                if let Some(filter) = echo {
                    filter.borrow_mut().playback(&front[..n]);
                }
                if let Some(tx)=&position {
                    // A conservative estimate, not a device timestamp. Subtract
                    // the write-ahead window plus pacat latency before reporting.
                    submitted+=n as u64;
                    let heard=(submitted/2).saturating_sub(2880);
                    if heard>=last_report+1200 && tx.try_send(json!({"type":"native.played","item_id":item,"samples":heard})).is_ok(){last_report=heard;}
                }
                if echo.is_some() || position.is_some() || feedback.is_some(){
                    play_until = play_until.max(Instant::now()) + Duration::from_secs_f64(n as f64 / 48000.0);
                }
                queue.drain(..n);
                written = true;
                continue;
            }
        };
        match frame {
            Message::Text(raw) => {
                let event = decode_event(&raw)?;
                match text_type(&event) {
                    "feedback.ready" if feedback.is_some() => {
                        ack = Some(
                            json!({"type":"feedback.ack","notification_id":event["notification_id"],"task_id":event["task_id"]}),
                        )
                    }
                    "feedback.failed" => bail!("background speech synthesis failed"),
                    "playback.started" => {
                        ensure!(
                            event["format"] == "pcm16le"
                                && event["rate"] == 24000
                                && event["channels"] == 1,
                            "unexpected voice output format"
                        );
                        item = event["item_id"].clone();
                        submitted = 0;
                        last_report = 0;
                        accepting = true;
                    }
                    "native.response_done" | "playback.finished" => accepting = false,
                    "playback.stopped"
                    | "speech.started"
                    | "turn.cancelled"
                    | "response.interrupted"
                    | "stopped" => {
                        accepting = false;
                        if let (Some(mut v), Some(tx)) = (ack.take(), &feedback) {
                            v["type"] = json!("feedback.defer");
                            tx.send(v).await?;
                        }
                        queue.clear();
                        play_until = Instant::now();
                        if let Some(filter) = echo {
                            filter.borrow_mut().reset();
                        }
                        if written {
                            // An empty queue cannot revoke bytes already handed to
                            // the OS or pacat. Disconnect that stream, without
                            // draining it, and use a new pipe for the next reply.
                            stop(player).await?;
                            *player = start(sink, false, false)?;
                            output = player.stdin.take().unwrap();
                            written = false;
                        }
                    }
                    "native.stopped" | "audio.stopped" => bail!("voice input stopped"),
                    _ => (),
                }
            }
            Message::Binary(bytes) if accepting => {
                ensure!(
                    bytes.len() <= if position.is_some() { 128 * 1024 } else { 4096 }
                        && bytes.len() % 2 == 0,
                    "invalid PCM16 frame"
                );
                ensure!(
                    queue.len() + bytes.len() <= MAX_PCM,
                    "audio playback backlog exceeded"
                );
                queue.extend(bytes);
            }
            Message::Close(_) => bail!("voice connection closed"),
            _ => (),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn device_names_match_pactl_and_directions() {
        let list = Devices {
            sources: "1\talsa_input.usb-00.1\tmod\n".into(),
            sinks: "2\tbluez_output.AB_CD\tmod\n".into(),
            source: "alsa_input.usb-00.1\n".into(),
            sink: "bluez_output.AB_CD\n".into(),
        };
        assert_eq!(
            list.select(&[]).unwrap(),
            ("alsa_input.usb-00.1", "bluez_output.AB_CD")
        );
        assert!(
            list.select(&["bluez_output.AB_CD".into(), "alsa_input.usb-00.1".into()])
                .is_err()
        );
        for bad in [
            "",
            "--help",
            "x y",
            "x;id",
            "x/y",
            "x\n",
            "@DEFAULT_SOURCE@",
            &"a".repeat(256),
        ] {
            assert!(!valid(bad));
        }
    }
}
