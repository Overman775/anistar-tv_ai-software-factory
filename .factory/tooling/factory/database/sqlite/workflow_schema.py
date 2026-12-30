"""Current workflow store layout, shared with the dependency-free setup preflight."""


def _metadata_bytes(columns: str) -> str:
    """Store the byte cost while writing, before a reader loads any text."""
    size = " + ".join(f"coalesce(length(CAST({column} AS BLOB)),0)" for column in columns.split())
    return f"metadata_bytes INTEGER GENERATED ALWAYS AS ({size}) STORED"


PROCESS_SCHEMA = f"""
CREATE TABLE process_runs (
    run_id TEXT PRIMARY KEY, process TEXT NOT NULL CHECK({{process_scope}}),
    {_metadata_bytes("subject_id definitions_id handlers_id")},
    subject_id TEXT NOT NULL REFERENCES graph_documents, definitions_id TEXT NOT NULL REFERENCES graph_documents,
    handlers_id TEXT NOT NULL REFERENCES graph_documents, state_id TEXT NOT NULL REFERENCES graph_documents,
    revision INTEGER NOT NULL, closed INTEGER NOT NULL CHECK(closed IN (0,1))
) STRICT;
CREATE TABLE process_transitions (
    run_id TEXT NOT NULL REFERENCES process_runs, revision INTEGER NOT NULL,
    {_metadata_bytes("request_id command event result_id state_id")},
    request_id TEXT NOT NULL, command TEXT NOT NULL, event TEXT NOT NULL,
    result_id TEXT NOT NULL REFERENCES graph_documents, state_id TEXT NOT NULL REFERENCES graph_documents,
    PRIMARY KEY(run_id,revision), UNIQUE(run_id,request_id)
) STRICT;
"""

