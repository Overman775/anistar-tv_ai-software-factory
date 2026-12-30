# Worker usage and cost

In a prepared source checkout, for standalone or authorized manual report submission, attach a UTF-8 JSON list of measurements when the coordinator submits the report of
a bound native worker. Read amounts from the same session and identify each
provider request or bounded worker turn once. One of `usage`, legacy `tokens`,
or observed `cost` must carry a measurement. Keep a known zero as zero and omit
missing counters. Every receipt must name the bound `session`.

```sh
.factory/tooling/bin/cli workflow finish NODE REPORT_ID --usage-file usage.json
.factory/tooling/bin/cli meta-retro run report --run RUN --dispatch TICKET --handle SESSION --request KEY --report retro.json --usage-file usage.json
.factory/tooling/bin/cli self-improvement run report --run RUN --dispatch TICKET --handle SESSION --request KEY --report retro.json --usage-file usage.json
```

For the self-improvement selection Judge, use its report payload with `--payload`
and attach the measured usage with the same option.

```json
[
  {
    "session": "bound-worker-session",
    "request": "provider-response-id",
    "basis": "codex",
    "provider": "provider-that-served-this-request",
    "model": "model-that-served-this-request",
    "usage": {
      "input_tokens": 100,
      "cached_input_tokens": 35,
      "cache_write_input_tokens": 5,
      "output_tokens": 20,
      "reasoning_output_tokens": 6,
      "total_tokens": 120
    }
  }
]
```

`provider` and `model` are optional. Supply the serving identity when known.
An optional `cost` object has the observed `amount` and `currency` for this
request or turn. Session-wide or cumulative billed cost cannot be attached
to an individual request. The default `scope` is `request`. A provider
measurement scoped to the full turn can use `scope: "turn"`. For cumulative
native counters, attach `previous_usage` immediately before that same turn
and `usage` after it. Use the same session and basis for both snapshots.
Only counters present in both snapshots can be differenced. Keep one
non-overlapping set of cumulative windows, with the total or both input and
output counters at shared boundaries. Replaying a measurement with the same
session and request/turn ID does not multiply usage.

For a selected Codex 0.172.0 rollout, extract the bound thread's own
`token_usage_record` messages. The following example reads only the filename
you supply as `bound_rollout`. It keeps the response ID and reported numeric
usage. It omits optional zeros that Codex may have filled when the upstream
field was absent. If an upstream measurement confirms zero, it can be
included directly in the receipt. The rollout does not establish the
serving model, provider, or cost.

```sh
jq -cs --arg thread "$bound_thread" '
  [ .[] | select(.type == "token_usage_record" and .payload.thread_id == $thread)
    | .payload
    | {session:$thread, request:.response_id, basis:"codex",
       usage:(.usage | del((.cached_input_tokens | select(. == 0)),
                           (.cache_write_input_tokens | select(. == 0)),
                           (.reasoning_output_tokens | select(. == 0))))} ]
' "$bound_rollout" > usage.json
```

