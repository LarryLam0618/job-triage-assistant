-- Your own tier judgment per job, used to measure how often the evaluator agrees with you.
-- blind = 1 when labeled in the label queue without seeing the AI verdict.
CREATE TABLE IF NOT EXISTS human_labels (
    job_id      INTEGER PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    tier        TEXT NOT NULL CHECK (tier IN ('Strong Match','Stretch / Ambiguous','Hard Reject')),
    blind       INTEGER NOT NULL DEFAULT 0 CHECK (blind IN (0, 1)),
    notes       TEXT,
    labeled_at  TEXT NOT NULL
);
