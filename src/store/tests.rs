use super::*;
#[test]
fn restart_keeps_unknown_operation_terminal() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("state.sqlite");
    let w = Work {
        task: id(),
        session: id(),
        ..Default::default()
    };
    {
        let db = Store::open(&path).unwrap();
        db.begin(&w).unwrap();
        db.dispatch(&w.task, "write_file", &id()).unwrap();
    }
    let db = Store::open(&path).unwrap();
    assert_eq!(db.tasks("", &w.task).unwrap()[0]["status"], "interrupted");
    assert_eq!(db.ops(&w.task).unwrap()[0]["state"], "unknown");
    assert!(db.dispatch(&w.task, "write_file", &id()).is_err());
    assert_eq!(statuses(&db), ["running", "interrupted"]);
}

fn work(sid: &str) -> Work {
    Work {
        task: id(),
        session: sid.into(),
        prompt: "first".into(),
        use_model: true,
        actions: [Action::from_model(&json!({
           "id":"external-id", "type":"function", "function":{"name":"write_file","arguments": {"content":"private-argument"}}
        })).unwrap()]
        .into(),
        ..Default::default()
    }
}

fn statuses(db: &Store) -> Vec<String> {
    db.after(0)
        .unwrap()
        .into_iter()
        .filter(|e| e["kind"] == "task")
        .map(|e| text(&e["data"], "status").to_owned())
        .collect()
}

#[test]
fn committed_state_and_event_are_atomic() -> Result<()> {
    let db = Store::open(Path::new(":memory:"))?;
    let w = work("atomic");
    db.begin(&w)?;
    let op = id();
    db.dispatch(&w.task, "write_file", &op)?;
    let watch = db.changes.subscribe();
    db.db().execute_batch(
        "CREATE TEMP TRIGGER fail_event BEFORE INSERT ON events
         BEGIN SELECT raise(ABORT,'injected failure'); END;",
    )?;
    assert!(db.finish(&w.task, "succeeded", "answer").is_err());
    assert!(!watch.has_changed()?);
    assert_eq!(db.tasks("", &w.task)?[0]["status"], "running");
    assert_eq!(db.ops(&w.task)?[0]["state"], "dispatching");
    db.db().execute_batch("DROP TRIGGER fail_event")?;
    assert!(db.cancel(&w.task, "cancelled")?);
    assert!(!db.cancel(&w.task, "cancelled")?);
    assert!(db.record(&op, "succeeded").is_err());
    assert_eq!(db.ops(&w.task)?[0]["state"], "unknown");
    assert_eq!(*watch.borrow(), 2);
    assert_eq!(statuses(&db), ["running", "cancelled"]);
    Ok(())
}

#[test]
fn pending_turn_blocks_admission_and_keeps_private_data_out_of_history() -> Result<()> {
    let db = Store::open(Path::new(":memory:"))?;
    let sid = db.create_thread()?;
    assert_eq!(db.thread(&sid)?["turns"], json!([]));
    assert!(db.thread("missing").is_err());
    let mut w = work(&sid);
    db.begin(&w)?;
    db.append_input(&w.task, "再确认一下")?;
    w.prompt.push_str("\n再确认一下");
    let ticket = db.suspend(&w)?;
    assert!(db.append_input(&w.task, "too late").is_err());
    assert_eq!(
        db.begin(&work(&sid)).unwrap_err().to_string(),
        "session busy"
    );
    let pending = db.thread(&sid)?;
    let turn = &pending["turns"][0];
    assert_eq!(turn["status"], "waiting_approval");
    assert_eq!(turn["items"][0]["id"], format!("{}-user", w.task));
    assert_eq!(turn["items"][0]["text"], w.prompt);
    assert_eq!(turn["items"][1]["name"], "write_file");
    assert_eq!(turn["items"][1]["status"], "waiting_approval");
    for private in [&ticket[..], "private-argument", "external-id"] {
        assert!(!pending.to_string().contains(private));
        assert!(!json!(db.after(0)?).to_string().contains(private));
    }
    assert_eq!(db.pending_session(&w.task, &ticket)?, sid);
    db.resolve(&w.task, &ticket, true)?;
    assert!(db.resolve(&w.task, &ticket, true).is_err());
    let op = id();
    db.dispatch(&w.task, "write_file", &op)?;
    db.record(&op, "succeeded")?;
    db.finish(&w.task, "succeeded", "answer")?;
    let thread = db.thread(&sid)?;
    let items = &thread["turns"][0]["items"];
    assert_eq!(items[1]["id"], op);
    assert_eq!(items[1]["status"], "succeeded");
    assert_eq!(items[2]["id"], format!("{}-answer", w.task));
    assert_eq!(items[2]["text"], "answer");
    assert_eq!(db.history(&sid, "")?[0]["content"], w.prompt);
    assert_eq!(
        statuses(&db),
        ["running", "waiting_approval", "running", "succeeded"]
    );
    Ok(())
}

