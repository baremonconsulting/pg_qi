# Architecture and safety boundaries

The production build installs planner, executor and utility hooks. It
defaults to `off`. `shadow` observes the plan and records evidence.
`qualified` can select an eligible provider when a portal first runs.
[Configuration](configuration.md) · [Decision contract](production-decision-contract.md) · [Beta operator guide](public-beta.md)

## Loading and hook ownership

Load pg_qi through `shared_preload_libraries` to install the hooks. A
later `CREATE EXTENSION` makes the SQL functions available. At preload,
pg_qi saves the existing planner hook. It calls that hook once per planning
invocation or uses PostgreSQL's standard planner if no predecessor exists.
On unload it restores its predecessor if it still owns the global slot.

`src/pg_qi.c` owns planner dispatch and the routing GUCs.
`src/qi_context.c` tracks executor and utility calls and establishes
whether a statement is attributable to the client. The shadow lifecycle is
in `src/qi_lifecycle.c` and `src/qi_snapshot.c`.

Qualified execution is divided into five internal modules:

- `src/qi_select_route.c` owns executor hook glue and the routing lifecycle.
- `src/qi_select_route_decision.c` evaluates provider proposals and votes.
- `src/qi_select_route_provider.c` owns the native plan carrier, provider
  registry and delegated cursor lifecycle.
- `src/qi_select_route_site.c` checks calibration, measured work and capacity.
- `src/qi_select_route_receipt.c` records execution receipts and diagnostics.

The internal interfaces are under `src/include/pg_qi/`. The provider and
site contracts and the SQL-visible evidence are unchanged.

## Passive planning and shadow observation

In `off` mode pg_qi records passive context and plan observation. In
`shadow` it evaluates bounded P0 facts and general SELECT preflight
around the same downstream planning call. It attaches one lifecycle
candidate to the PostgreSQL plan and publishes the completed event
atomically. Incompatible, nested or unattributable input leaves the
relevant evidence absent or unknown.

