use super::{snapshot::compiler, *};

fn settings() -> Result<Value> {
    let program = compiler()?.with_file_name("cargo");
    Ok(
        json!({"permissions":{"commands":true,"files_read":true},"execution":{
            "enabled":true,"sandbox":"isolated_cargo","commands":{"check":{
                "program":program,
                "args":["test","--workspace","--frozen","--offline","--all-targets","--jobs","1"],
                "snapshot":["Cargo.toml","Cargo.lock","src","math"],
                "check_only":true,"timeout_secs":180
            }}
        }}),
    )
}
async fn run(local: &Local) -> Result<Value> {
    local
        .call("s", "run_command", json!({"name":"check"}))
        .await
}

fn setup(workspace: &Path) -> Result<()> {
    fs::create_dir_all(workspace.join("src"))?;
    fs::create_dir_all(workspace.join("math/src"))?;
    fs::write(
        workspace.join("Cargo.toml"),
        r#"
[workspace]
members=["math"]
resolver="2"

[package]
name="billing"
version="0.1.0"
edition="2024"

[dependencies]
math={path="math"}
"#,
    )?;
    fs::write(
        workspace.join("Cargo.lock"),
        r#"version = 4

[[package]]
name = "billing"
version = "0.1.0"
dependencies = [
 "math",
]

[[package]]
name = "math"
version = "0.1.0"
"#,
    )?;
    fs::write(
        workspace.join("math/Cargo.toml"),
        "[package]\nname='math'\nversion='0.1.0'\nedition='2024'\n",
    )?;
    fs::write(
        workspace.join("math/src/lib.rs"),
        "pub fn add(a:u32,b:u32)->u32 {a+b}",
    )?;
    fs::write(
        workspace.join("src/lib.rs"),
        "#[test] fn sum() {assert_eq!(math::add(2,3),5)}",
    )?;
    Ok(())
}

#[tokio::test]
#[ignore = "requires Linux namespaces, seccomp, Bubblewrap, GCC and Cargo"]
async fn workspace_tests_read_only_selected_files_and_run_offline() -> Result<()> {
    let root = tempdir()?;
    let workspace = root.path().join("files");
    let local = Local::new(workspace.clone(), &settings()?)?;
    let mut excessive = settings()?;
    excessive["execution"]["commands"]["check"]["timeout_secs"] = json!(181);
    assert!(Local::new(workspace.clone(), &excessive).is_err());
    setup(&workspace)?;
    let private = root.path().join("private");
    fs::write(&private, "private marker")?;
    fs::write(workspace.join("hidden"), "not selected")?;
    fs::write(
        workspace.join("src/lib.rs"),
        format!(
            r#"
#[test] fn restricted_test() {{
    use std::{{fs,net::TcpListener,path::Path}};
    assert_eq!(math::add(2,3),5);
    assert!(fs::read("hidden").is_err());
    assert!(fs::read({private:?}).is_err());
    assert!(fs::write("Cargo.toml","changed").is_err());
    assert!(fs::write("/outside","test").is_err());
    assert!(fs::read("/etc/passwd").is_err());
    assert!(fs::read("/tmp/persist").is_err());
    fs::write("/tmp/persist","scratch").unwrap();
    assert_eq!(std::env::var("CARGO_HOME").unwrap(),"/tmp/cargo");
    assert!(Path::new("/workspace/Cargo.lock").is_file());
    let status=fs::read_to_string("/proc/self/status").unwrap();
    assert!(status.contains("NoNewPrivs:\t1"));
    assert!(status.contains("CapEff:\t0000000000000000"));
    assert!(status.contains("Seccomp:\t2"));
    assert_eq!(TcpListener::bind("127.0.0.1:0").unwrap_err().raw_os_error(),Some(1));
}}
"#
        ),
    )?;
    let pass = run(&local).await?;
    assert_eq!(pass["verified"], true, "{pass}");
    assert_eq!(pass["snapshot"]["files"], 5);
    assert_eq!(pass["snapshot"]["backend"], "isolated_cargo");
    assert_eq!(pass["snapshot"]["unchanged"], true);
    assert!(
        pass["stdout"]
            .as_str()
            .unwrap()
            .contains("test restricted_test ... ok")
    );
    fs::write(
        workspace.join("math/src/lib.rs"),
        "pub fn add(a:u32,b:u32)->u32 {a*b}",
    )?;
    let fail = run(&local).await?;
    assert_eq!(fail["verified"], false, "{fail}");
    assert_eq!(fail["exit_code"], 101);
    assert!(
        fail["stdout"]
            .as_str()
            .unwrap()
            .contains("test restricted_test ... FAILED"),
        "{fail}"
    );
    assert!(!workspace.join("target").exists());
    assert_eq!(fs::read_to_string(private)?, "private marker");
    Ok(())
}

