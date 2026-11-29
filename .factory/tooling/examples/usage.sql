-- Load with .read in sqlite3 -readonly. All objects are connection-local.
CREATE TEMP VIEW factory_usage AS
WITH legacy_attempts AS (
    SELECT p.run_id, p.process, p.state_id, attempt.ordinal
    FROM process_runs p JOIN graph_document_fields attempts
         ON attempts.document_id=p.state_id AND attempts.parent=0 AND attempts.name='attempts'
    JOIN graph_document_fields role ON role.document_id=p.state_id AND role.parent=attempts.ordinal
    JOIN graph_document_fields attempt ON attempt.document_id=p.state_id AND attempt.parent=role.ordinal
    WHERE NOT EXISTS (SELECT 1 FROM graph_document_fields a WHERE a.document_id=p.state_id
                      AND a.parent=0 AND a.name='usage_archive' AND a.kind='str')
), legacy_receipts AS (
    SELECT a.run_id, a.process, dispatch.value AS dispatch, handle.value AS session,
           request.value AS request, total.value AS tokens, amount.value AS amount,
           currency.value AS currency,
           row_number() OVER (PARTITION BY a.run_id,handle.value,request.value
                              ORDER BY record.ordinal) AS delivery
    FROM legacy_attempts a
    JOIN graph_document_fields dispatch ON dispatch.document_id=a.state_id AND dispatch.parent=a.ordinal
         AND dispatch.name='dispatch'
    JOIN graph_document_fields handle ON handle.document_id=a.state_id AND handle.parent=a.ordinal
         AND handle.name='handle' AND handle.kind='str'
    JOIN graph_document_fields evidence ON evidence.document_id=a.state_id AND evidence.parent=a.ordinal
         AND evidence.name='evidence'
    JOIN graph_document_fields entry ON entry.document_id=a.state_id AND entry.parent=evidence.ordinal
    JOIN graph_document_fields record ON record.document_id=a.state_id AND record.parent=entry.ordinal
         AND record.name='usage'
    JOIN graph_document_fields session ON session.document_id=a.state_id AND session.parent=record.ordinal
         AND session.name='session' AND session.value=handle.value
    JOIN graph_document_fields request ON request.document_id=a.state_id AND request.parent=record.ordinal
         AND request.name='request'
    LEFT JOIN graph_document_fields total ON total.document_id=a.state_id AND total.parent=record.ordinal
         AND total.name='tokens'
    LEFT JOIN graph_document_fields charge ON charge.document_id=a.state_id AND charge.parent=record.ordinal
         AND charge.name='cost'
    LEFT JOIN graph_document_fields amount ON amount.document_id=a.state_id AND amount.parent=charge.ordinal
         AND amount.name='amount'
    LEFT JOIN graph_document_fields currency ON currency.document_id=a.state_id AND currency.parent=charge.ordinal
         AND currency.name='currency'
), native AS (
    SELECT a.run_id, 'implement' AS process, item.value AS item
    FROM artifacts a JOIN closed_runs r ON r.run_id=a.run_id
    JOIN artifact_blobs b ON b.sha256=a.sha256, json_each(CAST(b.body AS TEXT), '$.native') item
    WHERE a.kind='usage' AND a.path='.factory/memory/history/' || a.run_id || '/usage.acpx.json'
    UNION ALL
    SELECT p.run_id, p.process, item.value
    FROM process_runs p JOIN graph_document_fields f
         ON f.document_id=p.state_id AND f.parent=0 AND f.name='usage_archive' AND f.kind='str',
         json_each(f.value) item
    UNION ALL
    SELECT run_id, process, json_object('dispatch',dispatch,
           'receipt',json_object('session',session,'request',request,
                                 'cost',json_object('amount',amount,'currency',currency)),
           'counters',json_object('total_tokens',tokens))
    FROM legacy_receipts
    WHERE delivery=1 AND (tokens IS NOT NULL OR (amount IS NOT NULL AND currency IS NOT NULL))
), scopes AS (
    SELECT run_id, process, 'native' AS transport, item ->> '$.dispatch' AS dispatch_id,
           item ->> '$.receipt.session' AS session_key, item ->> '$.receipt.request' AS request_id,
           coalesce(item ->> '$.receipt.scope','request') AS scope,
           coalesce(item ->> '$.receipt.basis','unknown') AS basis,
           item ->> '$.receipt.provider' AS provider, item ->> '$.receipt.model' AS model,
           item ->> '$.receipt.cost.amount' AS observed_cost,
           item ->> '$.receipt.cost.currency' AS observed_currency,
           NULL AS observed_session_cost, item -> '$.counters' AS counters,
           item -> '$.receipt.usage' AS raw, item -> '$.receipt.previous_usage' AS baseline
    FROM native
    UNION ALL
    SELECT s.run_id, 'implement', 'acpx', NULL,
           json_array(s.session ->> '$.cwd', s.session ->> '$.connection', s.session ->> '$.name'),
           u.key, 'acpx_prompt',
           CASE WHEN n.value IS NULL THEN 'unknown' ELSE s.session ->> '$.usage_basis' END,
           NULL, NULL, NULL, NULL,
           CASE WHEN nullif(s.session ->> '$.cumulative_cost.currency', '') IS NOT NULL
                THEN s.session ->> '$.cumulative_cost.amount' END,
           n.value, u.value, NULL
    FROM acpx_session_records s JOIN json_each(s.session, '$.request_token_usage') u
    LEFT JOIN json_each(s.session, '$.normalized_usage') n ON n.key=u.key
)
SELECT run_id, process, transport, dispatch_id, session_key, request_id, scope, basis, provider, model,
       counters ->> '$.input_tokens' AS input_tokens,
       counters ->> '$.uncached_input_tokens' AS uncached_input_tokens,
       counters ->> '$.non_read_input_tokens' AS non_read_input_tokens,
       counters ->> '$.cache_read_input_tokens' AS cache_read_input_tokens,
       counters ->> '$.cache_creation_input_tokens' AS cache_creation_input_tokens,
       CASE WHEN transport='acpx' THEN raw ->> '$.cache_read_input_tokens'
            ELSE coalesce(counters ->> '$.reported_cache_read_input_tokens',
                          counters ->> '$.cache_read_input_tokens') END AS reported_cache_read_input_tokens,
       CASE WHEN transport='acpx' THEN raw ->> '$.cache_creation_input_tokens'
            ELSE coalesce(counters ->> '$.reported_cache_creation_input_tokens',
                          counters ->> '$.cache_creation_input_tokens') END AS reported_cache_creation_input_tokens,
       counters ->> '$.output_tokens' AS output_tokens,
       counters ->> '$.thought_tokens' AS thought_tokens,
       CASE WHEN transport='acpx' THEN raw ->> '$.total_tokens'
            ELSE counters ->> '$.total_tokens' END AS reported_total_tokens,
       counters ->> '$.derived_total_tokens' AS derived_total_tokens,
       observed_cost, observed_currency, observed_session_cost, raw, baseline
