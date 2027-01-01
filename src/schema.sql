PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
PRAGMA synchronous=FULL;
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS threads(
  id TEXT PRIMARY KEY, created_at INTEGER NOT NULL DEFAULT (unixepoch())
);
CREATE TABLE IF NOT EXISTS tasks(
  id TEXT PRIMARY KEY, sid TEXT NOT NULL, agent TEXT NOT NULL DEFAULT '', prompt TEXT NOT NULL,
  status TEXT NOT NULL, reply TEXT NOT NULL DEFAULT '', ts INTEGER DEFAULT (unixepoch()),
  approval TEXT UNIQUE, expiry INTEGER, checkpoint TEXT
);
CREATE INDEX IF NOT EXISTS sessions ON tasks(sid,status);
CREATE TABLE IF NOT EXISTS task_summary(
  task TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
  rounds INTEGER NOT NULL, attempts INTEGER NOT NULL, error_code TEXT
);
CREATE INDEX IF NOT EXISTS turns_by_thread ON tasks(sid);
CREATE INDEX IF NOT EXISTS history_by_agent ON tasks(sid,agent,status);
CREATE INDEX IF NOT EXISTS approvals_by_expiry ON tasks(expiry) WHERE status='waiting_approval';
CREATE TABLE IF NOT EXISTS ops(
  id TEXT PRIMARY KEY, task TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  tool TEXT NOT NULL, state TEXT NOT NULL, ts INTEGER DEFAULT (unixepoch())
);
CREATE INDEX IF NOT EXISTS by_task ON ops(task);
CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, body TEXT NOT NULL, ts INTEGER DEFAULT (unixepoch()));
CREATE TABLE IF NOT EXISTS objects(kind TEXT, key TEXT, body TEXT NOT NULL, PRIMARY KEY(kind,key));
CREATE TABLE IF NOT EXISTS memory(ns TEXT,key TEXT,body TEXT NOT NULL,expires INTEGER,PRIMARY KEY(ns,key));

-- v1 stored the session id only on the task. Also repair missing index rows on restart.
INSERT OR IGNORE INTO threads(id,created_at)
  SELECT sid,coalesce(min(ts),unixepoch()) FROM tasks GROUP BY sid;

