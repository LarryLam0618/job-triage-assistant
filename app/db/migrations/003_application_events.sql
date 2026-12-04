-- Append-only outcome history for submitted applications (screen, interview, offer, ...).
CREATE TABLE IF NOT EXISTS application_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      INTEGER NOT NULL REFERENCES job_applications(job_id) ON DELETE CASCADE,
    stage       TEXT NOT NULL
                CHECK (stage IN ('SCREEN','INTERVIEW','OFFER','ACCEPTED','REJECTED','WITHDRAWN','NO_RESPONSE')),
    occurred_on TEXT NOT NULL,
    notes       TEXT,
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_application_events_job ON application_events(job_id, occurred_on, id);
