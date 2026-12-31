# Configuration and decision evidence

On the production build, `pg_qi.enabled` defaults to `on` and
`pg_qi.routing_mode` defaults to `off`. Set controls in a test session
first. Server, database, role and connection overrides can change the
effective values.
[Beta installation and troubleshooting](public-beta.md)

## Routing modes

| Value | Behaviour |
|---|---|
| `off` | Keeps routing disabled. The observer may report passive plan context or externally selected DuckDB. |
| `shadow` | Records bounded P0 evidence and compositional SELECT preflight from one downstream plan. Execution follows that plan. |
| `qualified` | Retains the native plan and can select a provider when the portal first runs, with current capability evidence, a resource grant and a matching calibration. |

The production planner preserves caller-owned provider settings in all
three modes. Use `qualified` with a compatible provider and measured
calibration. To stop new qualified decisions, set the mode to `off`,
verify the effective setting and close or drain accepted portals.
[STOP and restore](public-beta-rollback.md) · [Upgrade checks](public-beta-rollback.md#upgrade-routing-configuration)

## pg_stat_statements

For the PostgreSQL 18.7 monitored pilot, preload the reference provider,
calibrated site, pg_qi and then pg_stat_statements. Match the exact monitor
binary and the settings that the site's calibration measured. In particular,
set `compute_query_id=on` and keep `pg_stat_statements.track` and
`track_planning` at that profile's values throughout the portal lifetime.
See the [monitored hook-chain contract](production-decision-contract.md#monitored-hook-chain)
for the remaining settings, attribution and native refusal rules.

## Settings visible in the production inventory

| Setting | Context | Boot value | Purpose |
|---|---|---|---|
| `pg_qi.enabled` | `superuser` | `on` | Enables pg_qi policy evaluation. |
| `pg_qi.routing_mode` | `superuser` | `off` | Selects the routing mode. |
| `pg_qi.measure_select_stages` | `superuser` | `off` | Collects optional timings and correlated actual-execution evidence for client SELECT runs in this backend. |
| `pg_qi.spill_distinct_threshold` | `superuser` | `5.5` | DISTINCT workload threshold for shadow spill estimates. |
| `pg_qi.spill_group_threshold` | `superuser` | `4` | Grouping threshold for shadow spill estimates. |
| `pg_qi.spill_sort_threshold` | `superuser` | `2.5` | Sort threshold for shadow spill estimates. |
| `pg_qi.qualified_evidence_version` | `internal` | `1` | Version of the qualified receipt fields and reason codes. |
| `pg_qi.shadow_contract_version`, `pg_qi.shadow_decision_id` | `internal` | `1`, `0` | Planner-time contract and backend-local decision identifier. |
| `pg_qi.shadow_classifier_status`, `pg_qi.shadow_classifier_reason`, `pg_qi.shadow_context` | `internal` | `not_evaluated`, `candidate`, `unproved_outermost` | Scalar preflight and planning context. |
| `pg_qi.shadow_force_origin`, `pg_qi.shadow_policy_intent`, `pg_qi.shadow_request_applied` | `internal` | `off`, `pass_through`, `off` | Ambient force provenance and passive policy state. |
| `pg_qi.shadow_observation`, `pg_qi.shadow_observed_engine`, `pg_qi.shadow_reason`, `pg_qi.shadow_verification` | `internal` | `none`, `unknown`, `no_completed_plan`, `unverified` | Planner-time observation and verification fields. |
| `pg_qi.shadow_p0_capability`, `pg_qi.shadow_p0_facts_reason`, `pg_qi.shadow_p0_facts_state` | `internal` | `unknown`, `no_query`, `unknown` | Bounded shadow P0 facts. |

Check the inventory against the running server after preload.

```sql
SELECT name, context, vartype, boot_val, enumvals
FROM pg_settings
WHERE name LIKE 'pg\_qi.%'
ORDER BY name;
SHOW pg_qi.qualified_evidence_version;
SHOW pg_qi.qualified_evidence;
```

## Settings queried explicitly

The installation also defines settings omitted from `pg_settings` and
`SHOW ALL`. Use explicit `SHOW` for diagnostics.

| Setting | Context | Purpose |
|---|---|---|
| `pg_qi.qualified_evidence` | `internal` | Qualified execution receipt. A fresh superuser session returns `none` before its first qualifying read. |
| `pg_qi.select_stage_timings` | `internal` | Last opt-in SELECT stage observation in this backend. |
| `pg_qi.select_budget_timings` | `internal` | Version 1 opt-in routing and subsequent execution durations for the same SELECT run and receipt. |
| `pg_qi.select_execution_evidence` | `internal` | Version 2 opt-in actual-run decision and timing projection, with its own correlation identity and explicit missing evidence (superuser only). |
| `pg_qi.qualified_plan_id` | `internal` | Backend-local counter of completed, attributable qualified plans for the protocol audit. A prepared reuse can keep this counter while reporting a new execution receipt. |
| `pg_qi.decision_snapshot` | `internal` | Atomic V3 observation with separately versioned P0 and SELECT records. |
| `pg_qi.plan_features`, `pg_qi.stats_confidence`, `pg_qi.profile_evidence`, `pg_qi.benefit_evidence`, `pg_qi.spill_evidence`, `pg_qi.select_evidence` | `internal` | Private supporting evidence. Correlate records by their event identity. |
| `pg_qi.site_build_id`, `pg_qi.count_certificate_attestation` | `postmaster` | Shadow site identity and certificate attestation, empty and off by default. |
| `pg_qi.model_profile`, `pg_qi.count_certificate`, `pg_qi.count_certificate_approved_sha256` | `sighup` | Shadow model and certificate configuration, empty by default. |

Read `qualified_evidence` from a superuser connection. The provider and
the measured site supply their own settings.
[Qualified receipt v1](production-decision-contract.md#receipt-fields-and-reason-codes) · [Measured site settings](../tools/phase7/select_site/README.md)

## SELECT stage timings

For a diagnostic run, set `pg_qi.measure_select_stages = on` as a
superuser. Execute the SELECT and then read `SHOW pg_qi.select_stage_timings`
on the same connection. Disable the setting for confirmation timings.
The observation carries `version=1`, a backend-local run number, and the
V1 receipt sequence for the same execution when a new one was published.
Sequence zero means the run published no new receipt. The receipt and
decision snapshot retain their existing formats. The observation includes
SQLSTATE and captures no SQL text or input values.

The timings are monotonic nanoseconds. A value of `na` marks an absent
stage, including a reused plan with no new planner call.

| Field | Boundary |
|---|---|
| `planner_ns` | Time in the new downstream plan and pg_qi planner hook. A Bind-generated plan can be associated with its subsequent execution. |
| `qualification_ns` | Time before executor row production, excluding provider execution already measured inside that interval. |
| `transport_ns` | Provider parameter conversion and result marshalling. Parameter conversion can overlap qualification. |
| `provider_ns` | Work after the physical plan vote in the provider submit, plus execution during streaming fetches. |
| `materialise_ns` | Work in the materialising submit after the vote. This interval is included in `provider_ns`. |
| `delivery_ns` | Time in delivery of rows to the PostgreSQL frontend receiver. |
| `first_row_ns`, `run_ns` | Time from executor run entry to delivery of the first row and run completion. A failed or empty run can lack a first row. |

`SHOW pg_qi.select_budget_timings` reports version 1 for the same run and
receipt, using two disjoint intervals. `route_ns` includes the whole routing
decision, including a failed private attempt and its cleanup. `after_route_ns`
is the remaining execution and delivery time, including the native rerun
after a completion refusal. Their sum equals `run_ns` in the stage observation.
The view returns `none` when no routing boundary was recorded.

These intervals locate cost within the server. Client-side first-row and
completion clocks also include protocol, transport outside PostgreSQL's
receiver and application overhead. Compare them on a paired diagnostic
run and account for overlapping intervals before computing residual time.

For a reviewer, `SHOW pg_qi.select_execution_evidence` provides the bounded
version 2 projection from the actual client ExecutorRun under the same
measurement setting. It includes a distinct backend/run key, attributed
execution receipt, observed plan and calibration identities, checked
monotonic boundaries and explicit missing fields. Read the record on the
same connection immediately after the normal request, and compare the prior
and current key. An instrumented EXPLAIN ANALYZE can change eligibility.
The [offline execution trace](execution-trace.md) documents the actual-run
workflow, redaction, interval semantics, diagnostic overhead experiment and
historical V1/V3 correlation format.

## Shadow snapshots

Run the statement and `SHOW pg_qi.decision_snapshot` on the same physical
connection. `SHOW` reads the last completed attributable event without
planning a new query. Match `cid` (backend incarnation), `g` (generation)
and `e` (event sequence) when joining it to supporting diagnostics. A
generic prepared reuse can retain its original event. Nested plans, failed
planning and unstarted portals cannot replace the last completed event.

The envelope identifies V3 with `v=3` and `sv=3`. It has these independent
evidence records.

| Fields | Interpretation |
|---|---|
| `legacy_p0.present`, `legacy_p0.version`, `legacy_p0.state` | Bounded P0 observation. Its gates, capability, certificate and recommendation describe the scoped P0 rule. |
| `select.present`, `select.version`, `select.state` | SELECT preflight and attribution. Its gates describe the SELECT observation, with unknown evidence remaining unknown. |
| `policy`, `barrier`, `request_applied` | `pass_through`, `closed` and `off`. These describe the observer. |
| `force`, `engine`, `verification` | Ambient force provenance and observed plan facts. An unverified plan leaves the engine unknown. |

Read each subrecord's `present` and `version` before interpreting its
fields. An approved P0 certificate can establish that P0 semantic gate.
Provider selection uses the separate qualified receipt and its own proofs.
The strict readers retain the historical schemas and meanings.
[Snapshot parsers](../tools/phase7/decision_snapshot.py) · [Historical V2 contract](phase7/PQ7-1-v2-decision-contract.md)

Superusers and members of the administrator-created `NOLOGIN` role
`pgqi_diagnostic` can read the snapshot and supporting private settings.
Read-back rechecks the effective and session principals. Role changes and
`DISCARD ALL` reset correlation state. A pool should issue `DISCARD ALL`
or reconnect before assigning a physical connection to a different logical
client. The snapshot contains bounded fields and opaque event identity.
Keep unknown reason codes with their schema version when storing evidence.