FROM scopes;

-- One explicit tariff per provider/model. NULL cache-write rate means writes
-- use the same rate as ordinary input. All rates are per million tokens.
CREATE TEMP TABLE factory_usage_rates (
    provider TEXT NOT NULL, model TEXT NOT NULL, currency TEXT NOT NULL CHECK(length(currency)>0),
    input_rate REAL NOT NULL CHECK(input_rate>=0),
    cache_read_rate REAL NOT NULL CHECK(cache_read_rate>=0),
    cache_write_rate REAL CHECK(cache_write_rate>=0),
    output_rate REAL NOT NULL CHECK(output_rate>=0),
    PRIMARY KEY(provider, model)
) STRICT;

-- ACPX prompts may span requests or models. Supply the actual provider/model
-- only when all counters in this exact prompt were billed at the same tariff.
CREATE TEMP TABLE factory_usage_acpx_models (
    run_id TEXT NOT NULL, session_key TEXT NOT NULL, request_id TEXT NOT NULL,
    provider TEXT NOT NULL, model TEXT NOT NULL,
    PRIMARY KEY(run_id,session_key,request_id)
) STRICT;

CREATE TEMP VIEW factory_usage_costs AS
WITH priced AS (
    SELECT u.*, coalesce(u.provider, binding.provider) AS billed_provider,
           coalesce(u.model, binding.model) AS billed_model,
           r.currency AS rate_currency,
           CASE WHEN r.cache_write_rate IS NULL THEN u.non_read_input_tokens*r.input_rate
                ELSE u.uncached_input_tokens*r.input_rate+u.cache_creation_input_tokens*r.cache_write_rate
           END + u.cache_read_input_tokens*r.cache_read_rate + u.output_tokens*r.output_rate AS millionths
    FROM factory_usage u LEFT JOIN factory_usage_acpx_models binding
         ON u.transport='acpx' AND (u.run_id,u.session_key,u.request_id)
            =(binding.run_id,binding.session_key,binding.request_id)
    LEFT JOIN factory_usage_rates r
         ON (coalesce(u.provider,binding.provider),coalesce(u.model,binding.model))=(r.provider,r.model)
)
SELECT run_id,process,transport,dispatch_id,session_key,request_id,scope,billed_provider,billed_model,
       CASE WHEN observed_cost IS NOT NULL THEN observed_cost
            WHEN observed_session_cost IS NULL THEN millionths/1000000.0 END AS amount,
       CASE WHEN observed_cost IS NOT NULL THEN observed_currency
            WHEN observed_session_cost IS NULL AND millionths IS NOT NULL THEN rate_currency END AS currency,
       CASE WHEN observed_cost IS NOT NULL THEN 'observed'
            WHEN observed_session_cost IS NOT NULL THEN 'observed_at_session'
            WHEN millionths IS NOT NULL THEN 'estimated' ELSE 'unavailable' END AS source
FROM priced
UNION ALL
SELECT run_id,'implement','acpx',NULL,json_array(cwd,connection,session_name),NULL,'session_cumulative',
       NULL,NULL,cost_amount,cost_currency,'observed'
FROM acpx_sessions WHERE cost_amount IS NOT NULL AND nullif(cost_currency,'') IS NOT NULL;
