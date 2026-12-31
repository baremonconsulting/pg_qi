# Offline execution trace

The diagnostic tool under `tools/phase7/` reads the recorded evidence of one
execution and writes Chrome Trace Event JSON for inspection in Perfetto. It
needs Python 3.10 or later and the source tree. No database connection or
additional Python package is required.

## Actual execution reviewer workflow (schema 2)

On an authorised local superuser connection, enable the existing optional stage
collector and read its starting state. Execute one normal client SELECT and
immediately read the new record on the **same physical connection**.

```sql
SET pg_qi.measure_select_stages = on;
SHOW pg_qi.select_execution_evidence;
-- Execute the SELECT you want to inspect using its ordinary client protocol.
SHOW pg_qi.select_execution_evidence;
```

The first SHOW should return `none` on a fresh diagnostic lifetime. If it
returns a record, retain its `cid`, `g` and `run` before executing the subject.
The second SHOW must provide a new run key. Use separate protocol messages
for the subject and the SHOW. A `SELECT current_setting(...)` is a new SELECT
and may replace the observation. The record is scoped to one `ExecutorRun`
invocation, including its route restoration. The end of a partial fetch,
a later fetch of the same portal, ExecutorFinish/End, transaction commit and
client receipt of ReadyForQuery have distinct lifetimes.

Use the unmodified string returned by the second SHOW in a JSON capture:

```json
{
  "schema_version": 2,
  "previous_identity": null,
  "execution_evidence": "REPLACE_WITH_THE_COMPLETE_SHOW_VALUE"
}
```

`previous_identity: null` records the observation of `none` before the
subject. For a preceding record use exactly its `cid`, `g`, `run` as decimal
strings (the cid is hexadecimal). The exporter requires the same incarnation
and generation and the next run number. A gap or a repeated key is incomplete.
A new diagnostic lifetime requires a new baseline observation. A previous SHOW
can survive a failure before planning or an operation without an executor run.
The capture procedure must establish freshness after those operations. A
`continuation` carries timing of the current run but no newly attributed
qualified decision: the original portal decision can have been made by an
earlier or nested reader.

### Record contents

| Fields | Meaning |
|---|---|
| `cid`, `g`, `run`, `source=executor_run` | Intrinsic actual-run key, independent of the V3 shadow event namespace. The generation changes when the collector is toggled or a receipt-resetting utility runs. |
| `state`, `sqlstate`, `receipt_sequence` | `decision` is a freshly attributed V1 qualified receipt. `unobserved`, `continuation`, `failed` and `missing` explicitly identify incomplete decision evidence. Sequence zero means no newly attributed receipt. |
| `engine`, gate decisions, `reason`, `delivery`, `provider_scans`, `proposals`, `invocation`, `protocol` | Actual successful qualified receipt. For an unobserved route the engine/reason may be known from executor start. Scan counts are the router's initialized provider scans; PostgreSQL plan-node scans and downstream engine counts are unavailable here. Failed runs preserve SQLSTATE and an attributable failure reason, with unknown receipt fields marked `na`. |
| `query_id`, `native_plan`, `provider_plan`, `receipt_plan`, `plan_fingerprint`, `native_structure`, `provider_structure` | Existing query identifier when enabled, explicit `redacted` plan evidence, the attributed receipt's plan fingerprint and the observed candidate's fingerprint/structure when available. No additional plan traversal, SQL text, input parameters, result rows or plan text are collected. |
| `calibration_stack_id`, `profile_id`, `valid_from_us`, `expires_at_us`, `runtime_identity`, `monitor`, `cache_ppm`, `concurrency`, `workers`, `stats_confident`, `limits_verified` | The observed build/attestation labels' bounded hash, selected or evaluated profile-label hash, validity window (PostgreSQL timestamp epoch), and already evaluated workload conditions. The stack hash identifies the registration's build labels, which may be shared by multiple calibration windows. Together with the matched profile, runtime identity and validity interval these fields describe the observed calibration context. A hash is a correlation aid; the accepted site manifest remains the authority for its complete fitted envelopes. |
| `clock`, `wall_start_us` | Checked process-local monotonic clock for durations, with a separate wall correlation stamp in microseconds since 2000-01-01 UTC. |
| `planner_ns`, `decision_ns`, `route_end_ns`, `executor_start_ns`, `executor_end_ns`, `restore_start_ns`, `first_row_ns`, `run_ns` | Planner duration (which may precede the run) and offsets from the server hook's start. Decision ready follows the existing routing choice. The downstream executor can include other hooks and destination delivery. First row means the receiver accepted a row; zero-row runs have `na`. Run completion is after route restoration. |
| `adopt_calls`, `adopt_start_ns`, `adopt_end_ns`, `adopt_total_ns`, `cleanup_calls`, `cleanup_start_ns`, `cleanup_end_ns`, `cleanup_total_ns` | Calls to the existing provider adoption and outer release boundaries. Endpoints describe the last call; totals describe observed completed calls. An interrupted or invalid interval has missing evidence. Adoption includes provider-internal planning, conversion, execution and any internal cleanup. Outer release covers existing cursor/lease/proposal-memory teardown. |
| `failed_attempt_ns`, `fallback_reason`, `native_rerun` | Last completed provider adoption interval for an approved private materialisation refusal, after the existing release/context checks establish safe native rerun. `completed` means the downstream native ExecutorRun returned successfully and restoration completed for this invocation. |
| `provider_ns`, `transport_ns`, `materialise_ns`, `delivery_ns` | Existing provider/receiver aggregates, which can overlap. |