#[test]
fn only_fixed_args_explicit_snapshot_and_cargo_are_accepted() -> Result<()> {
    let root = tempdir()?;
    let workspace = root.path().join("files");
    let good = settings()?;
    for (key, value) in [
        ("program", json!("/usr/bin/true")),
        ("check_only", json!(false)),
        (
            "args",
            json!([
                "test",
                "--workspace",
                "--frozen",
                "--offline",
                "--all-targets",
                "--jobs",
                "2"
            ]),
        ),
        ("args", json!(["build"])),
        ("snapshot", json!(["src", "Cargo.toml"])),
        ("snapshot", json!(["Cargo.lock", "src"])),
        ("vendor_dir", Value::Null),
        ("vendor_dir", json!("../outside")),
        ("vendor_dir", json!(workspace)),
        ("vendor_dir", json!(root.path())),
    ] {
        let mut bad = good.clone();
        bad["execution"]["commands"]["check"][key] = value;
        assert!(Local::new(workspace.clone(), &bad).is_err(), "{bad}");
    }
    let mut trusted = good;
    trusted["execution"]["sandbox"] = json!("trusted");
    trusted["execution"]["commands"]["check"]["vendor_dir"] = json!(root.path());
    assert!(Local::new(workspace, &trusted).is_err());
    Ok(())
}

#[tokio::test]
#[ignore = "requires Linux namespaces, seccomp, Bubblewrap, GCC and Cargo"]
async fn vendored_registry_source_is_read_only_and_replacement_requires_reload() -> Result<()> {
    let root = tempdir()?;
    let workspace = root.path().join("files");
    let vendor = root.path().join("vendor");
    let dep = vendor.join("third");
    fs::create_dir_all(dep.join("src"))?;
    let checksum = "a".repeat(64);
    fs::write(
        dep.join("Cargo.toml"),
        "[package]\nname='third'\nversion='0.1.0'\nedition='2024'\n",
    )?;
    fs::write(dep.join("src/lib.rs"), "pub fn value()->u32 { 3 }")?;
    fs::write(
        dep.join(".cargo-checksum.json"),
        json!({"files":{},"package":checksum}).to_string(),
    )?;
    let mut config = settings()?;
    let no_vendor = Local::new(workspace.clone(), &config)?;
    setup(&workspace)?;
    let manifest = workspace.join("Cargo.toml");
    fs::write(
        &manifest,
        fs::read_to_string(&manifest)? + "third='=0.1.0'\n",
    )?;
    let lock = workspace.join("Cargo.lock");
    let initial = fs::read_to_string(&lock)?.replace(" \"math\",", " \"math\",\n \"third\",");
    fs::write(
        &lock,
        format!(
            r#"{initial}
[[package]]
name = "third"
version = "0.1.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "{checksum}"
"#
        ),
    )?;
    fs::write(
        workspace.join("src/lib.rs"),
        r#"
#[test] fn vendored() {
    assert_eq!(math::add(2,third::value()),5);
    assert!(std::fs::write("/vendor/third/src/lib.rs","changed").is_err());
}
"#,
    )?;
    assert_eq!(run(&no_vendor).await?["verified"], false);
    config["execution"]["commands"]["check"]["vendor_dir"] = json!(vendor);
    let local = Local::new(workspace, &config)?;
    let output = run(&local).await?;
    assert_eq!(output["verified"], true, "{output}");
    assert_eq!(
        fs::read_to_string(dep.join("src/lib.rs"))?,
        "pub fn value()->u32 { 3 }"
    );
    fs::rename(&vendor, root.path().join("old"))?;
    fs::create_dir(&vendor)?;
    assert!(
        run(&local)
            .await
            .unwrap_err()
            .to_string()
            .contains("vendor directory changed")
    );
    Ok(())
}

#[tokio::test]
async fn cargo_config_in_snapshot_cannot_replace_compiler() -> Result<()> {
    let root = tempdir()?;
    let workspace = root.path().join("files");
    let mut config = settings()?;
    config["execution"]["commands"]["check"]["snapshot"]
        .as_array_mut()
        .unwrap()
        .push(json!(".cargo"));
    let local = Local::new(workspace.clone(), &config)?;
    setup(&workspace)?;
    fs::create_dir(workspace.join(".cargo"))?;
    fs::write(
        workspace.join(".cargo/config.toml"),
        "[build]\nrustc='other'\n",
    )?;
    assert!(
        run(&local)
            .await
            .unwrap_err()
            .to_string()
            .contains("Cargo configuration is disabled")
    );
    Ok(())
}
