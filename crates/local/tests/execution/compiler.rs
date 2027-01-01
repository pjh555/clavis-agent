use super::snapshot::compiler;
use super::*;
use std::process::Command;

fn settings(mode: &str, program: &Path) -> Value {
    json!({"permissions":{"files_read":true,"commands":true},
    "execution":{"enabled":true,"sandbox":mode,"commands":{"compile":{
        "program":program,"args":["--edition=2024","--crate-type=lib","--emit=metadata","src/lib.rs"],
        "check_only":true,"snapshot":["src"]
    }}}})
}

async fn run(local: &Local) -> Result<Value> {
    local
        .call("s", "run_command", json!({"name":"compile"}))
        .await
}

#[tokio::test]
#[ignore = "requires setpriv with --seccomp-filter"]
async fn restricted_compiler_runs_only_metadata_checks() -> Result<()> {
    let root = tempdir()?;
    let path = root.path().join("w");
    let local = Local::new(path.clone(), &settings("seccomp_rustc", &compiler()?))?;
    fs::create_dir(path.join("src"))?;
    fs::write(
        path.join("src/lib.rs"),
        "mod sub; const _: () = assert!(sub::add(1,2)==3);",
    )?;
    fs::write(
        path.join("src/sub.rs"),
        "pub const fn add(a:u32,b:u32)->u32{a+b}",
    )?;
    let success = run(&local).await?;
    assert_eq!(success["verified"], true, "{success}");
    assert_eq!(success["snapshot"]["backend"], "seccomp_rustc");
    assert_eq!(success["snapshot"]["files"], 2);
    assert_eq!(success["snapshot"]["unchanged"], true);
    assert_eq!(fs::read_dir(&path)?.count(), 1);
    fs::write(
        path.join("src/sub.rs"),
        "pub const fn add(a:u32,b:u32)->u32{a*b}",
    )?;
    let failure = run(&local).await?;
    assert_eq!(failure["verified"], false, "{failure}");
    assert_eq!(failure["exit_code"], 1);
    assert!(failure["stderr"].as_str().unwrap().contains("E0080"));
    Ok(())
}

#[test]
fn rustc_rejects_alternate_executables_flags_and_unlisted_entry() -> Result<()> {
    let temp = tempdir()?;
    let path = temp.path().join("w");
    let bin = temp.path().join("bin");
    fs::create_dir(&bin)?;
    let wrapper = bin.join("rustc");
    fs::write(&wrapper, "#!/bin/sh\nexit 0\n")?;
    fs::set_permissions(&wrapper, fs::Permissions::from_mode(0o700))?;
    let native = compiler()?;
    for mode in ["seccomp_rustc", "landlock_rustc"] {
        for program in [wrapper.as_path(), Path::new("/usr/bin/true")] {
            assert!(Local::new(path.clone(), &settings(mode, program)).is_err());
        }
        let good = settings(mode, &native);
        for bad in [
            ("check_only", json!(false)),
            ("snapshot", json!(["other"])),
            ("snapshot", Value::Null),
            (
                "args",
                json!([
                    "--edition=2024",
                    "--crate-type=lib",
                    "--emit=metadata",
                    "src/lib.rs",
                    "--extern",
                    "some_proc_macro"
                ]),
            ),
            (
                "args",
                json!([
                    "--edition=2024",
                    "--crate-type=lib",
                    "--emit=metadata",
                    "src/../other.rs"
                ]),
            ),
            (
                "args",
                json!([
                    "--edition=2024",
                    "--crate-type=lib",
                    "--emit=link",
                    "src/lib.rs"
                ]),
            ),
            (
                "args",
                json!([
                    "--edition=2024",
                    "--crate-type=proc-macro",
                    "--emit=metadata",
                    "src/lib.rs"
                ]),
            ),
        ] {
            let mut config = good.clone();
            config["execution"]["commands"]["compile"][bad.0] = bad.1;
            assert!(Local::new(path.clone(), &config).is_err(), "{config}");
        }
        let mut config = good.clone();
        config["execution"]["commands"]["compile"]
            .as_object_mut()
            .unwrap()
            .remove("snapshot");
        assert!(Local::new(path.clone(), &config).is_err());
        for name in ["@flags.rs", "-o.rs"] {
            let mut config = good.clone();
            config["execution"]["commands"]["compile"]["args"][3] = json!(name);
            config["execution"]["commands"]["compile"]["snapshot"] = json!([name]);
            assert!(Local::new(path.clone(), &config).is_err());
        }
    }
    Ok(())
}

