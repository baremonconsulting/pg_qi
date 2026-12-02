# Plan selection interface of qualified routing

This note records when qualified routing selects the engine for a SELECT, what PostgreSQL has initialised by then,
and how that compares with the original goal's exit condition: *definitively select exactly one branch before
execution is initialised*. The current interface does not meet that condition as worded. This note gives the
technical reasons and the options that the owner reviewed.

**Decision.** On 30 November 2026 the owner chose option C below: the current interface stays, and the
reinterpretation of the exit condition is approved explicitly. The selection is final before the first row and exactly
one branch produces rows; the native branch is initialised before the selection but not run.

## What happens today

1. **Planning.** For a candidate query, pg_qi's planner hook wraps the native plan in the carrier custom scan
   `PgQiLocalSelect`. If calibrations are registered and every window excludes the native plan's cost and row
   estimate, the planner keeps the native plan alone and the receipt says `uncalibrated`. With zero registered
   calibrations, the planner still attaches the carrier for a compatible provider. The executor retains the
   native plan and reports `reason=calibration`.
2. **PortalStart and ExecutorStart.** For a SELECT portal, PostgreSQL makes the snapshot active in `PortalStart`
   and gives it to the `QueryDesc` before calling `ExecutorStart`. `qi_select_route_start` then replaces the carrier
   with the native `PlannedStmt`, which it keeps in a memory context of its own. Then `standard_ExecutorStart` runs
   `InitPlan` for the native plan. That checks the permissions of the range table (`ExecCheckPermissions`), opens the
   relations, whose locks are already held, and builds the `PlanState` tree and the result descriptor. No row is
   read, and no site or provider is asked.
3. **First ExecutorRun** (`qi_executor_run`, then `qi_select_route_run` in `src/qi_select_route.c`). The request
   reuses the portal's snapshot. It also carries this run's fetch count, scan direction, output portal and formats,
   protocol frame, command ID and effective role and transaction context. `qi_select_choose` asks each site to
   reserve capacity and each provider to propose and prove a candidate, and votes on eligibility, safety and
   benefit. When a provider commits,
   `qi_select_install_state` installs a custom scan state as the root. That root returns the provider's rows, and keeps
   the native `PlanState` as its only child for `ExecutorEnd` and rewind. `standard_ExecutorRun` then runs that root.
   Otherwise the native `PlanState` runs.
4. Exactly one branch produces rows, and the choice is final before the first row. The native branch is always
   initialised, and `ExecutorEnd` always ends it, whether it ran or not.

## Why the condition, as worded, conflicts with the other requirements

- **The decision uses facts that exist only at the first run.** For an extended-protocol portal, PostgreSQL runs
  `ExecutorStart` in `PortalStart` while it processes Bind, then applies the requested result formats. The Execute
  message carries the row limit. For a cursor, `ExecutorStart` runs at `DECLARE`, and the row count of the first
  `FETCH` comes later. The benefit
  windows include this fetch demand (`QI_BENEFIT_FETCH_ROWS`) and have separate partial-read intervals. The gate
  checks show partial reads staying native with `site_scope`: a cursor read, which is also outside the calibrated
  invocation (`gates-report.json`, `partial_cursor`), and the calibrated Bind with a row limit on Execute, whose
  invocation, protocol and settings are inside the windows, so that only its fetch demand is outside them
  (`partial_bind`).
- **Some refusals happen while the provider executes, and must return to PostgreSQL before any row is exposed.**
  A materialising read that meets a damaged stored value returns to PostgreSQL with `reason=source_data`. That value
  may sit in a row that the native plan never reads. The suite checks this for damaged text, a damaged TOAST page and
  a damaged compressed value behind a predicate that PostgreSQL evaluates first. A read that runs out of DuckDB memory,
  or whose spill the instance refuses, returns with `reason=resource_completion`, where PostgreSQL would finish. The
  suite's spill joins check this. If exactly one branch is initialised and fixed before execution, these cases can
  only end in an error that PostgreSQL itself would not raise.
- **Initialising the native branch first is where permissions are checked.** `InitPlan` checks privileges before any
  provider reads data. The heap lifecycle check shows that a revoked privilege fails at executor start with `42501`,
  and no provider proposal is traced.

## Options

- **A. Literal reading.** Decide in `ExecutorStart` before `InitPlan` and initialise only the selected branch. Turn
  provider failures during execution into errors. This gives up the PostgreSQL fallback for damaged values and
  exhausted resources, so results or errors can differ from PostgreSQL's. It also drops fetch demand from the
  benefit decision.
- **B. Decide at start, with a fallback that initialises the native branch late.** Decide in `ExecutorStart` before
  `InitPlan` with the facts known then. The fetch demand is unknown for portals and cursors, so the decision either
  assumes a full read or declines reads that may be partial. Initialise only the selected branch. If the provider
  refuses before any row is exposed, initialise the native branch at that point. The selection is final at start,
  and a second branch is initialised only on fallback. This needs:
  - pg_qi to check permissions itself before a provider is asked;
  - capacity leases held from executor start to executor end;
  - `EXPLAIN` without `ANALYZE` kept out of proposals;
  - resumable portals, holdable cursors and nested invocations reworked;
  - the benefit windows refitted with the fetch value known at start.
- **B, first-run variant.** Decide at the first `ExecutorRun` and initialise both branches on demand.
  This keeps the fetch-demand input to the benefit model and acquires capacity at decision time.
  It still needs an independent permission check before asking a provider and native initialisation
  after a refusal. Errors from native `InitPlan` would move from Bind or DECLARE to the first Execute
  or FETCH. The executor and portal changes are comparable in scope to option B.
- **C. Keep the current interface and record the reinterpretation explicitly.** The selection is final before the
  first row, and exactly one branch produces rows. The native branch is initialised beforehand but not run, and that
  initialisation is also where permissions are checked.

## Properties that the interface preserves, for heap tables

| Property | Evidence |
|---|---|
| Permissions are checked at every executor start, before any provider is asked | heap lifecycle check: privilege granted, revoked and granted again (`qualified_capabilities.py`, `heap_plan_lifecycle`) |
| Dependencies and plan cache invalidation | heap lifecycle check: a new index replans the cached generic plan, and the new native plan is decided again. A result type change fails with PostgreSQL's `0A000` |
| Row security | heap lifecycle check: a policy applies to the replanned statement, and the read stays native. A relation with row security enabled is refused (`semantics`) |
| Transaction boundaries | heap lifecycle check: the read is delegated at the top level of a read-only transaction and is native inside a savepoint (`context`). An aborted transaction gives `25P02`. Read-write transactions and snapshots are covered by the capability and portal suites |
| Clean refusal | every refusal keeps the native plan and records a reason. The suites compare the rows of each refusal with routing off |
| Portals and cursors | `qualified_portals.py` and the cursor checks in `qualified_capabilities.py`: partial fetches, resumed portals across savepoints and role changes, holdable cursors and `WHERE CURRENT OF` |