The factory does not discover host session files. Bind the provider thread
as the worker handle. The usage in Codex `turn.completed` is a cumulative
thread snapshot, including after resume. Claude Code reports may contain both
turn measurements and session-wide model or cost aggregates. Use the Claude
per-request `usage` or explicitly bounded per-turn counters for the receipt.
[Codex response records](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/protocol/src/protocol.rs#L2621-L2643) · [Codex CLI snapshots](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/exec/src/event_processor_with_jsonl_output.rs#L120-L130) · [Claude cache usage fields](https://platform.claude.com/docs/en/build-with-claude/prompt-caching#how-do-i-calculate-total-input-tokens-from-the-usage-fields)

## Coverage and scope

| Basis | Input and output |
| --- | --- |
| `codex`, `otel` | Input includes cache reads and writes. Output includes reasoning where counted. Ordinary input is inclusive input less both cache buckets. If writes are unknown, the non-read remainder can still be known. |
| `claude` | Input is ordinary input. Add the read and creation counters for inclusive input. Output includes generated reasoning where counted. |
| `unknown` | The source's counters are retained under reported fields. A reported total stays visible. |
| ACPX `opencode-acp-usage-v1` | OpenCode 2.2.6 and 2.2.7 return disjoint prompt input, output, reasoning, cache reads and cache writes. A valid total confirms the layout. Omitted optional counters are zero in these versions. |

When both inclusive input and output are known, `derived_total_tokens` gives
their sum for receipts without a directly reported total. Reported and derived
totals have separate fields. `status.usage` in Retro and self-improvement reports
the observed sum per field, the number of observations contributing to that
field, and the measured and total dispatch counts where known. A partial sum is
coverage of the available evidence. The cycle, Implement child and paired
Lab trial budget are separate scopes.
For a generic ACPX bridge, raw counters count toward field coverage. The
original values remain visible per prompt. A raw total with unverified scope
does not contribute to the combined scoped token sum.

Ordinary workflows capture the latest ACPX record for each bound session.
The raw request ID denotes an ACPX prompt, which can include several
provider calls. The session's latest actual cost has session scope.
Context-window occupancy is separate from spending. The shipped OpenCode
connection declares `acpx.connections.opencode.usage_basis: opencode-acp-usage-v1`.
Keep that setting for a bridge with a verified compatible layout. Other bridges and malformed
or incomplete layout matches keep raw counters. Standalone graphs collect
the explicit native receipt; their ordinary Implement child uses the workflow
archive for ACPX.
[ACPX reducer](https://github.com/openclaw/acpx/blob/e6a5e1751ec9cc8ed563bba8e0f0358f4181acbf/src/session/conversation-reducer.ts#L430-L461) · [OpenCode 2.2.7 mapping](https://github.com/anomalyco/opencode/blob/v2.2.7/packages/cli/src/acp/translate.ts#L150-L166) · [OpenTelemetry usage conventions](https://opentelemetry.io/docs/specs/semconv/registry/attributes/gen-ai/)

```sh
.factory/tooling/bin/cli telemetry show --run RUN --json
.factory/tooling/bin/cli meta-retro run status --run RUN --json
.factory/tooling/bin/cli self-improvement run status --run RUN --json
```

`telemetry show` reads the local database. Eligible production workflows
queue usage at archive. Eligible standalone Retro and self-improvement
queue native receipts once at terminal commit. The existing OTLP switch
must allow collection throughout each run. The exported spans contain
numeric measurements and scope identifiers. Raw receipt files and estimated
costs stay local.

## Query and estimate usage

Use the scoped calculation for authoritative billing scope and coverage:

```sh
factory runs usage RUN_ID --json
```

It selects the accepted run and exact applicable evidence, counts one physical
measurement once across session/attempt links, and reports token coverage gaps
and separate currencies. A session total cannot be attributed to individual
attempts without a measured allocation. Do not infer totals or coverage from
raw SQL rows.

SQL exposes the retained Implement, ACPX, and standalone source rows. In a
source checkout, open the project database read-only and load the view:

```sh
sqlite3 -readonly .factory/memory/workflow.sqlite3
```

```sql
.read .factory/tooling/examples/usage.sql
.headers on
SELECT process, transport, request_id, scope, uncached_input_tokens,
       cache_read_input_tokens, cache_creation_input_tokens,
       reported_cache_read_input_tokens, reported_cache_creation_input_tokens,
       output_tokens, reported_total_tokens, derived_total_tokens
FROM factory_usage WHERE run_id = 'RUN_ID';

INSERT INTO factory_usage_rates
VALUES ('serving-provider', 'serving-model', 'USD', 3.0, 0.4, 4.0, 12.0);

SELECT process, transport, request_id, scope, amount, currency, source
FROM factory_usage_costs WHERE run_id = 'RUN_ID';
```

The example builds connection-local views over current closed run artifacts,
ACPX session records, and standalone `usage_archive` documents. Raw counters
and row-level observed or optional tariff estimates help inspect individual
evidence. They are not authoritative scoped totals or coverage. A measured
amount takes precedence for its row; rows with missing provider/model or
ambiguous tariff stay unavailable. `NULL` means unmeasured. A session-level
charge is not allocated to each attempt, and joins can repeat it. Installed
projects should use `factory runs usage`, which resolves the selected project
store and applies the authoritative de-duplication and coverage rules.

For ACPX prompts, SQL does not infer the serving model. An optional tariff
estimate requires an independently confirmed common provider and model for
every call represented by that prompt. Bind only the exact prompt row:

```sql
SELECT session_key, request_id FROM factory_usage
WHERE run_id = 'RUN_ID' AND transport = 'acpx';
INSERT INTO factory_usage_acpx_models
VALUES ('RUN_ID', 'SESSION_KEY_FROM_QUERY', 'PROMPT_ID', 'serving-provider', 'serving-model');
```

Rates are money per million tokens, in order: ordinary input, cache reads,
cache writes, inclusive output. Use a `NULL` write rate only when the tariff
charges writes at the ordinary input rate. Do not estimate when token classes
or pricing tiers are not distinguished by retained counters. Group only
comparable amounts in a single currency. The scoped CLI remains the source for
run totals and coverage.