WORKFLOW_SCHEMA = f"""
CREATE TABLE runs (
    run_id TEXT PRIMARY KEY NOT NULL,
    {_metadata_bytes("workspace summary project_id sha256 teacher_seed_id collection_binding")},
    status TEXT NOT NULL CHECK(status IN ('active','completed','cancelled')),
    revision INTEGER NOT NULL, workspace TEXT NOT NULL, summary TEXT, project_id TEXT,
    otlp_eligible INTEGER NOT NULL DEFAULT 0 CHECK (otlp_eligible IN (0, 1)),
    current INTEGER NOT NULL CHECK (current IN (0, 1)),
    sha256 TEXT,
    origin TEXT NOT NULL CHECK(origin IN ('direct','managed')),
    teacher_seed_id TEXT REFERENCES graph_documents(id),
    collection_binding TEXT CHECK(collection_binding IS NULL OR
        (origin='managed' AND length(collection_binding)=64 AND collection_binding NOT GLOB '*[^0-9a-f]*')),
    source_collection INTEGER NOT NULL DEFAULT 0 CHECK(source_collection IN (0,1)
        AND (source_collection=0 OR collection_binding IS NOT NULL)),
    accepted_collection INTEGER CHECK(accepted_collection IS NULL OR
        (origin='managed' AND accepted_collection IN (0,1)))
) STRICT;
CREATE UNIQUE INDEX one_current_run ON runs(current) WHERE current = 1;
CREATE INDEX closed_run_hashes ON runs(run_id, sha256) WHERE sha256 IS NOT NULL;

CREATE TABLE workflow_definitions (
    run_id TEXT NOT NULL REFERENCES runs ON DELETE CASCADE,
    {_metadata_bytes("graph_id yaml sha256")},
    graph_id TEXT NOT NULL, yaml TEXT NOT NULL, sha256 TEXT NOT NULL,
    PRIMARY KEY(run_id,graph_id)
) STRICT;

CREATE TABLE sealed_artifacts (
    run_id TEXT NOT NULL REFERENCES runs ON DELETE CASCADE,
    {_metadata_bytes("path kind node_id dispatch_id sha256 document_id")},
    path TEXT NOT NULL,
    kind TEXT NOT NULL,node_id TEXT,dispatch_id TEXT,sha256 TEXT NOT NULL,document_id TEXT,
    PRIMARY KEY(run_id,path)
) STRICT;
CREATE INDEX sealed_artifacts_by_run ON sealed_artifacts(run_id);
CREATE TABLE graph_steps (
    run_id TEXT NOT NULL REFERENCES runs ON DELETE CASCADE,
    {_metadata_bytes("node_id task stage agent")},
    node_id TEXT NOT NULL, ordinal INTEGER NOT NULL, task TEXT NOT NULL, stage TEXT NOT NULL,
    agent TEXT, PRIMARY KEY(run_id,node_id), UNIQUE(run_id,ordinal)
) STRICT;
CREATE TABLE graph_edges (
    run_id TEXT NOT NULL,
    {_metadata_bytes("node_id predecessor")},
    node_id TEXT NOT NULL, ordinal INTEGER NOT NULL, predecessor TEXT NOT NULL,
    PRIMARY KEY(run_id,node_id,ordinal),
    FOREIGN KEY(run_id,node_id) REFERENCES graph_steps ON DELETE CASCADE,
    FOREIGN KEY(run_id,predecessor) REFERENCES graph_steps
) STRICT;
CREATE INDEX graph_edges_by_run ON graph_edges(run_id);
CREATE TABLE graph_attempts (
    run_id TEXT NOT NULL REFERENCES runs ON DELETE CASCADE,
    {_metadata_bytes("node_id status dispatch_id profile pool handle role")},
    node_id TEXT NOT NULL, ordinal INTEGER NOT NULL, status TEXT NOT NULL, attempt INTEGER NOT NULL,
    dispatch_id TEXT, profile TEXT, pool TEXT, handle TEXT, role TEXT,
    PRIMARY KEY(run_id,node_id), UNIQUE(run_id,dispatch_id),
    FOREIGN KEY(run_id,node_id) REFERENCES graph_steps ON DELETE CASCADE
) STRICT;

CREATE TABLE graph_collections (
    run_id TEXT NOT NULL REFERENCES runs ON DELETE CASCADE,
    {_metadata_bytes("domain name shape")},
    domain TEXT NOT NULL, name TEXT NOT NULL, shape TEXT NOT NULL,
    PRIMARY KEY(run_id,domain,name)
) STRICT;
CREATE TABLE graph_records (
    id INTEGER PRIMARY KEY, run_id TEXT NOT NULL,
    {_metadata_bytes("domain collection name")},
    domain TEXT NOT NULL, collection TEXT NOT NULL,
    name TEXT NOT NULL, ordinal INTEGER NOT NULL, sha256 BLOB NOT NULL,
    FOREIGN KEY(run_id,domain,collection) REFERENCES graph_collections ON DELETE CASCADE,
    UNIQUE(run_id,domain,collection,name)
) STRICT;
CREATE INDEX graph_ledger_ordinals ON graph_records(run_id, ordinal)
    WHERE domain='run' AND collection='events';
CREATE INDEX graph_records_by_run ON graph_records(run_id);
CREATE TABLE graph_fields (
    record_id INTEGER NOT NULL REFERENCES graph_records ON DELETE CASCADE,
    {_metadata_bytes("name value")},
    ordinal INTEGER NOT NULL, parent INTEGER NOT NULL, name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('map','list','str','int','bool','null','float')),
    value ANY,
    PRIMARY KEY(record_id,ordinal)
) STRICT;

CREATE VIEW closed_runs AS
    SELECT r.run_id,r.status,r.summary FROM runs AS r
    WHERE r.status IN ('completed','cancelled') AND r.sha256 IS NOT NULL AND (
        r.origin='direct' OR EXISTS (
            SELECT 1 FROM isolated_runs AS i
            JOIN graph_documents AS d ON d.id=i.result_id
            JOIN isolated_project AS p ON p.singleton=1
            WHERE i.run_id=r.run_id AND d.kind='result-receipt'
              AND json_extract(d.payload,'$.owner.controller_id')=p.project_id
              AND json_extract(i.record,'$.profile_id')=r.project_id
              AND json_extract(d.payload,'$.owner.project_id')=r.project_id
              AND json_extract(d.payload,'$.owner.run_id')=r.run_id
              AND json_extract(d.payload,'$.evidence.kind')='journal'
              AND json_extract(d.payload,'$.evidence.seal')=r.sha256
        )
    );
CREATE VIEW closed_steps AS
    SELECT s.run_id,s.node_id,s.status,s.attempt,a.path AS report_path
    FROM graph_attempts s JOIN closed_runs r USING(run_id)
    LEFT JOIN artifacts a ON a.run_id=s.run_id AND a.dispatch_id=s.dispatch_id AND a.kind='report';
CREATE VIEW closed_attempts AS
    SELECT a.run_id,a.dispatch_id,a.node_id,a.path AS report_path,a.sha256
    FROM artifacts a JOIN closed_runs r USING(run_id) WHERE a.kind='report';

CREATE TABLE artifact_blobs (
    sha256 TEXT NOT NULL UNIQUE,
    body BLOB NOT NULL
);
CREATE TABLE artifacts (
    artifact_id INTEGER PRIMARY KEY,
    {_metadata_bytes("path kind node_id dispatch_id sha256 document_id")},
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL CHECK(ordinal >= 0),
    path TEXT NOT NULL,
    kind TEXT NOT NULL,
    sha256 TEXT NOT NULL REFERENCES artifact_blobs(sha256),
    node_id TEXT,
    dispatch_id TEXT,
    document_id TEXT REFERENCES graph_documents(id),
    UNIQUE (run_id, path),
    UNIQUE (run_id, ordinal)
);
CREATE INDEX artifacts_by_dispatch ON artifacts(run_id, dispatch_id, kind);
CREATE VIEW acpx_session_records AS
    SELECT a.run_id, json_extract(CAST(b.body AS TEXT), '$.project_id') AS project_id,
           s.value AS session
    FROM artifacts a JOIN closed_runs r ON r.run_id=a.run_id
    JOIN artifact_blobs b ON b.sha256=a.sha256,
         json_each(CAST(b.body AS TEXT), '$.sessions') s
    WHERE a.kind='usage' AND a.path='.factory/memory/history/' || a.run_id || '/usage.acpx.json';
CREATE VIEW acpx_sessions AS
    SELECT run_id, project_id, session ->> '$.connection' AS connection,
           session ->> '$.cwd' AS cwd, session ->> '$.name' AS session_name,
           session ->> '$.collection' AS collection, session ->> '$.acpx_record_id' AS acpx_record_id,
           session ->> '$.acp_session_id' AS acp_session_id,
           session ->> '$.agent_session_id' AS agent_session_id,
           session ->> '$.cumulative_cost.amount' AS cost_amount,
           session ->> '$.cumulative_cost.currency' AS cost_currency
    FROM acpx_session_records;
CREATE VIEW acpx_attempts AS
    SELECT run_id, session ->> '$.connection' AS connection, session ->> '$.cwd' AS cwd,
           session ->> '$.name' AS session_name, a.value ->> '$.node_id' AS node_id,
           a.value ->> '$.dispatch_id' AS dispatch_id, a.value ->> '$.agent' AS agent,
           a.value ->> '$.role' AS role, a.value ->> '$.harness' AS harness,
           a.value ->> '$.requested_model' AS requested_model,
           a.value ->> '$.requested_effort' AS requested_effort,
           a.value ->> '$.effective_model' AS effective_model
    FROM acpx_session_records, json_each(session, '$.attempts') a;
CREATE VIEW acpx_request_usage AS
    SELECT run_id, session ->> '$.connection' AS connection, session ->> '$.cwd' AS cwd,
           session ->> '$.name' AS session_name, u.key AS request_id,
           u.value ->> '$.input_tokens' AS input_tokens, u.value ->> '$.output_tokens' AS output_tokens,
           u.value ->> '$.cache_read_input_tokens' AS cache_read_input_tokens,
           u.value ->> '$.cache_creation_input_tokens' AS cache_creation_input_tokens,
           u.value ->> '$.thought_tokens' AS thought_tokens, u.value ->> '$.total_tokens' AS total_tokens
    FROM acpx_session_records, json_each(session, '$.request_token_usage') u;
CREATE TABLE packet_deliveries (
    artifact_id INTEGER NOT NULL REFERENCES artifacts(artifact_id) ON DELETE CASCADE,
    {_metadata_bytes("recipient source_hash revision")},
    recipient TEXT NOT NULL CHECK (length(recipient) > 0),
    source_hash TEXT NOT NULL,
    revision TEXT NOT NULL,
    served INTEGER NOT NULL,
    acknowledged INTEGER NOT NULL,
    CHECK (acknowledged >= 0 AND served - acknowledged BETWEEN 0 AND 1),
    PRIMARY KEY (artifact_id, recipient)
) STRICT;
CREATE INDEX packet_deliveries_by_artifact ON packet_deliveries(artifact_id);

CREATE TABLE lesson_searches (
    id INTEGER PRIMARY KEY,
    {_metadata_bytes("at node_id dispatch_id status query_sha256 error_type")},
    at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    run_id TEXT REFERENCES runs(run_id) ON DELETE CASCADE,
    node_id TEXT, dispatch_id TEXT,
    elapsed_ms INTEGER NOT NULL CHECK(elapsed_ms >= 0),
    status TEXT NOT NULL CHECK(status IN ('hit','miss','error')),
    query_sha256 TEXT NOT NULL,
    error_type TEXT,
    source_collection INTEGER NOT NULL DEFAULT 0 CHECK(source_collection IN (0,1)
        AND (source_collection=0 OR run_id IS NOT NULL)),
    CHECK ((run_id IS NULL) = (dispatch_id IS NULL) AND (run_id IS NULL) = (node_id IS NULL))
) STRICT;
CREATE INDEX lesson_searches_by_run ON lesson_searches(run_id,dispatch_id,id);
CREATE TABLE lesson_hits (
    search_id INTEGER NOT NULL REFERENCES lesson_searches ON DELETE CASCADE, ordinal INTEGER NOT NULL,
    {_metadata_bytes("lesson_id scope revision")},
    lesson_id TEXT NOT NULL, scope TEXT NOT NULL, revision TEXT NOT NULL,
    PRIMARY KEY(search_id,ordinal)
) STRICT;
CREATE TABLE lesson_search_evidence (
    search_id INTEGER PRIMARY KEY REFERENCES lesson_searches(id) ON DELETE CASCADE,
    {_metadata_bytes("query catalog_sha256")},
    query TEXT NOT NULL CHECK(length(query) BETWEEN 1 AND 512),
    catalog_sha256 TEXT NOT NULL
) STRICT;
CREATE TABLE report_lessons (
    report_id INTEGER NOT NULL REFERENCES artifacts ON DELETE CASCADE,
    {_metadata_bytes("lesson_id revision result outcome")},
    lesson_id TEXT NOT NULL, revision TEXT NOT NULL, result TEXT NOT NULL, outcome TEXT NOT NULL,
    PRIMARY KEY(report_id,lesson_id,revision)
) STRICT;
CREATE INDEX report_lessons_by_report ON report_lessons(report_id);
CREATE VIEW lesson_applications AS
    SELECT a.artifact_id AS report_id,a.run_id,a.node_id,a.dispatch_id,a.path AS report_path,
        l.outcome AS report_outcome,l.lesson_id,l.revision,l.result,
        (SELECT max(s.id) FROM lesson_searches s JOIN lesson_hits h ON h.search_id=s.id
         WHERE s.run_id=a.run_id AND s.dispatch_id=a.dispatch_id AND h.lesson_id=l.lesson_id
         AND h.revision=l.revision) AS search_id
    FROM report_lessons l JOIN artifacts a ON a.artifact_id=l.report_id;

CREATE TABLE teacher_jobs (
    id TEXT PRIMARY KEY NOT NULL,
    kind TEXT NOT NULL, incident TEXT NOT NULL, source TEXT NOT NULL,
    operation TEXT NOT NULL, observation TEXT NOT NULL, checkout TEXT, user_instructions TEXT NOT NULL,
    user_sha256 TEXT, delete_target TEXT, edit_target TEXT, cancelled_by TEXT, waiting_for TEXT,
    resolution TEXT, done INTEGER NOT NULL CHECK(done IN (0,1)),
    otlp_eligible INTEGER NOT NULL DEFAULT 0 CHECK (otlp_eligible IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
) STRICT;
CREATE TABLE teacher_fields (
    job_id TEXT NOT NULL REFERENCES teacher_jobs ON DELETE CASCADE, ordinal INTEGER NOT NULL,
    parent INTEGER NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL, value ANY,
    PRIMARY KEY(job_id,ordinal)
) STRICT, WITHOUT ROWID;
CREATE INDEX open_jobs ON teacher_jobs(id) WHERE done = 0;
CREATE TABLE telemetry_feed (
    seq INTEGER PRIMARY KEY, event_id TEXT NOT NULL DEFAULT (lower(hex(randomblob(16)))),
    kind TEXT NOT NULL, ref TEXT NOT NULL, at TEXT NOT NULL, eligible INTEGER NOT NULL DEFAULT 0 CHECK (eligible IN (0, 1)), UNIQUE(kind,ref)
) STRICT;
CREATE TABLE telemetry_offsets (
    receiver TEXT PRIMARY KEY,
    seq INTEGER NOT NULL CHECK(seq >= 0),
    span_offset INTEGER NOT NULL DEFAULT 0 CHECK(span_offset >= 0),
    pending_digest TEXT CHECK(pending_digest IS NULL OR
        (length(pending_digest) = 64 AND pending_digest NOT GLOB '*[^0-9a-f]*')),
    CHECK(span_offset = 0 OR pending_digest IS NOT NULL)
) STRICT;
CREATE TABLE history_bindings (
    run_id TEXT PRIMARY KEY NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    target TEXT NOT NULL
);
CREATE TABLE case_index_state (
    run_id TEXT PRIMARY KEY,
    indexed_sha256 TEXT NOT NULL
) WITHOUT ROWID;
CREATE VIRTUAL TABLE cases USING fts5(
    title, body, run UNINDEXED, task UNINDEXED, node UNINDEXED, dispatch UNINDEXED, branch UNINDEXED,
    workspace UNINDEXED, tokenize='porter unicode61'
);

"""

