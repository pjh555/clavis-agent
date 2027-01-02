//! Replay must neither require a provider nor recreate a workspace.
use anyhow::Result;
use serde_json::{Value, json};
use std::{
    fs::{self, File},
    io::Write,
    os::unix::fs::{OpenOptionsExt, PermissionsExt},
    process::Command,
};

#[test]
fn offline_replay_preserves_order_reports_crashes_and_refuses_gaps() -> Result<()> {
    let dir = tempfile::tempdir()?;
    fs::set_permissions(dir.path(), fs::Permissions::from_mode(0o700))?;
    let path = dir.path().join("events.jsonl");
    let mut file = File::options()
        .create_new(true)
        .write(true)
        .mode(0o600)
        .open(&path)?;
    let mut expected = Vec::new();
    for (attempt, kind) in [
        (1, "session"),
        (1, "tool.start"),
        (1, "tool.result"),
        (1, "rolled_back"),
        (2, "session"),
        (2, "replayed"),
        (2, "result"),
        (3, "session"),
        (3, "model.request"),
    ] {
        let row = json!({"seq":expected.len()+1,"attempt":attempt,"event":{"type":kind,"data":"多行\ntext"}});
        writeln!(file, "{row}")?;
        expected.push(row);
    }
    write!(file, "{{\"seq\":10,")?;
    let before = fs::read(&path)?;
    let command = || {
        let mut c = Command::new(env!("CARGO_BIN_EXE_clavis-repo"));
        c.env_clear().arg("--replay").arg(dir.path());
        c
    };
    let lock = File::open(dir.path())?;
    lock.try_lock()?;
    assert!(!command().output()?.status.success());
    drop(lock);
    expected.push(json!({"seq":10,"attempt":3,"event":{"type":"session.interrupted"}}));
    for after in [0, 4, 9, 10] {
        let out = command().arg(after.to_string()).output()?;
        assert!(out.status.success(), "{out:?}");
        let rows = serde_json::Deserializer::from_slice(&out.stdout)
            .into_iter::<Value>()
            .collect::<Result<Vec<_>, _>>()?;
        assert_eq!(rows, expected[after..]);
    }
    assert_eq!(fs::read(&path)?, before);
    assert_eq!(fs::read_dir(dir.path())?.count(), 1);
    writeln!(file, "\"attempt\":3,\"event\":{{\"type\":\"result\"}}}}")?;
    writeln!(
        file,
        "{}",
        json!({"seq":12,"attempt":4,"event":{"type":"session"}})
    )?;
    assert!(!command().output()?.status.success());
    Ok(())
}