`na` is unavailable and zero is a measured zero. Clock failure, regression or
arithmetic overflow invalidates the run's timing projection. The collector
keeps one backend-local record, one active run slot, and at most 64 outstanding
planner samples and 64 bound executor samples. Optional allocation failure
drops the sample. Role/reset/toggle boundaries invalidate old results, and
read access requires superuser privileges and the same generating effective
and session identities.
The raw record is at most 3,071 bytes. Use local authorised evidence for
investigations involving opaque query, plan or calibration fingerprints.

The default export redacts these identifiers and calibration conditions. It
retains outcome, known engine, gate/reason/scan evidence, presence of plan and
calibration evidence, and measured intervals. The raw record can be retained
with its provenance on an authorised local diagnostic host. The server
retains no history or sample histogram. The exporter treats unavailable or
contradictory actual-run evidence as incomplete.

Render the capture with the existing CLI:

```sh
python3 -m tools.phase7.execution_trace capture.json execution-trace.json
```

The trace shows intervals with a server-relative origin. Routing `[0,
route_end]`, downstream execution `[executor_start, executor_end]`, and
restoration `[restore_start, run]` are disjoint. Their gaps can be measured
when every boundary is present. The whole run, decision-ready and first-row
spans, individual adoption/release spans and provider aggregate durations
can overlap other tracks. Use the `placement` and `overlap` fields. The gap
between measured phases is the sum of uncovered disjoint intervals; it is
not a provider or cleanup estimate. The wall timestamp is on a separate
correlation track.

In an explicit benchmark, add `benchmark` with the intrinsic `identity`
(`cid`, `g`, `run`), `scheduled_ns` and `send_ns` relative to the benchmark
client's local monotonic origin, and `first_row_ns` (decimal string or JSON
null) and `completion_ns` (decimal string) measured since send, through
DataRow and ReadyForQuery. The benchmark is a closed-loop request schedule.
The client lane has its own relative origin. Compare durations and correlate
keys; absolute monotonic timestamps from different processes or hosts have
no common epoch.

### Qualification and overhead verification

A normal SELECT with the collector enabled uses the existing eligibility,
provider vote, safety checks and routing context. `EXPLAIN ANALYZE` supplies
executor instrumentation flags that can refuse delegation. Use ordinary
client execution for the reviewer workflow. Keep instrumented EXPLAIN,
forced routing, PMU/profiling and diagnostic runs separately identified.
The standard qualification and calibration protocol has its own evidence
and acceptance criteria.

The qualified integration suite executes actual selected, native-refusal,
time-completion and resource-completion fallback scenarios with the stage
collector both enabled and disabled. It compares normal protocol result
metadata and hashes, SQLSTATE, transaction status, gate/engine/reason,
provider scan count, plan and profile, and categorical workload evidence.
The bounded recorder and exporter also exercise errors, role/reset/toggle,
reverse-order Bind, continuation, nested-first portal use and stale evidence.
The suite records actual captures under its `diagnostics/` directory. CI
retains and checksum-verifies the synthetic fixture samples, captures and
traces and replays the fixture gate from the raw records. Injected completion
refusals belong to the controlled fixture.

The following fields are from a single actual run of each controlled fixture
scenario during development of this projection. Identifiers are omitted in
this public summary. The full local record and its redacted trace are produced
by the test. All times are nanoseconds. These individual observations
illustrate the format; the separate benchmark supplies latency distributions.

| Actual engine | Receipt reason | Provider scans | `run_ns` | `first_row_ns` | `failed_attempt_ns` | Native rerun |
|---|---|---:|---:|---:|---:|---|
| `duckdb` | `selected` (literal) | 1 | 19717877 | 19702313 | `na` | `no` |
| `duckdb` | `selected` (custom Bind) | 1 | 19985081 | 19967204 | `na` | `no` |
| `postgresql` | `calibration` | 0 | 28463 | 24186 | `na` | `no` |
| `postgresql` | `time_completion` | 1 | 1820560114 | 1820548046 | 1820421474 | `completed` |
| `postgresql` | `resource_completion` | 1 | 79643717 | 79625599 | 24380351 | `completed` |

For an already independently confirmed, stopped reference measurement on
an isolated lab machine, run:

```sh
bash tools/phase7/select_site/diagnostics.sh \
  "$(cat /path/to/qualification/measurement-directory.txt)" /path/to/new/diagnostic-experiment
```

