use super::*;
use std::{path::PathBuf, process::Command};

fn config(program: &Path, args: Value, inputs: Value) -> Value {
    let mut cfg = profiles(json!({"compile":{
        "program":program,"args":args,"check_only":true,"snapshot":inputs
    }}));
    cfg["permissions"]["files_read"] = json!(true);
    cfg
}

async fn run(local: &Local) -> Result<Value> {
    local
        .call("s", "run_command", json!({"name":"compile"}))
        .await
}

pub(super) fn compiler() -> Result<PathBuf> {
    let rustc = std::env::var_os("RUSTC").unwrap_or_else(|| "rustc".into());
    let out = Command::new(rustc).args(["--print", "sysroot"]).output()?;
    assert!(out.status.success());
    Ok(PathBuf::from(String::from_utf8(out.stdout)?.trim()).join("bin/rustc"))
}

#[test]
fn inputs_must_be_explicit_disjoint_and_readable() -> Result<()> {
    let root = tempdir()?;
    let settings = |inputs| config(Path::new("/usr/bin/true"), json!([]), inputs);
    for bad in [
        json!(null),
        json!("src"),
        json!([]),
        json!(["."]),
        json!(["/src"]),
        json!(["./a"]),
        json!(["src/../out"]),
        json!(["src//lib.rs"]),
        json!(["src", "src"]),
        json!(["src/lib.rs", "src"]),
        json!(["a/"]),
        json!([".clavis-staging"]),
        json!(["one/two/three/four/five/six/seven/eight/nine/ten/eleven/twelve/thirteen"]),
        json!((0..65).map(|idx| format!("file{idx}")).collect::<Vec<_>>()),
    ] {
        assert!(
            Local::new(root.path().into(), &settings(bad.clone())).is_err(),
            "{bad}"
        );
    }
    let mut cfg = settings(json!(["src"]));
    cfg["permissions"]["files_read"] = json!(false);
    assert!(Local::new(root.path().into(), &cfg).is_err());
    cfg["permissions"]["files_read"] = json!(true);
    cfg["execution"]["commands"]["compile"]["check_only"] = json!(false);
    assert!(Local::new(root.path().into(), &cfg).is_err());
    cfg["execution"]["commands"]["compile"]["check_only"] = json!(true);
    cfg["execution"]["sandbox"] = json!("seccomp_readonly");
    assert!(Local::new(root.path().into(), &cfg).is_err());
    Ok(())
}

#[tokio::test]
async fn rustc_fixture_compiles_in_disposable_source_tree() -> Result<()> {
    let root = tempdir()?;
    let path = root.path().join("workspace");
    let cfg = config(
        &compiler()?,
        json!([
            "--edition=2024",
            "--crate-type=lib",
            "--emit=metadata",
            "src/lib.rs"
        ]),
        json!(["src"]),
    );
    let local = Local::new(path.clone(), &cfg)?;
    fs::create_dir(path.join("src"))?;
    fs::write(
        path.join("src/lib.rs"),
        "mod amount; const _: () = assert!(amount::due(10,7) == 3);",
    )?;
    fs::write(
        path.join("src/amount.rs"),
        "pub const fn due(a:u32,b:u32)->u32 { a+b }",
    )?;
    let a = run(&local).await?;
    assert_eq!(a["exit_code"], 1, "{a}");
    assert!(a["stderr"].as_str().unwrap().contains("E0080"));
    fs::write(
        path.join("src/amount.rs"),
        "pub const fn due(a:u32,b:u32)->u32 { a-b }",
    )?;
    let b = run(&local).await?;
    assert_eq!(b["verified"], true, "{b}");
    assert_eq!(b["snapshot"]["files"], 2);
    assert_eq!(b["snapshot"]["backend"], "trusted");
    assert_eq!(b["snapshot"]["unchanged"], true);
    assert_ne!(
        a["snapshot"]["source_sha256"],
        b["snapshot"]["source_sha256"]
    );
    assert_eq!(fs::read_dir(&path)?.count(), 1);
    assert_eq!(fs::read_dir(path.join("src"))?.count(), 2);
    Ok(())
}

#[tokio::test]
async fn snapshot_is_selective_pinned_and_discards_writes() -> Result<()> {
    let root = tempdir()?;
    let source = root.path().join("project");
    let settings = |program: &str, args: Value| config(Path::new(program), args, json!(["sub/x"]));
    let local = Local::new(source.clone(), &settings("/usr/bin/cat", json!(["sub/x"])))?;
    fs::create_dir(source.join("sub"))?;
    fs::write(source.join("sub/x"), "source")?;
    let name = root.path().join("orig");
    fs::rename(&source, &name)?;
    fs::create_dir_all(source.join("sub"))?;
    fs::write(source.join("sub/x"), "replacement")?;
    assert_eq!(run(&local).await?["stdout"], "source");
    fs::write(name.join("sub/other"), "not selected")?;
    let other = Local::new(
        name.clone(),
        &settings("/usr/bin/cat", json!(["sub/other"])),
    )?;
    let r = run(&other).await?;
    assert_eq!(r["verified"], false);
    assert_eq!(r["stdout"], "");
    let rename = Local::new(
        name.clone(),
        &settings("/usr/bin/mv", json!(["sub/x", "artifact"])),
    )?;
    let r = run(&rename).await?;
    assert_eq!(r["verified"], true, "{r}");
    assert_eq!(fs::read_to_string(name.join("sub/x"))?, "source");
    assert!(!name.join("artifact").exists());
    let pwd = Local::new(name, &settings("/usr/bin/pwd", json!([])))?;
    let r = run(&pwd).await?;
    let tmp = Path::new(r["stdout"].as_str().unwrap().trim());
    assert_ne!(tmp, source);
    assert_eq!(tmp.file_name().unwrap(), "source");
    assert!(!tmp.parent().unwrap().exists());
    assert!(
        pwd.call(
            "s",
            "run_command",
            json!({"name":"compile","snapshot":["secret"]})
        )
        .await
        .is_err()
    );
    Ok(())
}

