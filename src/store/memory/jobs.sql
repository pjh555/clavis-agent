-- A namespace binding is provided only by new, explicitly scoped user
-- requests. Never guess which owner or namespace historical prompts belong to.
CREATE TABLE IF NOT EXISTS memory_inputs(
    task TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE, ns TEXT NOT NULL, sid TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_jobs(
    id TEXT PRIMARY KEY, ns TEXT NOT NULL, sid TEXT NOT NULL, status TEXT NOT NULL,
    created INTEGER NOT NULL DEFAULT (unixepoch()), expires INTEGER NOT NULL,
    sources INTEGER NOT NULL, rounds INTEGER NOT NULL DEFAULT 1,
    review TEXT, proposal TEXT, changes INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS memory_jobs_scope ON memory_jobs(ns,created);
CREATE UNIQUE INDEX IF NOT EXISTS memory_jobs_live ON memory_jobs(ns)
    WHERE status IN ('extracting','merging','pending_review');
UPDATE memory_jobs SET status='interrupted'
    WHERE status IN ('extracting','merging');
UPDATE memory_jobs SET status='expired',review=NULL,proposal=NULL
    WHERE status='pending_review' AND expires<=unixepoch();

-- Cancel stale work at the same commit as a mutation (even delete + recreate).
-- An accepted job first leaves pending_review in that very transaction.
CREATE TRIGGER IF NOT EXISTS memory_insert_invalidate AFTER INSERT ON memory BEGIN
    UPDATE memory_jobs SET status='conflict',review=NULL,proposal=NULL
    WHERE ns=NEW.ns AND status IN ('extracting','merging','pending_review');
END;
CREATE TRIGGER IF NOT EXISTS memory_delete_invalidate AFTER DELETE ON memory BEGIN
    UPDATE memory_jobs SET status='conflict',review=NULL,proposal=NULL
    WHERE ns=OLD.ns AND status IN ('extracting','merging','pending_review');
END;
CREATE TRIGGER IF NOT EXISTS memory_update_invalidate AFTER UPDATE ON memory BEGIN
    UPDATE memory_jobs SET status='conflict',review=NULL,proposal=NULL
    WHERE ns IN (OLD.ns, NEW.ns) AND status IN ('extracting','merging','pending_review');
END;
CREATE TRIGGER IF NOT EXISTS memory_source_invalidate BEFORE DELETE ON memory_inputs BEGIN
    UPDATE memory_jobs SET status='conflict',review=NULL,proposal=NULL
    WHERE ns=OLD.ns AND sid=OLD.sid
        AND status IN ('extracting','merging','pending_review');
END;
