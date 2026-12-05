-- Job-alert emails already read, so each is ingested once.
CREATE TABLE IF NOT EXISTS email_alert_messages (
    message_id        TEXT PRIMARY KEY,
    sender            TEXT NOT NULL,
    subject           TEXT,
    received_at       TEXT,
    jobs_found        INTEGER NOT NULL DEFAULT 0,
    jobs_new          INTEGER NOT NULL DEFAULT 0,
    unresolved_links  INTEGER NOT NULL DEFAULT 0,
    via               TEXT NOT NULL CHECK (via IN ('imap', 'upload')),
    processed_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_jobs_extraction_method ON jobs(extraction_method);