#[test]
fn expiration_and_rejection_release_the_session_once() -> Result<()> {
    let db = Store::open(Path::new(":memory:"))?;
    let w = work("expiry");
    db.begin(&w)?;
    let ticket = db.suspend(&w)?;
    db.exec("UPDATE tasks SET expiry=0 WHERE id=?", [&w.task])?;
    let next = work(&w.session);
    db.begin(&next)?;
    assert!(db.resolve(&w.task, &ticket, true).is_err());
    let ticket = db.suspend(&next)?;
    db.resolve(&next.task, &ticket, false)?;
    assert!(db.resolve(&next.task, &ticket, true).is_err());
    assert_eq!(
        statuses(&db),
        [
            "running",
            "waiting_approval",
            "expired",
            "running",
            "waiting_approval",
            "rejected"
        ]
    );
    Ok(())
}

#[test]
fn restart_expires_or_preserves_pending_approvals_by_deadline() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let path = tmp.path().join("state.sqlite");
    let w = work("live");
    let ticket = {
        let db = Store::open(&path)?;
        let old = work("old");
        db.begin(&old)?;
        db.suspend(&old)?;
        db.begin(&w)?;
        let ticket = db.suspend(&w)?;
        db.exec("UPDATE tasks SET expiry=0 WHERE id=?", [&old.task])?;
        ticket
    };
    let db = Store::open(&path)?;
    assert_eq!(db.thread("old")?["turns"][0]["status"], "expired");
    assert_eq!(db.pending_session(&w.task, &ticket)?, "live");
    assert_eq!(db.revoke_session(&w.session)?, 1);
    assert_eq!(db.revoke_session(&w.session)?, 0);
    assert!(db.resolve(&w.task, &ticket, true).is_err());
    assert_eq!(
        statuses(&db)
            .iter()
            .filter(|s| s.as_str() == "expired")
            .count(),
        1
    );
    assert_eq!(statuses(&db).last().unwrap(), "cancelled");
    Ok(())
}

#[test]
fn v1_migration_backfills_threads_and_orders_bounded_items() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let path = tmp.path().join("legacy.sqlite");
    Connection::open(&path)?.execute_batch(
        "CREATE TABLE tasks(
           id TEXT PRIMARY KEY,sid TEXT NOT NULL,agent TEXT NOT NULL DEFAULT '',prompt TEXT NOT NULL,
           status TEXT NOT NULL,reply TEXT NOT NULL DEFAULT '',ts INTEGER DEFAULT (unixepoch()),
           approval TEXT UNIQUE,expiry INTEGER,checkpoint TEXT);
         INSERT INTO tasks(id,sid,prompt,status,reply,ts) VALUES('v1','old','hi','succeeded','hello',123);
         PRAGMA user_version=1;"
    )?;
    let db = Store::open(&path)?;
    assert_eq!(db.thread("old")?["created_at"], 123);
    assert_eq!(db.thread("old")?["turns"][0]["id"], "v1");
    assert!(db.after(0)?.is_empty());
    assert_eq!(db.timeline("old", "v1", 0)?[0]["imported"], true);
    assert_eq!(
        db.db()
            .query_row("PRAGMA user_version", [], |r| r.get::<_, i64>(0))?,
        17
    );
    for n in 0..51 {
        let mut w = work("new");
        w.task = n.to_string();
        w.prompt = "界".repeat(4097);
        db.begin(&w)?;
        db.finish(&w.task, "succeeded", "Bearer private-value")?;
    }
    let result = db.thread("new")?;
    let turns = result["turns"].as_array().unwrap();
    assert_eq!(turns.len(), 50);
    assert_eq!(turns[0]["id"], "1");
    assert_eq!(turns[49]["id"], "50");
    assert_eq!(
        turns[0]["items"][0]["text"]
            .as_str()
            .unwrap()
            .chars()
            .count(),
        4096
    );
    assert!(!result.to_string().contains("private-value"));
    assert_eq!(db.tasks("new", "50")?[0]["reply"], "[redacted]");
    assert_eq!(threads::visible_text("task-01"), "task-01");
    Ok(())
}

