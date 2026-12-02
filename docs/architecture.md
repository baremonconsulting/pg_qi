# Architecture and safety boundaries

## Status

The production build installs planner, executor and utility hooks. Routing
is explicit, `SUSET` and disabled by default. The beta uses execution-time
`qualified` routing on the pinned stack. The planner-time sections below
describe the earlier lab modes.
[Beta operator guide](public-beta.md) · [Qualified execution-time routing](#qualified-execution-time-routing)

The [production decision contract](production-decision-contract.md) defines
the required behaviour and [PGQI-4B](phase4/PGQI-4B-controlled-routing.md)
documents the implemented controlled-routing boundary.
[PGQI-4C](phase4/PGQI-4C-pilot-readiness.md) adds a bounded evidence and
operational gate without changing that routing boundary.

## Components

```text
src/pg_qi.c
    preload, GUC registration, planner-hook chaining and scoped frames

src/qi_delegation.c
    backend-local frame stack, duckdb.force_execution adapter and provenance

src/qi_context.c
    executor/utility tracking and conservative client-context proof

src/qi_classify.c
    broader WP14 classifier prototype used by test evidence

src/qi_eligibility.c
    conservative production routing allow-list

src/qi_decision.c
    versioned backend-local decision record and read-only GUCs

src/qi_detector.c
    DuckDBScan plan-tree detector used by shadow evidence and test diagnostics

src/qi_diag.c, src/qi_reenter.c
    test-only diagnostics, failpoints and synthetic planner re-entry

src/include/pg_qi/planner_compat.h
    PostgreSQL planner-signature compatibility
```

The production classifier is deliberately narrower than the WP14 prototype.
Its result is only one routing gate; it cannot bypass context, provenance,
state or policy checks.

## Loading and hook ownership

`pg_qi` must be loaded through `shared_preload_libraries` to install its
planner hook. Loading the library later through `CREATE EXTENSION` makes the
SQL functions and GUC registration available but cannot retroactively install
the hook.

At preload, `pg_qi` saves the existing `planner_hook` and installs its own.
An ordinary planning pass calls the saved hook once, or calls
`standard_planner()` when no predecessor exists. In `bound` mode an
approved Bind can first plan a query with its inputs materialised. If the
candidate declines cleanly, pg_qi restores owned force and plans the
original query with its Bind parameters. A planning error propagates.
On unload, pg_qi restores the saved hook only if it still owns the global
hook slot. Load order therefore
defines hook order; `pg_qi` never assumes that it is the only planner-hook
extension.

```text
caller or later-loaded outer hook
                |
                v
          pg_qi planner hook (must own final boundary for routing)
                |
                +-- gate availability, context, provenance and eligibility
                |
                +-- optional scoped owned-force request
                |
                +-- saved hook or standard planner (once per planning pass)
                                      |
                                      v
                              observe returned plan
                                      |
                                      v
                          publish independent intent and plan evidence
```

With `pg_qi.routing_mode = off`, the production path remains observational.
In explicit `allowlist` mode, a proven client context and positive eligibility
result may create an owning frame and scoped request. If another hook later
becomes outermost, context proof fails and no request is made.

## Delegation frames and GUC scope

Delegation state is backend-local. A bounded LIFO stack records, for each
planning invocation:

- a monotonically increasing frame identifier;
- the PostgreSQL GUC nest level;
- inherited force provenance;
- whether `pg_qi` requested delegation;
- effective force provenance; and
- whether the frame changed `duckdb.force_execution`.

The adapter changes `duckdb.force_execution` only through PostgreSQL's GUC
machinery. On a successful planning return, `AtEOXact_GUC()` restores the
frame's scoped change before the frame is popped. On an error, the catch path
restores the GUC nest, removes the frame without replacing the original error
and rethrows it.

Frame removal is order-checked. An ordering or underflow violation marks the
backend-local cleanup sentinel as broken. A poisoned backend cannot originate
another request and aborts rather than entering an unsafe downstream path.

Nested planning under an owned request creates its own frame, masks force to
`off`, calls downstream and restores the parent request. A CI-only downstream
hook fixture verifies the mask and restoration without entering the production
library or SQL surface.

## Force provenance

The adapter distinguishes three origins:

| Origin | Meaning | Current behaviour |
|---|---|---|
| `off` | `duckdb.force_execution` was false on entry | Remains false unless an owning frame changes it |
| `external` | The setting was already true on entry | Preserved; `pg_qi` does not silently revoke another component's request |
| `qi_stack` | A `pg_qi` frame owns the force request | Scoped to the owning frame and restored on exit |

An externally forced DuckDB plan is not a `pg_qi` eligibility decision. This
distinction must remain visible in future decision records. Consequently,
"fallback to PostgreSQL" means that `pg_qi` does not initiate delegation; it
does not mean that `pg_qi` overrides an external force request.

The testing build fails to preload when `duckdb.force_execution` is missing,
is a placeholder or is not resettable. The production build then loads with
the adapter disabled, so the planner-time modes cannot request DuckDB; the
`qualified` mode does not use the adapter. The pinned `pg_duckdb` dependency
declares the setting as Boolean; the current preflight does not independently
validate the GUC type. The adapter is
validated only against the pinned dependency identities recorded in the test
reports.

## Classifiers

`qi_classify_query()` is a positive allow-list over an analysed PostgreSQL
`Query` tree. Unknown node types and unsupported relations, joins, operators,
aggregates and data types receive an ineligible result. Its reason names are
deterministic within the current prototype.

The prototype is evidence, not a complete safety proof. The production path
therefore wraps it with a narrower allow-list classifier
that explicitly rejects active RLS metadata, security qualifications,
TABLESAMPLE, active inheritance, partitioned or non-permanent relations,
joins, aggregates, grouping, ordering, parameters, functions and casts.

The result is not a routing certificate by itself. A request additionally
requires proven context, clean backend state, non-external provenance and
explicit `allowlist` policy.

## Decision time and cached plans

Planner-hook policy is evaluated when PostgreSQL creates a plan, not on every
execution:

- a custom plan receives a decision when that custom plan is created;
- a generic plan retains its chosen engine while the cached plan is reused;
- invalidation causes a new planning event and therefore a new decision; and
- changing `pg_qi.enabled` does not rewrite a generic plan that has already
  been created.

Unknown or parameter-dependent semantics must be ineligible unless the future
classifier can prove them safe at planning time. Per-execution enforcement
would require a separate executor-stage design and is outside this
architecture.

## Fallback and error behaviour

| Situation | Required interpretation |
|---|---|
| `pg_qi` disabled or policy rejects a query | Call the downstream planner unchanged; do not request delegation |
| No saved planner hook | Call `standard_planner()` |
| Delegation requested but downstream returns no verified `DuckDBScan` | The returned downstream plan remains authoritative; record the engine as unknown unless it is independently verified |
| Downstream planning raises an error | Restore scoped state through PostgreSQL error cleanup and propagate the original error |
| External force is already active | Preserve it and record external provenance; do not claim PostgreSQL fallback |

There is no automatic retry, executor fallback or second planning attempt
after a planner or execution error.

## Qualified execution-time routing

The `qualified` mode is separate from the planner-time classifiers and the
decision time above:

- **Carrier.** While planning a SELECT, `pg_qi` keeps the analysed query in a
  carrier node next to the native plan (`src/qi_select_route.c`), unless the
  native plan's cost and rows are outside every registered calibration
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
  with (patches against pg_duckdb 1.2.2 in `providers/pg_duckdb`), and a site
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

In the planner-time modes, policy intent and the observed plan are separate
facts. The detector recognises a
`CustomScan` whose provider name is exactly `DuckDBScan`, including supported
child and subplan locations. A positive match proves that the plan returned to
the `pg_qi` hook contains that provider. A negative match is not a universal
proof that every possible alternative engine is absent.

When pg_qi owns the outermost planner hook, a positive provider match at its
return boundary is verified DuckDB evidence. A later-loaded outer hook makes
the context unproved and blocks policy routing. A negative match is recorded
as `unknown`, not as PostgreSQL.

## Production and test surfaces

The default build exposes:

- planner, executor and utility integration;
- the operator controls `pg_qi.enabled` and `pg_qi.routing_mode`;
- decision records that only report: the read-only `pg_qi.shadow_*` fields;
  `pg_qi.decision_v2`, `pg_qi.select_evidence`, `pg_qi.plan_features`,
  `pg_qi.stats_confidence`, `pg_qi.profile_evidence`,
  `pg_qi.benefit_evidence`, `pg_qi.spill_evidence` and `pg_qi.bound_key` of
  the planner-time modes; and `pg_qi.qualified_evidence` with
  `pg_qi.qualified_evidence_version` of the `qualified` mode;
- settings of the planner-time lab modes: `pg_qi.bound_policy`,
  `pg_qi.bound_min_saving_ms` and `pg_qi.bound_min_saving_percent` for bound
  routing; `pg_qi.site_build_id` and `pg_qi.model_profile` for model
  profiles; `pg_qi.count_certificate`,
  `pg_qi.count_certificate_approved_sha256` and
  `pg_qi.count_certificate_attestation` for the COUNT(*) certificate; and
  `pg_qi.spill_sort_threshold`, `pg_qi.spill_group_threshold` and
  `pg_qi.spill_distinct_threshold` for spill warnings;
- `qi.version()`; and
- `qi.is_preloaded()`.

`PG_QI_TESTING=1` additionally builds the separate `pg_qi_spike_test`
extension and enables Spike controls, diagnostics, failpoints, synthetic
re-entry and benchmark instrumentation. These interfaces are not supported
production APIs and must not be present in a production artefact. See the
[production/test boundary](phase2/WP14-production-test-boundary.md).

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