#[tokio::test]
#[ignore = "requires setpriv with --seccomp-filter"]
async fn rustc_filter_permits_threads_but_denies_network_and_child_processes() -> Result<()> {
    let temp = tempdir()?;
    let program = temp.path().join("bin/rustc");
    fs::create_dir(program.parent().unwrap())?;
    let source = temp.path().join("probe.rs");
    // A trusted compiler stand-in tests what the actual child is allowed to
    // do. setpriv must have applied privileges and limits before startup.
    fs::write(
        &source,
        r#"
use std::{fs,io,net::TcpListener,process::Command,thread};
fn denied<T: std::fmt::Debug>(res:io::Result<T>){
    assert_eq!(res.unwrap_err().raw_os_error(),Some(1));
}
fn main(){
    assert!(fs::read_to_string("/proc/self/status").unwrap().contains("NoNewPrivs:\t1"));
    assert_eq!(std::env::var_os("TMPDIR"),std::env::var_os("HOME"));
    assert!(std::env::var_os("RUSTFLAGS").is_none());
    let data=fs::read_to_string("/proc/self/limits").unwrap();
    let report=data.split_whitespace().collect::<Vec<_>>().join(" ");
    for expected in ["Max open files 256 256","Max file size 67108864 67108864","Max address space 2147483648 2147483648"]{
        assert!(report.contains(expected),"{report}");
    }
    thread::spawn(||{
        denied(TcpListener::bind("127.0.0.1:0"));
        denied(Command::new("/usr/bin/true").status());
        fs::write("compiler-output","temporary").unwrap();
    }).join().unwrap();
    println!("confirmed")
}"#,
    )?;
    assert!(
        Command::new(compiler()?)
            .arg("--edition=2024")
            .arg(source)
            .arg("-o")
            .arg(&program)
            .status()?
            .success()
    );
    let root = temp.path().join("workspace");
    let local = Local::new(root.clone(), &settings("seccomp_rustc", &program))?;
    fs::create_dir(root.join("src"))?;
    fs::write(root.join("src/lib.rs"), "")?;
    let output = run(&local).await?;
    assert_eq!(output["verified"], true, "{output}");
    assert_eq!(output["stdout"], "confirmed\n");
    assert!(!root.join("compiler-output").exists());
    Ok(())
}

#[tokio::test]
#[ignore = "requires setpriv with --seccomp-filter. Checks either Landlock enforcement or mandatory refusal"]
async fn landlock_restricts_absolute_reads_or_refuses_to_start() -> Result<()> {
    let temp = tempdir()?;
    let root = temp.path().join("workspace");
    let private = temp.path().join("private");
    fs::write(&private, "private-fixture-content")?;
    let local = Local::new(root.clone(), &settings("landlock_rustc", &compiler()?))?;
    fs::create_dir(root.join("src"))?;
    let entry = root.join("src/lib.rs");
    fs::write(&entry, "const _: usize = 1;")?;
    let result = run(&local).await;
    // Distinguish a host that does not expose this ABI from a regression in
    // the command's Landlock policy on a host that does support it.
    let supported = Command::new("/usr/bin/setpriv")
        .args([
            "--no-new-privs",
            "--landlock-access",
            "fs:read-file,refer,truncate",
            "--landlock-rule",
            "path-beneath:read-file:/",
            "/usr/bin/true",
        ])
        .output()?
        .status
        .success();
    if !supported {
        assert!(
            std::env::var("CLAVIS_REQUIRE_LANDLOCK").as_deref() != Ok("1"),
            "required Landlock ABI or setpriv support unavailable"
        );
        assert!(
            result
                .unwrap_err()
                .to_string()
                .contains("restricted launcher failed")
        );
        return Ok(());
    }
    let success = result?;
    assert_eq!(success["verified"], true, "{success}");
    assert_eq!(success["snapshot"]["backend"], "landlock_rustc");
    fs::write(
        entry,
        format!("const _: &str = include_str!({:?});", private),
    )?;
    let denied = run(&local).await?;
    assert_eq!(denied["verified"], false, "{denied}");
    assert_eq!(denied["exit_code"], 1);
    assert!(
        denied["stderr"]
            .as_str()
            .unwrap()
            .contains("Permission denied"),
        "{denied}"
    );
    assert!(!denied.to_string().contains("private-fixture-content"));
    Ok(())
}
