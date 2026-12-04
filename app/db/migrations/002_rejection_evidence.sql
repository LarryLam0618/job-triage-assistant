-- Hard Reject verdicts must carry a verbatim JD quote; unverified rejects are downgraded.
ALTER TABLE evaluations ADD COLUMN rejection_evidence TEXT;
ALTER TABLE evaluations ADD COLUMN rejection_unverified INTEGER NOT NULL DEFAULT 0;