#[test]
fn thread_approval_lookup_precedes_global_page_limit() -> Result<()> {
    let db = Store::open(Path::new(":memory:"))?;
    let first = work("first");
    db.begin(&first)?;
    let ticket = db.suspend(&first)?;
    for n in 0..100 {
        let w = work(&n.to_string());
        db.begin(&w)?;
        db.suspend(&w)?;
    }
    let page = db.pending()?;
    assert_eq!(page.len(), 100);
    assert!(page.iter().all(|item| item["session_id"] != "first"));
    let scoped = db.pending_for("first")?;
    assert_eq!(scoped.len(), 1);
    assert_eq!(scoped[0]["approval_id"], ticket);
    assert!(db.pending_for("").is_err());
    Ok(())
}

#[test]
fn dialogue_recall_is_agent_scoped_and_independent_of_the_provider_window() -> Result<()> {
    let db = Store::open(Path::new(":memory:"))?;
    for (sid, agent, reply, status) in [
        ("shared", "a", "found once", "succeeded"),
        ("shared", "b", "not agent a", "succeeded"),
        ("other", "a", "other conversation", "succeeded"),
        ("shared", "a", "Bearer TOKEN-123", "succeeded"),
        ("shared", "a", "not complete", "failed"),
    ] {
        let mut w = work(sid);
        w.scope.agent = agent.into();
        w.prompt = format!("{}MiXeD 茶🍵", "x".repeat(800));
        db.begin(&w)?;
        db.finish(&w.task, status, reply)?;
    }
    let history = db.history("shared", "a")?;
    assert_eq!(history.len(), 2);
    assert_eq!(history[1]["content"], "found once");
    for n in 0..40 {
        let mut w = work("shared");
        w.scope.agent = "a".into();
        w.prompt = format!("job {n}");
        db.begin(&w)?;
        db.finish(&w.task, "succeeded", "ok")?;
    }
    assert_eq!(db.history("shared", "a")?.len(), 64);
    let results = db.recall_history("shared", "a", "mixed 茶🍵", 100)?;
    assert_eq!(results.len(), 1);
    assert!(
        results[0]["prompt"]
            .as_str()
            .unwrap()
            .contains("MiXeD 茶🍵")
    );
    assert_eq!(results[0]["reply"], "found once");
    assert!(
        db.recall_history("shared", "a", "TOKEN-123", 10)?
            .is_empty()
    );
    assert!(db.recall_history("shared", "", "mixed", 10)?.is_empty());
    assert!(db.recall_history("shared", "a", "%", 1)?.is_empty());
    assert!(db.recall_history("shared", "a", "", 10).is_err());
    Ok(())
}

