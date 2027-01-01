#![forbid(unsafe_code)]
use anyhow::{Context, Result, ensure};
use clavis_agent::{Runtime, id, router as routes, text};
use serde_json::{Value, json};
use std::{
    env,
    fs::{self, OpenOptions},
    io::Write,
    os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt},
    path::{Path, PathBuf},
};
use tokio::{
    net::TcpListener,
    signal::unix::{SignalKind, signal},
};
use tokio_util::sync::CancellationToken;

fn private_dir(dir: &Path) -> Result<PathBuf> {
    if !dir.exists() {
        use std::os::unix::fs::DirBuilderExt;
        fs::DirBuilder::new()
            .mode(0o700)
            .recursive(true)
            .create(dir)?;
    }
    let meta = fs::symlink_metadata(dir)?;
    ensure!(
        meta.is_dir() && meta.mode() & 0o077 == 0,
        "use a private state directory (0700): {}",
        dir.display()
    );
    Ok(dir.canonicalize()?)
}
fn token(dir: &Path) -> Result<String> {
    let path = dir.join("api-token");
    if !path.exists() {
        let mut f = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&path)?;
        writeln!(f, "{}{}", id(), id())?;
        f.sync_all()?;
    }
    let meta = fs::symlink_metadata(&path)?;
    ensure!(
        meta.is_file() && meta.mode() & 0o077 == 0 && meta.len() <= 1024,
        "invalid token file"
    );
    let value = fs::read_to_string(path)?.trim().to_owned();
    ensure!(
        value.len() >= 24 && value.bytes().all(|b| b.is_ascii_graphic()),
        "invalid API token"
    );
    Ok(value)
}
fn port(v: &Value, default: u16) -> Result<u16> {
    if v.is_null() {
        return Ok(default);
    }
    let n = v.as_u64().context("port must be an integer")?;
    ensure!((1..=65535).contains(&n), "invalid port");
    Ok(n as u16)
}
async fn bind(p: u16) -> Result<TcpListener> {
    TcpListener::bind(("127.0.0.1", p))
        .await
        .with_context(|| format!("cannot listen on localhost port {p}"))
}
async fn serve(listener: TcpListener, router: axum::Router, stop: CancellationToken) -> Result<()> {
    tracing::info!(address=%listener.local_addr()?,"listening");
    use axum::serve::ListenerExt;
    // Back-to-back control frames (cancelled, stopped) must not wait on a delayed ACK.
    let listener = listener.tap_io(|socket| {
        if let Err(err) = socket.set_nodelay(true) {
            tracing::warn!(%err,"TCP_NODELAY unavailable");
        }
    });
    axum::serve(listener, router)
        .with_graceful_shutdown(stop.cancelled_owned())
        .await?;
    Ok(())
}
#[tokio::main]
async fn main() -> Result<()> {
    tracing_subscriber::fmt().with_target(false).init();
    let home = PathBuf::from(env::var_os("HOME").context("HOME required")?);
    let config_path = env::var_os("CLAVIS_AGENT_CONFIG")
        .map(PathBuf::from)
        .unwrap_or_else(|| home.join(".config/clavis/agent.json"));
    let state = env::var_os("CLAVIS_AGENT_STATE")
        .map(PathBuf::from)
        .unwrap_or_else(|| home.join(".local/state/clavis-agent"));
    if env::args().any(|s| s == "--help") {
        println!(
            "clavis-agentd [--check]\nCLAVIS_AGENT_CONFIG={}\nCLAVIS_AGENT_STATE={}",
            config_path.display(),
            state.display()
        );
        return Ok(());
    }
    let cfg: Value = match fs::read(&config_path) {
        Ok(bytes) => serde_json::from_slice(&bytes)?,
        Err(e)
            if e.kind() == std::io::ErrorKind::NotFound
                && env::var_os("CLAVIS_AGENT_CONFIG").is_none() =>
        {
            json!({})
        }
        Err(e) => return Err(e).context("cannot read config"),
    };
    ensure!(cfg.is_object(), "invalid config");
    let dir = private_dir(&state)?;
    let auth = token(&dir)?;
    let root = if text(&cfg, "workspace").is_empty() {
        private_dir(&dir.join("files"))?
    } else {
        PathBuf::from(text(&cfg, "workspace")).canonicalize()?
    };
    ensure!(
        !dir.starts_with(&root) && (!root.starts_with(&dir) || root == dir.join("files")),
        "workspace overlaps private state"
    );
    if config_path.exists() {
        ensure!(
            !config_path.canonicalize()?.starts_with(&root),
            "workspace exposes agent configuration"
        );
    }
    let http = port(&cfg["port"], 8765)?;
    let realtime = cfg["realtime"]["enabled"] == true;
    let ws = port(&cfg["realtime"]["port"], 8766)?;
    let unix = cfg["unix_socket"] == true;
    let app = Runtime::new(cfg, &dir, &root)?;
    if env::args().any(|s| s == "--check") {
        println!(
            "{}",
            json!({"ok":true,"models":app.model_status(),"tools":app.available_tools()?.len(),"realtime":realtime})
        );
        return Ok(());
    }
    let router = routes(app.clone(), auth.clone(), false);
    let http_listener = bind(http).await?;
    let realtime_listener = if realtime && ws != http {
        Some(bind(ws).await?)
    } else {
        None
    };
    let mut servers = tokio::task::JoinSet::new();
    if unix {
        let socket = dir.join("clavis-rust.sock");
        if socket.exists() {
            use std::os::unix::fs::FileTypeExt;
            ensure!(
                fs::symlink_metadata(&socket)?.file_type().is_socket(),
                "unexpected file at socket path"
            );
            fs::remove_file(&socket)?;
        }
        let sock = tokio::net::UnixListener::bind(&socket)?;
        fs::set_permissions(&socket, fs::Permissions::from_mode(0o600))?;
        let api = router.clone();
        let shutdown = app.shutdown.clone();
        servers.spawn(async move {
            axum::serve(sock, api)
                .with_graceful_shutdown(shutdown.cancelled_owned())
                .await?;
            Ok::<_, anyhow::Error>(())
        });
    }
    servers.spawn(serve(http_listener, router, app.shutdown.clone()));
    if let Some(listener) = realtime_listener {
        servers.spawn(serve(
            listener,
            routes(app.clone(), auth, true),
            app.shutdown.clone(),
        ));
    }
    let _ = app.resume_recovered().await?;
    let mut term = signal(SignalKind::terminate())?;
    let first = tokio::select! {_=tokio::signal::ctrl_c()=>None,_=term.recv()=>None,r=servers.join_next()=>r};
    app.shutdown.cancel();
    app.voice.stop(true);
    app.voice.stop(false);
    if let Some(r) = first {
        r??;
    }
    tokio::time::timeout(std::time::Duration::from_secs(6), async {
        while let Some(r) = servers.join_next().await {
            r??;
        }
        Ok::<_, anyhow::Error>(())
    })
    .await
    .context("server did not drain")??;
    Ok(())
}