-- Keep the permanent run log separate from the short-lived SSE replay buffer.
-- An operation id refers to its immutable name in ops. Never copy tool input,
-- output, user text or any part of an approval checkpoint to this table.
CREATE TABLE IF NOT EXISTS timeline(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  task TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  op TEXT REFERENCES ops(id) ON DELETE CASCADE,
  state TEXT NOT NULL,
  ts INTEGER NOT NULL DEFAULT (unixepoch()),
  imported INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS history_by_task ON timeline(task,seq);
-- For older databases mark available snapshots as imported. They have only
-- creation timestamps; they do not pretend to reconstruct past transitions.
INSERT INTO timeline(task,state,ts,imported)
  SELECT id,status,coalesce(ts,unixepoch()),1 FROM tasks
  WHERE (SELECT user_version FROM pragma_user_version)<3 ORDER BY rowid;
INSERT INTO timeline(task,op,state,ts,imported)
  SELECT task,id,state,coalesce(ts,unixepoch()),1 FROM ops
  WHERE (SELECT user_version FROM pragma_user_version)<3 ORDER BY rowid;

-- Replace the two v2 trigger definitions atomically on migration. Maintain
-- both logs in the same transaction and record unknown operations before
-- the turn's final state.
DROP TRIGGER IF EXISTS task_started;
DROP TRIGGER IF EXISTS task_transition;
CREATE TRIGGER task_started AFTER INSERT ON tasks BEGIN
  INSERT OR IGNORE INTO threads(id) VALUES(NEW.sid);
  INSERT INTO timeline(task,state) VALUES(NEW.id,NEW.status);
  INSERT INTO events(kind,body)
    VALUES('task',json_object('task_id',NEW.id,'session_id',NEW.sid,'status',NEW.status));
END;
CREATE TRIGGER task_transition AFTER UPDATE OF status ON tasks
WHEN NEW.status <> OLD.status BEGIN
  UPDATE ops SET state='unknown'
    WHERE task=NEW.id AND state='dispatching' AND NEW.status NOT IN ('running','waiting_approval');
  INSERT INTO timeline(task,state) VALUES(NEW.id,NEW.status);
  INSERT INTO events(kind,body)
    VALUES('task',json_object('task_id',NEW.id,'session_id',NEW.sid,'status',NEW.status));
END;
CREATE TRIGGER IF NOT EXISTS op_started AFTER INSERT ON ops BEGIN
  INSERT INTO timeline(task,op,state) VALUES(NEW.task,NEW.id,NEW.state);
END;
CREATE TRIGGER IF NOT EXISTS op_transition AFTER UPDATE OF state ON ops
WHEN NEW.state <> OLD.state BEGIN
  INSERT INTO timeline(task,op,state) VALUES(NEW.task,NEW.id,NEW.state);
END;
-- v5 checkpoints include host-required writes and command scope. Prevent
-- earlier binaries from resuming them without enforcing these constraints.
-- Version 6 keeps dependency results and goal recovery points across restarts.
CREATE TABLE IF NOT EXISTS team_runs(
 id TEXT PRIMARY KEY, request TEXT NOT NULL, workspace TEXT NOT NULL, status TEXT NOT NULL,
 generation INTEGER NOT NULL DEFAULT 1, created_at INTEGER NOT NULL DEFAULT (unixepoch()),
 deadline_ms INTEGER
);
-- Persist one wake-up per opted-in team. A scheduled team consumes no
-- worker slot. A manual pause or cancellation atomically disarms its timer.
CREATE TABLE IF NOT EXISTS team_wakes(
 team_id TEXT PRIMARY KEY REFERENCES team_runs(id) ON DELETE CASCADE,
 delay_ms INTEGER NOT NULL CHECK(delay_ms BETWEEN 100 AND 3600000),
 max_resumes INTEGER NOT NULL CHECK(max_resumes BETWEEN 1 AND 32),
 auto_resumes INTEGER NOT NULL DEFAULT 0 CHECK(auto_resumes BETWEEN 0 AND max_resumes),
 next_ms INTEGER,
 blocked INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS team_next_wake ON team_wakes(next_ms,team_id) WHERE next_ms IS NOT NULL;
CREATE TRIGGER IF NOT EXISTS clear_team_wake AFTER UPDATE OF status ON team_runs
WHEN OLD.status='scheduled' AND NEW.status!='scheduled' BEGIN
 UPDATE team_wakes SET next_ms=NULL WHERE team_id=NEW.id;
END;
CREATE TABLE IF NOT EXISTS team_nodes(
 team_id TEXT NOT NULL REFERENCES team_runs(id) ON DELETE CASCADE,
 idx INTEGER NOT NULL, task_id TEXT UNIQUE, sid TEXT, status TEXT NOT NULL, result TEXT,
 PRIMARY KEY(team_id,idx)
);
-- v13. Bind a fixed slot before submitting a reviewed task. Never publish
-- the worker's successful answer as a dependency until its verdict commits.
CREATE TABLE IF NOT EXISTS team_attempts(
 team_id TEXT NOT NULL, idx INTEGER NOT NULL, slot INTEGER NOT NULL CHECK(slot IN (1,2)),
 task_id TEXT NOT NULL UNIQUE, sid TEXT NOT NULL, agent TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'running', reply TEXT, rounds INTEGER NOT NULL DEFAULT 0,
 tools INTEGER NOT NULL DEFAULT 0, error_code TEXT, suspended INTEGER NOT NULL DEFAULT 0,
 review TEXT, PRIMARY KEY(team_id,idx,slot),
 FOREIGN KEY(team_id,idx) REFERENCES team_nodes(team_id,idx) ON DELETE CASCADE
);
-- v14. Exact approved edit fragments are private and short-lived. Their
-- lifetime ends at team settlement, independent of future task retention.
CREATE TABLE IF NOT EXISTS team_edit_receipts(
 op TEXT PRIMARY KEY REFERENCES ops(id) ON DELETE CASCADE,
 task TEXT NOT NULL REFERENCES team_attempts(task_id) ON DELETE CASCADE,
 body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS by_edit_task ON team_edit_receipts(task);
CREATE TRIGGER IF NOT EXISTS clear_team_edits AFTER UPDATE OF status ON team_runs
WHEN NEW.status NOT IN ('running','pausing','paused','interrupted','scheduled') BEGIN
 DELETE FROM team_edit_receipts WHERE task IN
    (SELECT task_id FROM team_attempts WHERE team_id=NEW.id);
END;
CREATE TRIGGER IF NOT EXISTS team_attempt_state AFTER UPDATE OF status ON tasks
WHEN EXISTS(SELECT 1 FROM team_attempts WHERE task_id=NEW.id) BEGIN
 UPDATE team_attempts SET status=NEW.status, reply=CASE WHEN NEW.status='succeeded' THEN NEW.reply END,
   suspended=max(suspended,NEW.status IN ('waiting_approval','paused')) WHERE task_id=NEW.id;
END;
CREATE TRIGGER IF NOT EXISTS team_attempt_usage AFTER INSERT ON task_summary BEGIN
 UPDATE team_attempts SET rounds=NEW.rounds,tools=NEW.attempts,error_code=NEW.error_code WHERE task_id=NEW.task;
END;
DROP TRIGGER IF EXISTS team_node_finished;
CREATE TRIGGER team_node_finished AFTER UPDATE OF status ON tasks
WHEN NEW.status='succeeded' AND NOT EXISTS(SELECT 1 FROM team_attempts WHERE task_id=NEW.id) BEGIN
 UPDATE team_nodes SET status='succeeded',
   result=json_object('ok',json('true'),'status',NEW.status,'task_id',NEW.id,'session_id',NEW.sid,'reply',NEW.reply)
   WHERE task_id=NEW.id AND status='running';
END;
CREATE TABLE IF NOT EXISTS goal_runs(
    task TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
    phase TEXT NOT NULL DEFAULT 'admitted',
    generation INTEGER NOT NULL DEFAULT 0, saved_at INTEGER NOT NULL DEFAULT (unixepoch()),
    rounds INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0
);
CREATE TRIGGER IF NOT EXISTS goal_invalidate AFTER INSERT ON ops
WHEN EXISTS(SELECT 1 FROM goal_runs WHERE task=NEW.task)
BEGIN
    UPDATE tasks SET checkpoint=NULL WHERE id=NEW.task AND status='running';
END;
-- Protect writer evidence until the scheduler has closed the team.
DROP TRIGGER IF EXISTS protect_team_evidence;
CREATE TRIGGER protect_team_evidence BEFORE DELETE ON tasks
WHEN EXISTS(SELECT 1 FROM team_nodes n JOIN team_runs r ON r.id=n.team_id
            WHERE n.task_id=OLD.id AND r.status IN ('running','interrupted','pausing','paused','scheduled'))
 OR EXISTS(SELECT 1 FROM team_attempts a JOIN team_runs r ON r.id=a.team_id
           WHERE a.task_id=OLD.id AND r.status IN ('running','interrupted','pausing','paused','scheduled'))
BEGIN SELECT raise(ABORT,'task is held by an unfinished team'); END;
-- Scope now records independent memory consent. Do not let older daemons
-- resume these snapshots without enforcing the new constraints.
-- Store::open appends memory job and vector migrations and commits the entire schema together.

-- Task and checkpoint creation, finish and the notification are atomic.
CREATE TABLE IF NOT EXISTS scheduled(
    task TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
    priority INTEGER NOT NULL, due INTEGER NOT NULL, deps TEXT NOT NULL,
    notify INTEGER NOT NULL, route TEXT NOT NULL, reason TEXT NOT NULL,
    last_run INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS speech_inbox(
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    task TEXT UNIQUE NOT NULL REFERENCES scheduled(task) ON DELETE CASCADE,
    outcome TEXT NOT NULL, created INTEGER NOT NULL DEFAULT(unixepoch())
);
CREATE TRIGGER IF NOT EXISTS schedule_finish AFTER UPDATE OF status ON tasks
WHEN NEW.status NOT IN ('paused','running','waiting_approval') AND
    EXISTS(SELECT 1 FROM scheduled WHERE task=NEW.id AND notify=1)
BEGIN
    INSERT OR IGNORE INTO speech_inbox(task,outcome) VALUES(NEW.id,NEW.status);
END;

CREATE TABLE IF NOT EXISTS missions(
    id TEXT PRIMARY KEY, goal TEXT NOT NULL,
    paused INTEGER NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
    max_steps INTEGER NOT NULL, max_rounds INTEGER NOT NULL,
    created INTEGER NOT NULL DEFAULT(unixepoch())
);
CREATE TABLE IF NOT EXISTS mission_steps(
    mission TEXT NOT NULL REFERENCES missions(id),
    ordinal INTEGER NOT NULL, task TEXT UNIQUE NOT NULL REFERENCES scheduled(task),
    artifacts TEXT NOT NULL DEFAULT '[]',
    title TEXT NOT NULL, objective TEXT NOT NULL, acceptance TEXT NOT NULL,
    PRIMARY KEY(mission,ordinal)
);
CREATE TABLE IF NOT EXISTS mission_directives(
    mission TEXT NOT NULL REFERENCES missions(id),
    revision INTEGER NOT NULL, instruction TEXT NOT NULL,
    PRIMARY KEY(mission,revision)
);

-- One review per boundary. Attempts are reserved before model I/O.
CREATE TABLE IF NOT EXISTS mission_reviews(
    task TEXT PRIMARY KEY REFERENCES mission_steps(task),
    state TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    revision INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    strategies TEXT NOT NULL DEFAULT '[]',
    resolution TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS mission_questions(
    task TEXT NOT NULL REFERENCES mission_steps(task),
    round INTEGER NOT NULL, question TEXT NOT NULL,
    answer TEXT, consumed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(task,round)
);
