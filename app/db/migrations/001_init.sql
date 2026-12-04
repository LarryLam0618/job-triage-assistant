CREATE TABLE IF NOT EXISTS jobs (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    source                TEXT NOT NULL,
    platform_job_id       TEXT,
    canonical_url         TEXT NOT NULL,
    raw_url               TEXT NOT NULL,
    company               TEXT,
    title                 TEXT,
    cleaned_jd_text       TEXT NOT NULL,
    jd_sha256             TEXT NOT NULL,
    extraction_method     TEXT NOT NULL,
    was_truncated         INTEGER NOT NULL DEFAULT 0,
    eval_status           TEXT NOT NULL DEFAULT 'CAPTURED'
                          CHECK (eval_status IN ('CAPTURED','EVALUATING','EVALUATED','PENDING_RETRY','FAILED_PERMANENT')),
    triage_status         TEXT NOT NULL DEFAULT 'NEW'
                          CHECK (triage_status IN ('NEW','SHORTLISTED','DISMISSED','APPLIED')),
    is_possible_duplicate INTEGER NOT NULL DEFAULT 0,
    duplicate_of_job_id   INTEGER REFERENCES jobs(id),
    retry_count           INTEGER NOT NULL DEFAULT 0,
    next_retry_at         TEXT,
    last_error            TEXT,
    captured_at           TEXT NOT NULL,
    updated_at            TEXT NOT NULL,
    UNIQUE(source, platform_job_id),
    UNIQUE(canonical_url)
);

CREATE INDEX IF NOT EXISTS idx_jobs_eval_queue ON jobs(eval_status, next_retry_at, captured_at);
CREATE INDEX IF NOT EXISTS idx_jobs_jd_sha256 ON jobs(jd_sha256);
CREATE INDEX IF NOT EXISTS idx_jobs_triage ON jobs(triage_status);

CREATE TABLE IF NOT EXISTS evaluations (
    id                        INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id                    INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    profile_sha256            TEXT NOT NULL,
    prompt_version            TEXT NOT NULL,
    provider                  TEXT NOT NULL,
    model                     TEXT NOT NULL,
    tier                      TEXT NOT NULL CHECK (tier IN ('Strong Match','Stretch / Ambiguous','Hard Reject')),
    rejection_reason          TEXT,
    matched_skills_json       TEXT NOT NULL,
    filtered_out_skills_json  TEXT NOT NULL,
    missing_keywords_json     TEXT NOT NULL,
    bullet_suggestions_json   TEXT NOT NULL,
    grounding_warning         INTEGER NOT NULL DEFAULT 0,
    input_tokens              INTEGER NOT NULL,
    output_tokens             INTEGER NOT NULL,
    latency_ms                INTEGER NOT NULL,
    evaluated_at              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cv_blobs (
    sha256            TEXT PRIMARY KEY,
    original_filename TEXT NOT NULL,
    size_bytes        INTEGER NOT NULL,
    storage_path      TEXT NOT NULL,
    uploaded_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS job_applications (
    job_id      INTEGER PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    cv_sha256   TEXT NOT NULL REFERENCES cv_blobs(sha256),
    applied_at  TEXT NOT NULL,
    notes       TEXT
);
