-- Reusable answers for application-form screening questions. Never sent to the LLM.
CREATE TABLE IF NOT EXISTS answer_bank (
    key         TEXT PRIMARY KEY,
    label       TEXT NOT NULL,
    answer      TEXT NOT NULL,
    sort_order  INTEGER NOT NULL DEFAULT 100,
    updated_at  TEXT NOT NULL
);

-- Generated application packs (CV bullet suggestions + cover letter draft) per job.
CREATE TABLE IF NOT EXISTS application_packs (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id                   INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    profile_sha256           TEXT NOT NULL,
    prompt_version           TEXT NOT NULL,
    model                    TEXT NOT NULL,
    cv_suggestions_json      TEXT NOT NULL,
    dropped_suggestions_json TEXT NOT NULL,
    cover_letter             TEXT NOT NULL,
    cover_letter_edited      TEXT,
    warnings_json            TEXT NOT NULL,
    created_at               TEXT NOT NULL,
    updated_at               TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_application_packs_job ON application_packs(job_id, id);