It checks source, binary and seal hashes and the independent confirmation,
copies the synthetic cluster, and measures paired, order-balanced runs in
fresh backends under the warm-cache, one-session reference profile. It
retains raw samples, actual local captures and redacted traces, and empirical
per-cell distributions. Native queries and a cheap no-op SELECT have
separate cells; the reviewer-record fetch and plain SHOW round trips are
measured separately from the subject with balanced fetch order. Counts, missing records, errors,
refusals and fallback outcomes are kept. First-row and completion latency
and paired differences are reported from the comparable raw samples; p95
and p99 are descriptive nearest-rank quantiles, whose resolution depends
on sample count. No per-run percentiles are averaged. The diagnostic samples
stay outside the qualification fit and its raw/sealed samples.

## Historical and synthetic correlation (schema 1)

From the repository root, render the synthetic example:

```sh
python3 -m tools.phase7.execution_trace \
    tools/phase7/examples/execution-trace-synthetic.json execution-trace.json
```

Open the resulting JSON in [Perfetto](https://ui.perfetto.dev/). The output
file must be new. Use `-` as the output argument for stdout. Exit status
`0` means the recorded evidence is complete, `1` means the tool wrote an
incomplete trace, and `2` means a usage or I/O error.

### Input contract

Provide a JSON object with integer `schema_version: 1` and a `records`
object. There is one record per source:

| Record | Content |
|---|---|
| `stage_timings` | `value` containing the PQ-84 `pg_qi.select_stage_timings` version 1 string, and its independently recorded `identity`. |
| `qualified_evidence` | Integer `version: 1` from `pg_qi.qualified_evidence_version`, the V1 `pg_qi.qualified_evidence` string as `value`, and its independently recorded `identity`. |
| `decision_snapshot` | `value` containing a V3 `pg_qi.decision_snapshot` string. Its complete event includes the identity. An optional recorded `identity` must match that embedded identity. |

Each identity is an object containing exactly `cid` (32 lowercase
hexadecimal characters identifying the backend incarnation), `g`
(generation) and `e` (event sequence). Both numbers are positive canonical
unsigned 64-bit decimal strings. The recorder must establish these labels
for the individual records at capture time. The tool compares the three
identities and checks the internal evidence formats and run/receipt
consistency. The timing record's local run number and receipt sequence alone
cannot identify a V3 event. A matching receipt sequence and SQLSTATE serve as
consistency checks after the identity is established.

The existing V1 timing and receipt strings contain no `cid/g/e` tuple.
The current qualified planner does not publish a fresh V3 shadow event
for each qualified execution. A raw reading of the three settings, even
on the same physical connection, therefore cannot establish a full
correlation in general. Do not copy the identity of the last visible
snapshot onto the other records. A capture without independently established
identities, a stale snapshot with a different identity, or a missing,
invalid or contradictory record yields an incomplete trace. The exporter
does not record a new database event or establish the provenance of a
recorder's labels.

The example is synthetic, including the identity labels and the combination
of a committed qualified receipt with a shadow observation. It exercises
the complete export format. It supplies no evidence that the current
qualified path makes such a capture available.

### Reading the trace

The status track and `otherData.status` identify the trace as `complete`
or `incomplete`. Complete means the supplied records agree on the
identity and pass the consistency checks. `otherData.outcome` reports the
execution outcome from the V1 receipt. In an incomplete trace, valid
individual records are displayed in separately named uncorrelated groups.
The status includes reason codes in `otherData.issues`, and a joined
identity and outcome are omitted.

The timing group displays a complete span for each observed stage, with
the exact integer nanoseconds in `args.duration_ns` (a decimal string).
Chrome Trace Event timestamps and durations use microseconds. The
`run_ns` and `first_row_ns` spans share the known relative ExecutorRun
origin. The remaining spans use an illustrative zero origin on separate
tracks because the timing record carries accumulated durations. Their
`placement` is `duration_only`. A stage recorded as `na` has an instant
marker with `observed: false`. There is no measured duration for that stage.
Materialisation is part of provider time, transport can overlap other
stages, and planning can precede the run. The track positions and sums
cannot establish chronological event times or total residual time.

The V1 lane displays the reported execution outcome, each available gate
decision and its reason. A committed provider delivery with reason
`selected` is a selected delegation. Native refusals retain their reason
codes, including `capacity`, `provider` and `profile_unknown`. The
`not_observed` provider refusal has no recorded gate decisions. Fallback
retains provider-stage timing when recorded and reports the native delivery.
A failure with SQLSTATE `57014` is cancelled, even if its reason was
`selected` before the error. A failed or unobserved receipt supplies no
invented gate values.

The V3 tracks report the observed activation barrier, shadow policy,
P0 and SELECT lane states, available gates and reason codes. An observer
recommendation or observation cannot establish an actual qualified
delegation. The instant events are drawn at the illustrative origin because
the records do not supply individual gate timestamps.

Only allowlisted diagnostic fields are exported. SQL text, input values,
result rows, arbitrary provider identifiers, profile names, plan
fingerprints and workload values are excluded. Malformed input is reported
with fixed diagnostic codes. The capture is bounded to 16 KiB, and the
individual records to their supported producer lengths.

Trace generation is opt-in and offline. It leaves the receipt and snapshot
readers, routing, activation boundary and authoritative uninstrumented
measurement path unchanged. The traces are diagnostics. Qualification,
performance comparisons and timing claims require the separately accepted,
uninstrumented evidence.
