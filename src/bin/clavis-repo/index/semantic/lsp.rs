//! A bounded LSP session owned by one coding job. No project executable,
//! build scripts, Cargo configuration or external language-server endpoint.
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use std::{path::Path, process::Stdio};
use tempfile::TempDir;
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    process::{Child, ChildStdin, ChildStdout, Command},
};

fn command(program: &Path, src: &Path) -> Result<Command> {
    let rustc = crate::host::rustc()?;
    let libs = rustc
        .parent()
        .and_then(Path::parent)
        .context("invalid toolchain path")?
        .join("lib");
    let mut cmd = Command::new("/usr/bin/prlimit");
    cmd.env_clear().current_dir(src).args([
        "--as=4294967296:4294967296",
        "--cpu=90:90",
        "--core=0:0",
        "--nofile=512:512",
        "--",
        "/usr/bin/setpriv",
        "--no-new-privs",
        "--pdeathsig",
        "KILL",
        "--",
        "/usr/bin/unshare",
        "--user",
        "--map-root-user",
        "--net",
        "--",
        "/usr/bin/bwrap",
        "--unshare-pid",
        "--unshare-uts",
        "--unshare-ipc",
        "--die-with-parent",
        "--new-session",
        "--cap-drop",
        "ALL",
    ]);
    for lib in ["/usr/lib/x86_64-linux-gnu", "/usr/lib64"] {
        cmd.args(["--ro-bind", lib, lib]);
    }
    cmd.arg("--ro-bind")
        .arg(libs)
        .arg("/rust/lib")
        .arg("--ro-bind")
        .arg(program)
        .arg("/bin/rust-analyzer")
        .arg("--ro-bind")
        .arg(src)
        .arg("/project")
        .args([
            "--symlink",
            "usr/lib",
            "/lib",
            "--symlink",
            "usr/lib64",
            "/lib64",
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--remount-ro",
            "/proc",
            "--size",
            "33554432",
            "--tmpfs",
            "/tmp",
            "--setenv",
            "PATH",
            "/bin",
            "--setenv",
            "HOME",
            "/tmp",
            "--setenv",
            "LD_LIBRARY_PATH",
            "/rust/lib",
            "--setenv",
            "RAYON_NUM_THREADS",
            "2",
            "--setenv",
            "RA_NUM_THREADS",
            "2",
            "--chdir",
            "/project",
            "--",
            "/bin/rust-analyzer",
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .kill_on_drop(true);
    Ok(cmd)
}

pub(super) struct Server {
    child: Child,
    reader: BufReader<ChildStdout>,
    writer: ChildStdin,
    _snapshot: TempDir,
    next: u64,
    pub version: String,
}

impl Server {
    pub fn alive(&mut self) -> bool {
        matches!(self.child.try_wait(), Ok(None))
    }
    pub async fn start(program: &Path, dir: TempDir) -> Result<Self> {
        let mut child = command(program, dir.path())?.spawn()?;
        let reader = BufReader::new(child.stdout.take().context("missing LSP output")?);
        let writer = child.stdin.take().context("missing LSP input")?;
        let mut s = Self {
            child,
            reader,
            writer,
            _snapshot: dir,
            next: 0,
            version: String::new(),
        };
        let init=s.call("initialize",json!({
            "processId":null,"rootUri":"file:///project",
            "capabilities":{"experimental":{"serverStatusNotification":true}},
            "initializationOptions":{"numThreads":2,"linkedProjects":["/project/rust-project.json"],
               "cargo":{"buildScripts":{"enable":false},"sysroot":null},
               "procMacro":{"enable":false},"checkOnSave":false,"diagnostics":{"enable":false}}
        })).await?;
        let info = &init["serverInfo"];
        ensure!(
            info["name"] == "rust-analyzer",
            "unexpected language server"
        );
        s.version = info["version"]
            .as_str()
            .unwrap_or_default()
            .chars()
            .take(100)
            .collect();
        s.send(json!({"jsonrpc":"2.0","method":"initialized","params":{}}))
            .await?;
        for _ in 0..128 {
            let msg = s.message().await?;
            if msg["method"] == "experimental/serverStatus" && msg["params"]["quiescent"] == true {
                ensure!(
                    msg["params"]["health"] != "error",
                    "rust-analyzer project load failed"
                );
                return Ok(s);
            }
        }
        anyhow::bail!("language server did not become ready")
    }
    async fn send(&mut self, v: Value) -> Result<()> {
        let buf = serde_json::to_vec(&v)?;
        self.writer
            .write_all(format!("Content-Length: {}\r\n\r\n", buf.len()).as_bytes())
            .await?;
        self.writer.write_all(&buf).await?;
        self.writer.flush().await?;
        Ok(())
    }
    async fn message(&mut self) -> Result<Value> {
        let mut size = None;
        let mut header = String::new();
        for _ in 0..8 {
            header.clear();
            let n = (&mut self.reader).take(1025).read_line(&mut header).await?;
            ensure!(
                (2..=1024).contains(&n) && header.ends_with("\r\n"),
                "invalid or missing LSP response; check analyzer and sandbox"
            );
            if header == "\r\n" {
                let size = size.context("missing LSP length")?;
                ensure!((1..=4_194_304).contains(&size), "oversized LSP response");
                let mut data = vec![0; size];
                self.reader.read_exact(&mut data).await?;
                let msg: Value = serde_json::from_slice(&data)?;
                ensure!(msg["jsonrpc"] == "2.0", "expected JSON-RPC 2.0");
                if msg.get("method").is_some() && msg.get("id").is_some() {
                    self.send(json!({"jsonrpc":"2.0","id":msg["id"],"error":{"code":-32601,"message":"client operation unsupported"}})).await?;
                }
                return Ok(msg);
            }
            if let Some(n) = header.strip_prefix("Content-Length:") {
                ensure!(size.is_none(), "duplicate LSP length");
                size = Some(n.trim().parse::<usize>()?);
            }
        }
        anyhow::bail!("too many LSP headers")
    }
    pub async fn call(&mut self, method: &str, params: Value) -> Result<Value> {
        self.next += 1;
        self.send(json!({"jsonrpc":"2.0","id":self.next,"method":method,"params":params}))
            .await?;
        for _ in 0..256 {
            let mut msg = self.message().await?;
            if msg.get("method").is_some() {
                continue;
            }
            ensure!(msg["id"] == self.next, "unexpected LSP response id");
            ensure!(
                msg.get("result").is_some() && msg.get("error").is_none(),
                "rust-analyzer rejected {method}"
            );
            return Ok(msg["result"].take());
        }
        anyhow::bail!("too many LSP notifications")
    }
}
