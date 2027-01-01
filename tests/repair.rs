#[path = "../examples/repair.rs"]
#[allow(dead_code)]
mod example;

#[tokio::test]
async fn real_process_failure_patch_and_retest() -> anyhow::Result<()> {
    let r = example::run_demo().await?;
    assert_eq!(r["usage"]["tool_attempts"], 5);
    assert_eq!(r["plan"]["pending_command_checks"], 0);
    Ok(())
}
