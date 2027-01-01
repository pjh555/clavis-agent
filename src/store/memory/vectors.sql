-- One current vector per record. REPLACE may not fire DELETE triggers.
CREATE TABLE IF NOT EXISTS memory_vectors(
    ns TEXT NOT NULL, key TEXT NOT NULL, version TEXT NOT NULL,
    space TEXT NOT NULL, embedding BLOB NOT NULL,
    PRIMARY KEY(ns,key), FOREIGN KEY(ns,key) REFERENCES memory(ns,key) ON DELETE CASCADE
);
CREATE TRIGGER IF NOT EXISTS memory_vector_insert AFTER INSERT ON memory BEGIN
    DELETE FROM memory_vectors WHERE ns=NEW.ns AND key=NEW.key;
END;
CREATE TRIGGER IF NOT EXISTS memory_vector_update AFTER UPDATE ON memory BEGIN
    DELETE FROM memory_vectors WHERE ns=OLD.ns AND key=OLD.key;
END;
-- Fence late embeddings after an explicit clear, even when no vectors
-- existed yet. This token is scoped, so unrelated work is uninterrupted.
CREATE TABLE IF NOT EXISTS memory_vector_epochs(ns TEXT PRIMARY KEY, epoch TEXT NOT NULL);