DOCUMENT_SCHEMA = f"""
CREATE TABLE graph_documents (
    id TEXT PRIMARY KEY,
    {_metadata_bytes("id kind payload")},
    kind TEXT NOT NULL,
    payload TEXT NOT NULL CHECK(json_valid(payload))
) STRICT;
"""

ISOLATED_RUNS_SCHEMA = """
CREATE TABLE isolated_runs (
    seq INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL UNIQUE,
    request_key TEXT NOT NULL UNIQUE,
    result_id TEXT REFERENCES graph_documents(id),
    next_fact INTEGER NOT NULL DEFAULT 0 CHECK(typeof(next_fact)='integer' AND next_fact>=0),
    record TEXT NOT NULL CHECK (
        json_valid(record)
        AND json_type(record, '$.archive') IS NULL
        AND json_type(record, '$.archive_sha256') IS NULL
    ),
    reserved INTEGER GENERATED ALWAYS AS (json_extract(record, '$.reserved')) STORED NOT NULL,
    finished_at REAL GENERATED ALWAYS AS (json_extract(record, '$.finished_at')) STORED,
    CHECK (reserved IN (0, 1) AND (finished_at IS NULL OR reserved = 0))
);
CREATE INDEX isolated_runs_open ON isolated_runs(seq) WHERE finished_at IS NULL;
CREATE TABLE incoming_artifacts (
    run_id TEXT NOT NULL REFERENCES isolated_runs(run_id),
    ordinal INTEGER NOT NULL CHECK(ordinal >= 0),
    path TEXT NOT NULL, kind TEXT NOT NULL,
    node_id TEXT, dispatch_id TEXT, document_id TEXT,
    sha256 TEXT NOT NULL REFERENCES artifact_blobs(sha256),
    PRIMARY KEY(run_id,ordinal), UNIQUE(run_id,path)
) STRICT, WITHOUT ROWID;
CREATE TABLE isolated_project (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    project_id TEXT NOT NULL
) STRICT;
CREATE TABLE run_observations (
    seq INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES isolated_runs(run_id),
    source_id TEXT NOT NULL,
    cursor TEXT NOT NULL UNIQUE,
    payload TEXT NOT NULL CHECK (json_valid(payload)),
    UNIQUE(run_id, source_id)
) STRICT;
CREATE INDEX run_observations_order ON run_observations(run_id, seq);
CREATE TABLE run_answer_commands (
    run_id TEXT NOT NULL REFERENCES isolated_runs(run_id),
    question_id TEXT NOT NULL,
    command_id TEXT NOT NULL UNIQUE,
    dispatch_id TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    answer TEXT NOT NULL,
    authorize_failure INTEGER NOT NULL CHECK(authorize_failure IN (0,1)),
    state TEXT NOT NULL CHECK(state IN ('recorded','unknown','accepted','rejected')),
    reason TEXT,
    PRIMARY KEY(run_id, question_id)
) STRICT, WITHOUT ROWID;
CREATE TABLE isolated_hosts (
    server TEXT PRIMARY KEY NOT NULL,
    host_limit INTEGER CHECK(host_limit>0),
    bad_limit INTEGER NOT NULL DEFAULT 0 CHECK(bad_limit IN (0,1)),
    draining INTEGER NOT NULL DEFAULT 0 CHECK(draining IN (0,1)),
    generation INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE TABLE worker_requests (
    seq INTEGER PRIMARY KEY,
    dispatch_id TEXT NOT NULL UNIQUE,
    run_id TEXT NOT NULL,
    pool TEXT NOT NULL,
    source TEXT NOT NULL CHECK(source IN ('shared','isolated')),
    requested_at REAL NOT NULL,
    granted_at REAL,
    released_at REAL,
    ready INTEGER NOT NULL DEFAULT 1 CHECK(ready IN (0,1)),
    status TEXT NOT NULL DEFAULT 'waiting'
        CHECK(status IN ('waiting','granted','attached','released'))
) STRICT;
CREATE INDEX worker_pool_queue ON worker_requests(pool,seq) WHERE status='waiting';
"""

SCHEMA = (
    PROCESS_SCHEMA.format(process_scope="process != 'code-review'")
    + WORKFLOW_SCHEMA
    + DOCUMENT_SCHEMA
    + ISOLATED_RUNS_SCHEMA
)
REVIEW_SCHEMA = PROCESS_SCHEMA.format(process_scope="process = 'code-review'") + DOCUMENT_SCHEMA