The P0 record describes scoped semantics, plan features, confidence,
profile, benefit, spill and any approved execution certificate. The SELECT
record describes the query and typed Bind preflight, ordinary plan costs
and execution provenance. Each has its own presence, version, gates and
state. They share the backend incarnation, generation and event sequence.
[Shadow snapshot wire contract](configuration.md#shadow-snapshots)

The production planner preserves externally owned `duckdb.force_execution`.
Ambient force can produce a downstream provider plan and is recorded as
external provenance. Only the Spike testing build retains scoped force
frames and the historical classifier.
[Historical controlled-routing design](phase4/PGQI-4B-controlled-routing.md) · [Production/test boundary](phase2/WP14-production-test-boundary.md)

## Qualified execution-time routing

The `qualified` mode keeps planning and execution eligibility distinct.

- **Carrier.** While planning a SELECT, `pg_qi` keeps the analysed query in a
  carrier node next to the native plan (`src/qi_select_route_provider.c`),
  unless the native plan's cost and rows are outside every registered calibration
  window, which gives `reason=uncalibrated` and asks no site or provider. At
  `ExecutorStart` it restores the native plan before PostgreSQL initialises
  the executor.
- **Classification.** Each executor invocation is classified as the client's
  statement or as nested work from the current call stack
  (`src/qi_context.c`).
- **Decision.** At the first `ExecutorRun`, `pg_qi` asks the registered
  providers one at a time, most recently registered first. Each provider
  proposes a candidate, for the actual snapshot and typed inputs, under each
  site calibration that matches its build and attestation. `pg_qi` checks the
  candidate's capability proofs, descriptor, plan evidence, directional
  transport records, resource grant and calibrated benefit. It delegates only
  when eligibility, safety and benefit all pass. The first candidate that
  passes runs the statement, and no later provider is asked. The full rule is
  in [the production decision contract](production-decision-contract.md#provider-order).
- **Interfaces.** Providers implement `src/include/pg_qi/qi_select_provider.h`
  and sites implement the calibration interface in
  `src/include/pg_qi/qi_select_route.h`. pg_qi has no list of types,
  operators, functions, plan shapes or providers of its own.
- **Fallback.** A refusal keeps the native plan, and so does an approved
  materialisation that the provider discards before exposing rows because it
  ran out of capacity or met a stored value it cannot convert. Other provider
  errors propagate with their SQLSTATE. `pg_qi.qualified_evidence` and DEBUG1
  traces record the engine, the reason and the number of initialised provider
  scans.
- **Prerequisites.** Delegation needs a provider that implements the provider
  interface, such as the pg_duckdb provider branch this work is developed
  with (the pinned patch series in `providers/pg_duckdb`), and a site
  module with a calibration for the exact binaries, such as
  the reference measured site in `tools/phase7/select_site`. `pg_qi` must own
  the outermost planner hook, and pg_duckdb's planner must run directly below
  it with no other planner or path hook. Without a current provider every
  SELECT reports `reason=provider`, without a captured carrier
  `reason=capture`, outside every calibrated window `reason=uncalibrated`,
  and without a matching calibration `reason=calibration`.
  The [preconditions](production-decision-contract.md#preconditions) list
  the configuration, session and transaction conditions that keep every read
  native and the reason each gives; the reason codes explain each decision. A plan that a provider's own
  planner integration already runs, recognised by the custom scans the
  provider declares, is recorded with that provider's engine.

The [decision contract](production-decision-contract.md#qualification-of-general-select-routing)
is normative for this mode.

## Observed execution engine

In `off` and `shadow`, policy intent and the observed plan are separate
facts. The detector recognises a
`CustomScan` whose provider name is exactly `DuckDBScan`, including supported
child and subplan locations. A positive match proves that the plan returned to
the `pg_qi` hook contains that provider. A negative match is not a universal
proof that every possible alternative engine is absent.

When pg_qi owns the outermost planner hook, a positive provider match at its
return boundary is evidence of a downstream DuckDB plan. A later-loaded
outer hook leaves the context unproved. A negative match is recorded as
`unknown`. Qualified execution uses its own receipt to report the actual
selected or fallback engine.

## Production and test surfaces

The default build exposes:

- planner, executor and utility integration;
- the operator controls `pg_qi.enabled` and `pg_qi.routing_mode`;
- `pg_qi.decision_snapshot`, the scalar `pg_qi.shadow_*` settings and the
  event-linked plan, confidence, profile, benefit, spill and SELECT evidence;
- `pg_qi.qualified_evidence` with `pg_qi.qualified_evidence_version` and the
  qualified planning counter used by the audited protocol tools;
- shadow configuration including `pg_qi.site_build_id` and `pg_qi.model_profile` for model
  profiles; `pg_qi.count_certificate`,
  `pg_qi.count_certificate_approved_sha256` and
  `pg_qi.count_certificate_attestation` for the COUNT(*) certificate; and
  `pg_qi.spill_sort_threshold`, `pg_qi.spill_group_threshold` and
  `pg_qi.spill_distinct_threshold` for spill warnings;
- `qi.version()`; and
- `qi.is_preloaded()`.

`PG_QI_TESTING=1` builds the separate `pg_qi_spike_test` extension and
enables Spike controls, diagnostics, failpoints, synthetic re-entry and
benchmark instrumentation. The package checks separate these test
interfaces from the production artefact.
[Production/test boundary](phase2/WP14-production-test-boundary.md)

## No synchronous external work in hooks

Planner and executor hooks must not perform DNS lookups, HTTP requests, socket
I/O, remote policy fetches or synchronous telemetry export. A future policy
snapshot must be local, bounded and available before hook entry. Telemetry
must use a bounded local hand-off and must never make query planning depend on
network availability.

## Stable decision reasons

Future public reason codes are machine-readable interface values. They must
be lower-case stable identifiers, have deterministic precedence and evolve
additively. Operators must preserve unknown codes rather than reinterpret
them. Human-readable messages may change without changing the code.

Shadow and routing reasons plus eligibility details are versioned
machine-readable values. Existing meanings are not reused.

## Release boundary

The public technical beta qualifies execution-time routing on the patched
provider stack. The stock compatibility matrix covers the production
observer path across PostgreSQL majors. Isolated beta operation requires a
calibration that matches the exact binaries, runtime and workload.
[Qualification workflow](../.github/workflows/qualified-beta.yml) · [Compatibility CI](production-compatibility-ci.md) · [Configuration](configuration.md)
