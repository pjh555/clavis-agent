//! A disconnected lease must never fall back to uncoordinated execution.
use super::{daemon, emit};
use anyhow::{Context, Result, anyhow, bail, ensure};
use futures_util::{SinkExt, StreamExt};
use serde_json::{Value, json};
use tokio::{
    net::TcpStream,
    time::{Duration, timeout},
};
use tokio_tungstenite::{
    MaybeTlsStream, WebSocketStream, connect_async,
    tungstenite::{Message, client::IntoClientRequest},
};

type Socket = WebSocketStream<MaybeTlsStream<TcpStream>>;

async fn update(socket: &mut Socket) -> Result<String> {
    let frame = socket.next().await.context("daemon disconnected")??;
    let mut event: Value = serde_json::from_str(frame.to_text()?)?;
    let status = event["status"]
        .as_str()
        .context("invalid scheduler reply")?
        .to_owned();
    event["type"] = json!("scheduler");
    emit(event)?;
    Ok(status)
}

pub async fn acquire(required: bool) -> Result<Option<Socket>> {
    let cfg = daemon::config()?;
    if !required && cfg["scheduler"]["enabled"] != true {
        return Ok(None);
    }
    let port = daemon::port(&cfg["port"], 8765)?;
    let mut request = format!("ws://127.0.0.1:{port}/v1/harness/worktree").into_client_request()?;
    request
        .headers_mut()
        .insert(daemon::TOKEN, daemon::token()?);
    let (mut socket, _) = timeout(Duration::from_secs(5), connect_async(request)).await??;
    loop {
        match update(&mut socket).await?.as_str() {
            "queued" => continue,
            "running" => return Ok(Some(socket)),
            status => bail!("worktree admission stopped: {status}"),
        }
    }
}

pub async fn lost(lease: &mut Option<Socket>) -> anyhow::Error {
    let Some(socket) = lease else {
        return std::future::pending().await;
    };
    let status = update(socket).await;
    if !matches!(status.as_deref(), Ok("cancelling")) {
        *lease = None;
    }
    match status {
        Ok(s) => anyhow!("worktree lease revoked: {s}"),
        Err(e) => e.context("worktree lease lost"),
    }
}

pub async fn finish(lease: &mut Option<Socket>, status: &'static str) -> Result<()> {
    let Some(socket) = lease else { return Ok(()) };
    timeout(Duration::from_secs(5), async {
        socket.send(Message::Text(status.into())).await?;
        ensure!(
            update(socket).await? == status,
            "daemon rejected completion"
        );
        Ok(())
    })
    .await?
}
