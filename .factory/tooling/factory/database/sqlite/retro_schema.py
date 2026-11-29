"""Single supported layout for the persistent Retro registry."""

DATABASE = ".factory/memory/retro.sqlite3"
NAME = "retro registry"
SCHEMA = """
CREATE TABLE retro_assignments(
    dispatch TEXT PRIMARY KEY, document TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1))
);
CREATE TABLE retro_findings(
    finding_id TEXT PRIMARY KEY, variant TEXT NOT NULL, process TEXT NOT NULL,
    operation TEXT NOT NULL, condition TEXT NOT NULL, symptom TEXT NOT NULL,
    status TEXT NOT NULL, revision INTEGER NOT NULL CHECK(revision>=1),
    last_observed TEXT NOT NULL, decision TEXT
);
CREATE INDEX retro_findings_scope ON retro_findings(variant, process, status, decision);
CREATE VIRTUAL TABLE retro_terms USING fts5(
    finding_id UNINDEXED, operation, condition, symptom, tokenize='porter unicode61'
);
CREATE TABLE retro_observations(
    observation_id TEXT PRIMARY KEY, variant TEXT NOT NULL, source_id TEXT NOT NULL,
    episode TEXT NOT NULL, content_sha256 TEXT NOT NULL,
    finding_id TEXT NOT NULL REFERENCES retro_findings(finding_id),
    document TEXT NOT NULL, UNIQUE(variant, source_id, episode)
);
CREATE INDEX retro_observations_finding ON retro_observations(finding_id);
CREATE TABLE retro_receipts(
    variant TEXT NOT NULL, dispatch TEXT NOT NULL, content_sha256 TEXT NOT NULL,
    document TEXT NOT NULL, PRIMARY KEY(variant, dispatch)
);
CREATE TABLE retro_attempts(
    attempt_id TEXT PRIMARY KEY, finding_id TEXT NOT NULL REFERENCES retro_findings(finding_id),
    status TEXT NOT NULL, document TEXT NOT NULL
);
CREATE INDEX retro_attempts_finding ON retro_attempts(finding_id);
CREATE UNIQUE INDEX retro_active_attempt ON retro_attempts(finding_id) WHERE status='active';
CREATE TABLE retro_reservations(
    finding_id TEXT NOT NULL REFERENCES retro_findings(finding_id), run_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL REFERENCES retro_attempts(attempt_id), PRIMARY KEY(finding_id, run_id)
);
CREATE TABLE retro_attempt_updates(
    attempt_id TEXT NOT NULL REFERENCES retro_attempts(attempt_id), request_id TEXT NOT NULL,
    content_sha256 TEXT NOT NULL, result TEXT NOT NULL, PRIMARY KEY(attempt_id, request_id)
);
CREATE TABLE retro_decisions(
    finding_id TEXT NOT NULL REFERENCES retro_findings(finding_id), request_id TEXT NOT NULL,
    document TEXT NOT NULL, result TEXT NOT NULL, PRIMARY KEY(finding_id, request_id)
);
"""
