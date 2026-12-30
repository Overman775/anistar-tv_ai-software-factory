-- Load with .read in sqlite3 -readonly. All objects are connection-local.
CREATE TEMP VIEW factory_usage AS
WITH scopes AS (
    SELECT a.run_id, 'implement' AS process, 'native' AS transport,
           item.value ->> '$.dispatch' AS dispatch_id,
           item.value ->> '$.receipt.session' AS session_key,
           item.value ->> '$.receipt.request' AS request_id,
           coalesce(item.value ->> '$.receipt.scope','request') AS scope,
           coalesce(item.value ->> '$.receipt.basis','unknown') AS basis,
           item.value ->> '$.receipt.provider' AS provider, item.value ->> '$.receipt.model' AS model,
           item.value ->> '$.receipt.cost.amount' AS observed_cost,
           item.value ->> '$.receipt.cost.currency' AS observed_currency,
           NULL AS observed_session_cost, item.value -> '$.counters' AS counters,
           item.value -> '$.receipt.usage' AS raw, item.value -> '$.receipt.previous_usage' AS baseline
    FROM artifacts a JOIN closed_runs r ON r.run_id=a.run_id
    JOIN artifact_blobs b ON b.sha256=a.sha256, json_each(CAST(b.body AS TEXT), '$.native') item
    WHERE a.kind='usage' AND a.path='.factory/memory/history/' || a.run_id || '/usage.acpx.json'
    UNION ALL
    SELECT p.run_id, p.process, 'native', item.value ->> '$.dispatch',
           item.value ->> '$.session', item.value ->> '$.request',
           item.value ->> '$.scope', item.value ->> '$.basis',
           item.value ->> '$.provider', item.value ->> '$.model',
           item.value ->> '$.cost.amount', item.value ->> '$.cost.currency',
           NULL, item.value -> '$.counters',
           json_extract(item.value,'$.raw'), json_extract(item.value,'$.baseline')
    FROM process_runs p JOIN graph_documents d ON d.id=p.state_id AND d.kind='process-state',
         json_each(d.payload, '$.usage_archive') item
    WHERE json_type(d.payload, '$.usage_archive')='array'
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

-- Coverage issues in the standalone process calculation, including gaps without a measured row.
CREATE TEMP VIEW factory_usage_gaps AS
SELECT p.run_id, p.process, gap.value AS gap
FROM process_runs p JOIN graph_documents d ON d.id=p.state_id AND d.kind='process-state',
     json_each(d.payload, '$.usage_gaps') gap
WHERE json_type(d.payload, '$.usage_gaps')='array';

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
