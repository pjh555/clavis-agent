use super::*;
use crate::workflow::{Limits, Workflow};

fn goal() -> Work {
    let mut w = work("durable");
    w.workflow = Some(Workflow::autonomous());
    w.durable = Some(goals::Durable {
        workspace: (1, 2),
        limits: Limits::default(),
        yield_after_steps: None,
        auto_resume_slices: false,
    });
    w
}

#[test]
fn old_ticket_requires_new_checks_and_never_grants_twice() -> Result<()> {
    for restart in [false, true] {
        let dir = tempfile::tempdir()?;
        let path = dir.path().join("db");
        let mut db = Store::open(&path)?;
        let mut w = goal();
        db.begin(&w)?;
        let check = Action::parse(&json!({"name":"run_command","arguments":{"name":"compiler"}}))?;
        w.workflow.as_mut().unwrap().track_command(&check, true);
        w.approval_revision = Some("one-permit".to_string());
        let ticket = db.suspend(&w)?;
        if restart {
            drop(db);
            db = Store::open(&path)?;
        }
        let approved = db.resolve(&w.task, &ticket, true)?;
        assert_eq!(approved.approval_revision.as_deref(), Some("one-permit"));
        assert_eq!(
            approved.workflow.unwrap().outstanding_commands().len(),
            usize::from(restart)
        );
        // Simulate a crash immediately after consuming a ticket, before dispatch.
        drop(db);
        let db = Store::open(&path)?;
        let resumed = db.resume_goal(&w.session, &w.task, (1, 2), None)?;
        assert!(resumed.approval_revision.is_none());
        assert!(db.resolve(&w.task, &ticket, true).is_err());
        assert_eq!(resumed.actions.len(), 1);
    }
    Ok(())
}

#[test]
fn restart_scan_ignores_pages_of_manual_pauses() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let path = dir.path().join("db");
    let db = Store::open(&path)?;
    let g = goal();
    db.begin(&g)?;
    for _ in 0..101 {
        let mut w = goal();
        w.session = id();
        db.begin(&w)?;
        db.yield_goal(&w, "manual")?;
    }
    drop(db);
    let db = Store::open(&path)?;
    assert_eq!(db.goals("", true)?.len(), 100);
    assert_eq!(
        db.restart_candidates(0)?
            .iter()
            .map(|v| json!({"task_id":v["task_id"],"session_id":v["session_id"]}))
            .collect::<Vec<_>>(),
        vec![json!({"task_id":g.task,"session_id":g.session})]
    );
    Ok(())
}

#[test]
fn stale_checkpoints_cannot_be_reused_after_an_amendment_or_dispatch() -> Result<()> {
    for steer in [false, true] {
        let dir = tempfile::tempdir()?;
        let path = dir.path().join("db");
        let db = Store::open(&path)?;
        let w = goal();
        db.begin(&w)?;
        if steer {
            db.invalidate_steer(&w.task)?;
            db.append_input(&w.task, "stop writing")?;
        } else {
            let op = db.dispatch(&w.task, "write_file")?;
            db.record(&op, "succeeded")?;
        }
        assert!(db.yield_goal(&w, "manual").is_err());
        drop(db);
        let db = Store::open(&path)?;
        assert_eq!(db.tasks("", &w.task)?[0]["status"], "interrupted");
        assert!(db.resume_goal(&w.session, &w.task, (1, 2), None).is_err());
    }
    Ok(())
}

#[test]
fn automatic_slice_rejects_superseded_generation_after_restart() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let path = dir.path().join("db");
    let db = Store::open(&path)?;
    let mut w = goal();
    let d = w.durable.as_mut().unwrap();
    d.auto_resume_slices = true;
    d.yield_after_steps = Some(1);
    db.begin(&w)?;
    db.yield_goal(&w, "slice")?;
    drop(db);
    let db = Store::open(&path)?;
    let old = db.restart_candidates(0)?[0]["generation"].as_u64().unwrap();
    let resumed = db.resume_goal(&w.session, &w.task, (1, 2), Some(old))?;
    db.yield_goal(&resumed, "slice")?;
    assert!(
        db.resume_goal(&w.session, &w.task, (1, 2), Some(old))
            .is_err()
    );
    let fresh = db.restart_candidates(0)?[0]["generation"].as_u64().unwrap();
    let resumed = db.resume_goal(&w.session, &w.task, (1, 2), Some(fresh))?;
    db.yield_goal(&resumed, "manual")?;
    assert!(db.restart_candidates(0)?.is_empty());
    Ok(())
}