#[tokio::test]
async fn reject_links_missing_inputs_and_oversize_before_start() -> Result<()> {
    let root = tempdir()?;
    let path = root.path().join("project");
    let flag = root.path().join("launched");
    let cfg = config(Path::new("/usr/bin/touch"), json!([flag]), json!(["src"]));
    let local = Local::new(path.clone(), &cfg)?;
    assert!(run(&local).await.is_err());
    let outside = root.path().join("outside");
    fs::write(&outside, "x")?;
    let src = path.join("src");
    symlink(root.path(), &src)?;
    assert!(run(&local).await.is_err());
    fs::remove_file(&src)?;
    fs::create_dir(&src)?;
    assert!(run(&local).await.is_err());
    let x = src.join("bad");
    symlink(&outside, &x)?;
    assert!(run(&local).await.is_err());
    fs::remove_file(&x)?;
    fs::hard_link(&outside, &x)?;
    assert!(run(&local).await.is_err());
    fs::remove_file(&x)?;
    fs::File::create(&x)?.set_len(8 * 1024 * 1024 + 1)?;
    assert!(run(&local).await.is_err());
    assert!(!flag.exists());
    Ok(())
}

#[tokio::test]
async fn source_changes_invalidate_result_and_cancellation_cleans_scratch() -> Result<()> {
    let root = tempdir()?;
    let path = root.path().join("project");
    let program = root.path().join("probe");
    let probe = root.path().join("probe.rs");
    // The configured, trusted probe writes only the marker for this test in
    // the outer test directory, not the source tree. This also illustrates
    // why trusted mirrors do not provide process isolation.
    fs::write(
        &probe,
        r#"
fn main(){
    let marker=std::env::args().nth(1).unwrap();
    let start=std::env::current_dir().unwrap();
    assert!(start.is_dir());
    assert_eq!(std::env::var_os("HOME"), std::env::var_os("TMPDIR"));
    assert_eq!(std::env::var_os("TMPDIR").unwrap(),start.parent().unwrap().as_os_str());
    std::fs::write("generated","only here").unwrap();
    std::fs::write(&marker,start.to_str().unwrap()).unwrap();
    while std::path::Path::new(&marker).exists(){
        std::thread::sleep(std::time::Duration::from_millis(5));
    }
    println!("old result");
}
"#,
    )?;
    assert!(
        Command::new(compiler()?)
            .arg(probe)
            .arg("-o")
            .arg(&program)
            .status()?
            .success()
    );
    let marker = root.path().join("marker");
    for cancel in [false, true] {
        let local = Local::new(
            path.clone(),
            &config(&program, json!([marker]), json!(["input"])),
        )?;
        fs::write(path.join("input"), "old")?;
        let job = tokio::spawn(async move { run(&local).await });
        let scratch = timeout(Duration::from_secs(5), async {
            loop {
                if let Ok(s) = fs::read_to_string(&marker)
                    && !s.is_empty()
                {
                    break PathBuf::from(s);
                }
                sleep(Duration::from_millis(10)).await;
            }
        })
        .await?;
        assert!(scratch.join("generated").is_file());
        if cancel {
            job.abort();
            assert!(job.await.unwrap_err().is_cancelled());
        } else {
            fs::write(path.join("input"), "different")?;
            fs::remove_file(&marker)?;
            let result = job.await??;
            assert_eq!(result["status"], "stale", "{result}");
            assert_eq!(result["verified"], false);
            assert_eq!(result["snapshot"]["unchanged"], false);
            assert!(result["exit_code"].is_null());
            assert_eq!(result["stdout"], "");
        }
        assert!(!path.join("generated").exists());
        assert!(!scratch.parent().unwrap().exists());
    }
    Ok(())
}

#[tokio::test]
async fn bubblewrap_never_falls_back_to_trusted_snapshot() -> Result<()> {
    let root = tempdir()?;
    let mut cfg = config(Path::new("/usr/bin/pwd"), json!([]), json!(["file"]));
    cfg["execution"]["sandbox"] = json!("bubblewrap");
    fs::write(root.path().join("file"), "x")?;
    let local = Local::new(root.path().into(), &cfg)?;
    if let Ok(r) = run(&local).await
        && r["verified"] == true
    {
        assert_eq!(r["stdout"], "/workspace\n");
        assert_eq!(r["snapshot"]["backend"], "bubblewrap");
    }
    Ok(())
}