#[test]
fn timeline_is_scoped_ordered_and_survives_event_eviction_and_relaunch() -> Result<()> {
    let temp = tempfile::tempdir()?;
    let path = temp.path().join("journal.sqlite");
    let w = work("run");
    let db = Store::open(&path)?;
    db.begin(&w)?;
    let ticket = db.suspend(&w)?;
    db.resolve(&w.task, &ticket, true)?;
    db.dispatch(&w.task, "write_file", &id())?;
    for n in 0..1025 {
        db.publish("progress", &json!({"n":n}))?;
    }
    assert!(db.after(0)?.iter().all(|e| e["kind"] == "progress"));
    drop(db);
    let db = Store::open(&path)?;
    let timeline = db.timeline("run", &w.task, 0)?;
    let states = timeline
        .iter()
        .map(|item| text(item, "state"))
        .collect::<Vec<_>>();
    assert_eq!(
        states,
        [
            "running",
            "waiting_approval",
            "running",
            "dispatching",
            "unknown",
            "interrupted"
        ]
    );
    assert_eq!(timeline[3]["operation_id"], timeline[4]["operation_id"]);
    assert_eq!(timeline[4]["kind"], "operation");
    assert_eq!(timeline[4]["tool"], "write_file");
    assert_eq!(timeline[4]["imported"], false);
    assert!(db.timeline("someone-else", &w.task, 0)?.is_empty());
    assert!(db.timeline("run", &w.task, -1).is_err());
    assert_eq!(
        db.timeline("run", &w.task, timeline[3]["seq"].as_i64().unwrap())?,
        timeline[4..]
    );
    assert!(!json!(timeline).to_string().contains(&ticket));
    assert!(!json!(timeline).to_string().contains("private-argument"));
    drop(db);
    let db = Store::open(&path)?;
    assert_eq!(db.timeline("run", &w.task, 0)?, timeline);
    Ok(())
}

#[test]
fn mismatch_cannot_consume_a_live_checkpoint_or_cross_agents() -> Result<()> {
    let db = Store::open(Path::new(":memory:"))?;
    let w = work("review");
    db.begin(&w)?;
    let ticket = db.suspend(&w)?;
    db.exec("UPDATE tasks SET agent='other' WHERE id=?", [&w.task])?;
    assert!(db.resolve(&w.task, &ticket, true).is_err());
    assert_eq!(db.pending_session(&w.task, &ticket)?, "review");
    assert!(db.cancel(&w.task, "cancelled")?);
    Ok(())
}

#[path = "goals_tests.rs"]
mod durable;

#[test]
fn migration_replaces_v12_publication_trigger_and_refuses_newer_databases() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let path = tmp.path().join("teams.sqlite");
    let db = Store::open(&path)?;
    db.db().execute_batch(
        "DROP TRIGGER team_node_finished;
        DROP TRIGGER team_attempt_usage;
        DROP TRIGGER team_attempt_state;
        DROP TRIGGER protect_team_evidence;
        DROP TRIGGER clear_team_edits;
        DROP TABLE team_edit_receipts;
        DROP TABLE team_attempts;
        CREATE TRIGGER team_node_finished AFTER UPDATE OF status ON tasks
            BEGIN UPDATE team_nodes SET status='succeeded' WHERE task_id=NEW.id; END;
        PRAGMA user_version=12;",
    )?;
    drop(db);
    let db = Store::open(&path)?;
    db.create_team("one", &json!({"jobs":[{"review":{}}]}), "w", 1, None)?;
    let w = work("worker");
    assert!(db.begin_team_child("one", 1, 0, &w, None).is_err());
    db.begin_team_child("one", 1, 0, &w, Some(1))?;
    db.begin(&w)?;
    db.finish(&w.task, "succeeded", "draft")?;
    let row = &db.team_snapshot("one")?.results[0];
    assert_ne!(row["status"], "succeeded");
    assert_eq!(row["attempts"][0]["reply"], "draft");
    assert!(db.exec("DELETE FROM tasks WHERE id=?", [&w.task]).is_err());
    assert!(
        db.save_team_result("one", 1, 0, &json!({"status":"succeeded","task_id":w.task}))
            .is_err()
    );
    db.db().execute_batch("PRAGMA user_version=18;")?;
    drop(db);
    assert!(Store::open(&path).is_err());
    Ok(())
}
