# Production decision contract

## Status and scope

This document is the normative contract for production routing. PGQI-4A
implemented its observational subset. PGQI-4B implements an experimental,
default-off allow-list path with proven-context gating, owned-force isolation,
poison handling and authoritative positive DuckDB verification. It does not
claim verified PostgreSQL execution or release readiness.

Routing modes fall into two families. The planner-time modes `allowlist`,
`bound`, `shadow_p0` and `shadow` decide while a plan is created. Their
classifier uses a fixed type list and keyed rules, and their evidence is
pinned to provider revisions. These modes are earlier lab paths. The
execution-time `qualified` mode routes general SELECTs by provider
capability evidence, with no product allowlist in pg_qi. The four facts
and the decision record that follow, and the decision procedure, minimum
fail-closed eligibility, prepared-plan and fallback sections below, govern the
planner-time modes. [Qualification of general
SELECT routing](#qualification-of-general-select-routing) is the contract for
`qualified`, and it takes precedence for that mode where the two differ.
The beta publishes the build stack, operator settings and examples for the
qualified receipt. Tie those examples to actual execution evidence from the
candidate's verification.
[Beta operator guide](public-beta.md) · [Configuration and evidence](configuration.md)

The contract separates four facts that must never be collapsed into one:

1. whether `pg_qi` was allowed to make a decision;
2. whether policy requested delegation;
3. who, if anyone, forced the downstream engine; and
4. which engine was verified from the returned plan.

## Decision record

A production decision must contain at least:

| Field | Required values |
|---|---|
| contract version | version of this decision schema |
| decision time | plan creation or replanning |
| policy intent | `pass_through` or `request_delegation` |
| reason code | stable machine-readable identifier |
| force origin | `off`, `external` or `qi_stack` |
| observed engine | `postgresql`, `duckdb` or `unknown` |
| verification | `verified` or `unverified` |

An observed engine is not inferred from policy intent. `duckdb` is verified
only by an authoritative plan-tree match. `postgresql` is verified only when
the supported provider set is complete for the deployment and the plan is
observed after all permitted transformations. Otherwise the engine is
`unknown` and verification is `unverified`.

## Ordered decision procedure

For each new plan, the implementation must apply this order:

1. **Provenance.** Derive logical force provenance from the owning frame stack
   before interpreting the ambient GUC. An active GUC is external only when no
   `pg_qi` frame owns it.
2. **Planning-context isolation.** Before any downstream call, a nested,
   re-entrant or otherwise unproved invocation must not inherit a parent-owned
   `qi_stack` request. Temporarily mask that request in its own scoped frame
   and restore it on success or error. This isolation also applies when
   `pg_qi` is disabled or its state is poisoned. If safe masking is
   unavailable, abort without entering the unsafe downstream path.
3. **Availability.** If `pg_qi` is disabled, not preloaded or its local state
   is poisoned, make no new `pg_qi` force request. After the isolation above,
   call the downstream planner unchanged when it is safe to do so.
4. **Planning context.** If the invocation is nested, re-entrant or otherwise
   outside the proven top-level context, it must not inherit a parent-owned
   request and cannot originate a new one unless a separately tested rule
   explicitly allows it.
5. **External provenance.** Preserve a genuinely external force request and
   use an external-force reason. Do not run this path as a `pg_qi`-approved
   delegation.
6. **Classification.** Evaluate a complete positive allow-list. Any unknown
   query, expression, relation, security or parameter semantic is ineligible.
   In `qualified` mode, eligibility instead comes from the provider's
   capability proofs for the candidate plan.
7. **Policy.** Apply only local, bounded policy state. Missing, invalid, stale
   or incompatible policy passes through.
8. **Scoped request.** When classification and policy both allow delegation,
   open an owning frame and scope the adapter change to that frame.
9. **Downstream planning.** An ordinary pass calls the predecessor once, or
   `standard_planner()` when none exists. In `bound`, a clean decline can
   trigger native planning with the original `Query` and Bind parameters
   after owned force has been restored. Preserve the original error.
10. **Verification.** Inspect the authoritative plan at the agreed final
   verification boundary and record the observed engine independently of the
   requested engine.
11. **Cleanup.** Restore owned GUC state and remove the frame in LIFO order.
   Cleanup failure poisons further `pg_qi` delegation in that backend.

The procedure must not perform network I/O and must not retry planning through
another engine after an error.

## Qualification of general SELECT routing

The `shadow` mode evaluates the rewritten SELECT and its available Bind
inputs using bounded rules for relations, expression nodes, types and
resolved operations. Passing that walk establishes a preflight candidate.
An exact plan and execution context are still required to establish
eligibility, safety and benefit.

The shadow record includes the ordinary plan root's estimated startup cost,
total cost, output cardinality and width when the preflight and observation
succeed. The costs retain PostgreSQL planner units for performance calibration.

General SELECT routing requires all three gates to pass for the same
candidate and actual execution. Rules qualify ranges of inputs and
combinations of operations. The query text, individual Bind values and
relation identity provide provenance for the evidence. Admission depends on
the properties of those inputs and objects within the qualified range.

A cooperating provider must expose the plan it is about to execute and
support a decision before it initialises any scan. The ordinary planner
chain runs once and supplies the preserved plan, costs, permissions and
dependencies. PostgreSQL checks the original permissions at executor
startup and retains the ordinary relation references through Execute. The
carrier initialises the ordinary executor state at this boundary and
accounts for that time and memory. Selection uses the portal's actual
snapshot and typed inputs before either branch reads. A decline proceeds
with the preserved plan. A private read approved for materialization can
discard its result on provider memory or temporary storage failure before
it exposes any rows.
The receipt records that refusal and any attempted scans. PostgreSQL source
and cleanup errors retain their SQLSTATE, primary message, detail and hint.
Errors after a streaming or materialized result is committed take the normal
error path. A live statement or transaction deadline must cover the measured
upper bounds for both the private attempt and a native retry. An observed
capacity failure suppresses the same attempt briefly for the current backend
and measured resource context.

A provider can declare that its analyzed-query carrier is valid for nested
execution. The pg_duckdb attestation covers executor-bearing SELECTs that SPI
runs in a read-only transaction. The carrier retains the native plan and restores it
before executor initialization. SPI keeps its snapshot and tuple receiver.
PL/pgSQL expressions that can bypass the executor use their existing path.
The carrier can also be offered for executor-bearing statements started
under a utility command. The provider still proves that invocation and
receiver. Each executor invocation is classified by its current call stack,
including when it reuses a plan first built for another invocation. An
invocation is the client's only when the frontend protocol runs the active
portal directly and the executor serves one of that portal's statements. A
simple Query runs its portal without an error context frame. Bind and
Execute run it under a single parameter frame that names the portal. The
same applies to statements that `PortalRunMulti` executes for the portal,
such as a SELECT with a data-modifying CTE or one a rule adds. Client
`DECLARE`, `FETCH`, `EXECUTE`, `EXPLAIN` and `COPY ... TO` keep their own
portal or query identity under either protocol, with no other frame active.
A `COMMIT` that persists a holdable cursor runs it at top level only when the
client started that cursor. Statements that functions run while the client's
statement is analysed, planned, bound or copied are nested, even at executor
depth zero, because functions, SPI and procedural languages add their own
frames. The client's receipt reports a decision once: at the first run of an
executor the client started, or at the first run the client drives itself.
`EXPLAIN` without `ANALYZE` reports `not_observed;reason=explain`.

The receipt is the decision record of this mode. Its fields and reason codes
belong to the version that `pg_qi.qualified_evidence_version` reports,
currently 1. The decision time is the executor's first run. The router runs
either the provider's cursor or the preserved native plan itself, so `engine`
names the engine that executed: the provider's engine, `postgresql`, or
`unknown` when the native plan holds a custom scan that no registered provider
declares, because such a scan can run the plan in another engine. The
`qualified` mode never changes
`duckdb.force_execution`, so it has no force origin. A provider
declares the custom scans through which its own planner integration already
runs a statement in its engine. Such a plan reports
`not_observed;reason=downstream` with that engine and is proposed to no
provider. `pg_qi` reads those scans from every registration of its provider
interface version, including a provider that is not current because another
library's planner hook comes between it and the standard planner. The plans
of a provider without such a registration, such as a stock pg_duckdb or one
built for another interface version, report `engine=unknown`.
Provider-specific session settings are the provider's to refuse:
pg_duckdb declines while `duckdb.force_execution` is on. An executor that
can run again can do so in another context. A portal read in parts can be
read by the client or by nested code, through FETCH or Execute. An executor
outside a portal, such as the query of a value-per-call SQL function, runs
again at each later FETCH of an outer cursor. Either can run again after
`BEGIN`, `SET TRANSACTION READ ONLY`, `SAVEPOINT` or `SET ROLE`. PostgreSQL
cannot take over once rows have been sent, so a provider must attest each of
those contexts before it serves such an execution. A portal that nested code
reads, such as the SPI cursor of a PL/pgSQL loop, is an SPI invocation,
whatever statement of the client runs that code.
An execution that `WHERE CURRENT OF` can reach stays native whatever a
provider declares, because the installed provider state exposes no current
relation or tuple. Backend traces associate nested decisions with the user
statement and preserve the client's receipt. The PostgreSQL scans that a
registered provider's own engine starts inside a statement are not traced.
Those of an engine that `pg_qi` does not recognise are traced as nested
decisions, because nothing tells them apart from the statements of the user.
Client-facing failures during executor startup and execution record their
stage and SQLSTATE in `pg_qi.qualified_evidence`, including when the statement
has no carrier. A failed run of an executor that the client started is the
client's even when nested code drives it, as PL/pgSQL does when it fetches
from the client's cursor. Only superusers can read that setting, and it
holds the session's latest client decision. Nested decisions are recorded
only in DEBUG1 server traces. Those traces, which also repeat each client
decision, go where PostgreSQL sends DEBUG1 messages: to the server log under
`log_min_messages`, and to the session itself when its `client_min_messages`
admits them, whatever its role. A session therefore sees the decisions of
its own statements only.

The provider receipt binds directional transport records to the exact
candidate and provider build. The result records cover the visible
PostgreSQL descriptor and the required wire formats. A resumable named
portal needs evidence for each format it can encounter through FETCH or
Execute. The provider verifies implicit casts and operation semantics for
the candidate. Any independently supplied operation module must match the
site's build and attestation records.

pg_duckdb attests a fixed set of column types: boolean, smallint, integer,
bigint, text, varchar, uuid, json, date, time, timestamp, timestamptz and
numeric up to a precision of 38, which a column of a table that the read
scans must declare. Every other type falls back, among them float4,
float8, bytea, interval, bpchar, jsonb, arrays and domains, even where DuckDB
has an equivalent type, so lossy conversions stay outside the private read.
A table column that the read scans also needs a bound on its stored values:
text, json and varchar without a length need a CHECK that bounds their
`octet_length`, numeric a CHECK that excludes NaN, and timestamp and
timestamptz CHECKs that bound them from below and above by finite instants.
The provider reads those constraints under the read's snapshot and uses only
validated ones (on PostgreSQL 18 and later only enforced ones), so a column
without them falls back with `reason=transport`. Comparisons and sorts under
any collation other than C or POSIX fall back as well. DuckDB's
`TIMESTAMP_NS`, `TIMESTAMP_MS` and `TIMESTAMP_S` have no PostgreSQL source
type, and a private read only scans PostgreSQL heap tables, so those types
cannot reach a result. The lab builds have no
ICU, so nondeterministic collations are not exercised; the provider's
collation check accepts only the C and POSIX collations either way.

The site reserves capacity before the provider prepares its candidate.
A refused reservation names its cause: `capacity` when no lease is free,
`site_scope` when the request is outside the configuration the site was
calibrated for, and `site_storage` when the site cannot measure a relation.
PostgreSQL and the provider supply plan estimates. The site observes cache
residency and concurrency and reports whether the planner statistics are
current. Unconfident statistics leave the benefit unknown, with the reason
`stats_unconfident`. The benefit model uses those
measurements, delivery mode, fetch demand, result size, resource bounds and
proposal time to find a unique calibrated workload region. The region
includes held-out observations and bounds for first row, completion and the
requested partial fetch where applicable. A one-sided exact binomial test
requires at least 80 percent coverage at 90 percent confidence. Each region
fixes the shape of the native and provider plans, the runtime identity, the
invocation, the delivery and the wire formats. A shape covers node types,
resolved procedures and operators, types, collations, sort keys, column
positions and operator settings. It leaves out constants, names and aliases,
planner estimates such as group counts, cache sizes and planned workers, and
the identities of relations, indexes, constraints and roles, so the same plan
over other tables of the same shape shares the region. The row type of a
relation is left out where a variable or row constructor carries it. Other
fields that carry one, such as the argument types of an aggregate over whole
rows, the column types of a range-table or CTE entry, executor parameter
types and the types the provider transports, keep it, so a plan that passes
whole rows of a table never shares a region with the same plan over another
table. Measured costs, cardinality,
source sizes and cache residency enter the region as numerical ranges.
Planner statistics must be current.

The current pg_duckdb attestation requires a finite Linux `RLIMIT_AS`, a
configured DuckDB memory limit, and a site capacity lease. It checks process
address space, DuckDB buffers, converted scan chunks and retained result
size, along with the configured spill limit and free storage where spill is
available. Without a finite `RLIMIT_AS` every candidate is refused for
resources. A stream carries only fixed-width source values whose
conversion cannot fail, because rows are already sent when a later value is
converted. Reads of text or other variable-width values materialise. For the
same reason a stream needs free DuckDB memory for its scan chunks and queued
units, so that DuckDB never has to evict for it: an eviction fails when the
instance cannot spill. Without that headroom the read materialises.
DuckDB's queue for a stream is capped at the bound of one vector of rows, and
the declaration covers two queued units, one unit parked by each DuckDB
thread and the unit the cursor is copying. A materialised result is declared
at DuckDB's allocation granularity: one request per column and 2048-row
vector, in blocks of at least 4 KiB that grow by at most 256 KiB, an arena for
strings whose blocks double, and the chunk the cursor copies from. Nested
results are not supported. Operator trees that can retain unbounded state use
private materialization. A private read uses the DuckDB
instance that pg_duckdb has already started in the backend, and then declares
that instance's temporary-storage limit as spill. The site grant and the free
space in the temporary directory must cover it. Otherwise the read starts its
own instance, which has no temporary directory and declares no spill. When the
local file system of pg_duckdb's instance is disabled, as pg_duckdb does for
roles without the server file roles, a spill cannot reach its temporary
directory either: the read declares no spill, and running out of memory, or
a spill that the disabled file system refuses, discards the attempt before
any row is exposed. Either
instance must run the read on the backend's own thread: one DuckDB thread in
total, that one the calling thread, and no asynchronous I/O threads. The
instance a read starts creates none. pg_duckdb's instance needs
`duckdb.threads = 1` and `duckdb.async_threads = 0`. The backend then keeps a
single thread, so glibc serves it from its main malloc arena and no
per-thread arenas take address space. During candidate inspection the provider
uses conditional locks on the source TOAST relation, `pg_constraint` and
its constraint lookup index. If any of those locks is unavailable, the
provider declines before scanning or returning rows. With pg_duckdb as
the only provider, the receipt records `reason=transport` and zero provider
scans. PostgreSQL then runs its plan with its ordinary lock and interrupt
handling.

The read holds interrupts while it runs. Cancel, termination, timeouts and
a lost client connection stop it at the next DuckDB task or 64-block range
of a PostgreSQL scan, and the
statement or backend then ends after DuckDB has returned. A ProcSignalBarrier,
a request to log the backend's memory contexts and the client connection
check are served at the same points, as a native heap scan serves them at
each page; other interrupts wait until DuckDB returns. A TOAST read takes its
locks without waiting: when another transaction holds one, as REINDEX of the
TOAST index does, the read returns to PostgreSQL with `resource_completion`
before it exposes any row, and PostgreSQL's plan waits interruptibly. If the
process exits inside a DuckDB call without unwinding, as a wait does when
the postmaster dies, the read's DuckDB objects are left alone so that the
exit does not wait on the lock that call still holds.

The private shutdown suite observes a scan from the active SELECT in the
target backend before ending the test postmaster. With PostgreSQL worker
I/O it also requires the backend to be in an `AioIoCompletion` wait.
Servers without worker I/O use the active scan as the precondition.
A missing observation produces `NOT_RUN` and fails the gate. The suite
then restarts the cluster and checks a new query.

A materialising read that cannot read or convert a stored value, such as
text that is not valid UTF-8, compressed data that cannot be decompressed or
a value stored out of line whose TOAST data cannot be read, returns to
PostgreSQL before it exposes any row, because PostgreSQL reads only the
values its own plan needs and returns stored text unchecked. For the same
reason pg_duckdb keeps a filter on a column whose stored values can be
compressed or stored out of line above its PostgreSQL scan, where DuckDB
evaluates it on values the protected read has converted, instead of passing
it to PostgreSQL as a qual of that scan. The provider
reads each out-of-line value inside an internal subtransaction. When the read
fails, rolling that subtransaction back releases what the TOAST read held,
such as its relations, index scan, buffer pins and buffer I/O, before the
native plan runs. A successful read is rolled back as well, because
committing the subtransaction would advance the command counter of a
statement that has used its command ID, such as an INSERT that calls a
function. A rollback ends the progress report of an enclosing command, so
pg_duckdb declines reads while a command such as COPY reports progress. Like
any subtransaction abort, it also drops the `pg_qi.decision_v2` observations
still pending for statements that another routing mode planned in the same
transaction. A failure to start or end that subtransaction aborts the statement. A PostgreSQL
error raised inside the provider keeps its SQLSTATE and fields, but its
source location is the provider's. The provider's source scan runs its own
`ExecutorStart`, so other executor hooks see an extra statement and the
relation's permissions are checked again.

The benefit envelope compares both latency measures with the same required
savings. It can reject a candidate when even the optimistic comparison
misses the margin. A pass requires both conservative comparisons to meet
the margin under calibrated ranges, trustworthy statistics and verified
resource limits.

### Preconditions

`qualified` routing delegates only when all of the following hold. Otherwise
every SELECT keeps its native plan, and the receipt names the cause.

- `pg_qi` owns the outermost planner hook, so it is loaded after every other
  library that installs one. Otherwise it captures no carrier, and every
  SELECT reports `not_observed;reason=capture`, unless a current provider
  attests native plans: such a provider is still asked, without a carrier.
- A current provider is registered. A provider is current when its interface
  version, size and PostgreSQL version match, it names its builds and
  attestation, and it accepts the planner that `pg_qi` calls. The pg_duckdb
  provider accepts only its own planner hook, which must call
  `standard_planner` directly, and only when no library has set a
  relation-path, join-path, join-search or upper-path hook (on PostgreSQL 19
  also a planner setup, planner shutdown or join-path setup hook). Without a
  current provider every SELECT reports `not_observed;reason=provider`. Any
  other library that installs one of these hooks, such as pg_stat_statements,
  therefore keeps every SELECT native: loaded before pg_duckdb or between
  pg_duckdb and `pg_qi` it gives `reason=provider`, and loaded after `pg_qi`
  it gives `reason=capture`.
- When site calibrations are registered, a window of one of them admits the
  native plan's startup cost, total cost and row estimate. These are the
  workload axes known when the plan is made. Otherwise the planner attaches
  no carrier, the executor asks no site or provider, including one that
  attests native plans, and the receipt is `not_observed;reason=uncalibrated`.
  Cheap reads outside the calibrated workloads, such as point reads by key,
  still pay for the planner's copy of the analysed query and the current
  providers' identities, the check itself, and at `ExecutorStart` a walk of
  the plan state, the check again and the receipt.
- A site calibration matches the exact PostgreSQL, `pg_qi`, provider and
  engine builds and the provider's attestation. Otherwise the reason is
  `calibration`.
- pg_duckdb refuses with `reason=context` when:
  - the pg_duckdb extension is not created in the database, or the current
    role lacks the privileges of `duckdb.postgres_role`, which is the
    bootstrap superuser unless configured, so that by default only
    superusers are served;
  - the database encoding is not UTF-8, `duckdb.force_execution` is on, the
    server is a standby, or a command reports progress, as COPY does;
  - an `ExecutorCheckPerms_hook`, `object_access_hook` or `needs_fmgr_hook`
    is set, as pgaudit and sepgsql do;
  - the transaction is SERIALIZABLE, REPEATABLE READ without being read-only,
    or a read-write transaction block, or it has an assigned transaction ID;
  - the read is a scrollable or holdable cursor, which includes a plain
    `DECLARE ... CURSOR` over a plan that can scan backward, because
    PostgreSQL then makes the cursor scrollable and the carrier keeps the
    native plan's backward-scan support (declare it `NO SCROLL`), its
    first run is inside a subtransaction or after a role change, or it is
    nested work other than an SPI statement in a read-only transaction;
  - it would read through the instance that pg_duckdb has started, and
    `duckdb.threads` is not 1, `duckdb.async_threads` is not 0, external
    access or extension autoloading is on, `duckdb.allowed_directories` is
    set, or pg_duckdb's own connection has an open DuckDB transaction;
  - it would start its own instance, and `duckdb.max_memory` is not positive.
- pg_duckdb also needs a finite `RLIMIT_AS`, without which it refuses with
  `reason=resource`.

### Receipt fields and reason codes

`pg_qi.qualified_evidence` takes one of these forms in version 1:

- `none`: no SELECT has been recorded yet in this session, or a `DISCARD ALL`,
  `RESET ALL`, `SET ROLE`, `RESET ROLE`, `SET SESSION AUTHORIZATION` or
  `RESET SESSION AUTHORIZATION` has reset the receipt since.
- `pending`: the client's executor has started and not run yet.
- `not_observed;reason=R;engine=E`: no decision was made. `R` is `explain`
  for EXPLAIN without ANALYZE, `executor` when the statement has no executor
  state, `side_effects` for row marks or a data-modifying CTE in a statement
  without a carrier, `downstream` when a provider's own planner integration
  runs the plan (`E` then names that engine), `uncalibrated` when calibrations
  are registered but no window of any of them admits the native plan's
  startup cost, total cost and row estimate, so the planner attached no
  carrier and no site or provider was asked, `capture` when a provider is
  current but no carrier was captured for another reason, and `provider` when
  no provider is current.
- `failed;stage=S;sqlstate=X;reason=R;provider=P`: the statement failed at
  executor stage `S` (`start` or `run`) with SQLSTATE `X`. `R` is how far the
  decision had come: `executor` when the executor failed to start,
  `native_executor` when an executor without a decision failed, `provider`
  while provider `P` prepared its candidate, the gate that was being
  evaluated when the error came from that evaluation, `selected` once `P` was
  chosen, including a materialisation that failed while it ran, and
  otherwise the reason of a decision after which the native plan ran and
  failed. `P` is `none` when no provider was asked.
- `denied`: the current user is not a superuser. The utilities that reset
  the receipt to `none` include every utility that changes the session's
  roles. A role change that runs none of them does not reset it: the role
  that `SET LOCAL ROLE` set reverting at COMMIT or ROLLBACK, a `SET ROLE`
  undone by an aborted transaction or a rolled-back savepoint, and
  `set_config('role', ...)`. After such a change the receipt can still show
  the last decision made under the earlier role; only superusers can read it
  either way. A role that
  SECURITY DEFINER function or a function's `SET` clause takes on for its
  duration does not affect who may read it, wherever that function runs: in
  the statement, in a domain check while Bind reads a parameter, or in a
  function that the planner folds.
- The decision record: `sequence`, `engine`, the gates `eligible`, `safe` and
  `beneficial`, `provider_scans`, `reason`, `delivery`, `proposals`,
  `invocation`, `protocol`, `provider`, `plan` and `profile`, and, once the
  workload has been measured, `workload` with the benefit axes in the order of
  `QiBenefitWorkloadAxis`.

The `reason` of a decision record is one of:

- `selected`: a provider runs the statement.
- `context`: the router keeps this execution native (parallel mode, routing
  disabled, a cursor that `WHERE CURRENT OF` can reach, a role changed since
  executor start, an instrumented executor, a data-modifying CTE, row marks or
  a changed snapshot), or a provider refused its context.
- `volatile`: a volatile or side-effecting expression in the query or plan.
- `provider`: no current provider was asked, or the one asked declined
  without a refusal code.
- `capacity`, `site_scope` and `site_storage`: the site refused the
  reservation, as described above; `site_refusal` is a refusal the router does
  not know.
- `calibration`: no calibration matched the builds and attestation, it is no
  longer current, or the snapshot changed during the proposal.
- `attestation`: an operation module of the candidate does not match the
  calibration's records.
- `capability`: the candidate lacks a required proof, a required context or an
  entry point that its delivery needs, or the snapshot, command ID or role
  changed before the vote.
- `descriptor`: the candidate's columns differ from the plan's result.
- `plan_evidence`: the provider's plan evidence does not match the candidate.
- `transport`: no transport record covers a column, a Bind value or a wire
  format, or the provider refused for transport.
- `binding`, `semantics` and `plan`: the provider refused a Bind value, an
  operation or type, or its physical plan.
- `resource`: the candidate's declared resources exceed the site's grant, or
  the provider refused for resources.
- `resource_recent`: a materialisation of the same plan recently failed for
  capacity in this backend, or returned to PostgreSQL because a lock that
  its TOAST read needed was held by another transaction.
- `benefit`: the workload could not be measured.
- `profile_unknown`, `stats_unconfident`, `unfavourable`, `within_margin`,
  `limits_unverified`, `input_invalid` and `arithmetic_overflow`: the benefit
  gate did not pass. No single calibrated region contains the workload, the
  planner statistics are not current, even the optimistic comparison misses
  the required saving, only the optimistic comparison meets it, the resource
  limits are unverified, or the measurements are inconsistent or overflow.
- `deadline`: a statement or transaction deadline does not cover the measured
  bounds of the provider attempt and a native retry.
- `resource_completion` and `source_data`: an approved materialisation was
  discarded before it exposed any row, and the native plan ran.
- `provider_contract`: a provider voted twice, supplied an unknown refusal
  code or passed a malformed candidate to the vote. The vote requires a
  candidate with the expected provider and exact request pointer, a plan
  token, a nonzero fingerprint and a supported delivery mode. A provider
  that declines after this refusal leaves PostgreSQL's plan available.
  A provider that breaks the interface in another
  way, such as committing without an approved vote, changing the snapshot or
  initialising scans that it then declines, raises an internal error (XX000,
  "did not honor the decision"), and the receipt records
  `failed;stage=run;sqlstate=XX000` with the reason reached so far.

### Provider order

`pg_qi` asks providers one at a time, in the order of the provider registry.
Each provider library adds itself to the front of the registry when it loads,
so the most recently loaded provider is asked first. For libraries in
`shared_preload_libraries`, that is the one named last. A provider is asked
only if its registration is current and, when the plan carries the analysed
query, if the same provider build and attestation were recorded while the plan
was made. The provider then proposes a candidate under each site calibration
that matches its build and attestation, in the order of the calibration
registry, and `pg_qi` applies every gate to each candidate:

- the first candidate that passes all gates runs the statement, and no later
  calibration or provider is asked;
- a benefit veto, or a `resource` or `resource_recent` veto, ends that
  provider's turn, and the next provider is asked;
- a completion refusal (`resource_completion` or `source_data`) ends the
  search, and the native plan runs;
- any other refusal moves on to the next calibration or provider.

`pg_qi` does not compare the benefits of candidates from different providers.
When two providers could both run a statement, the registry order decides.
A declined proposal is paid again at every execution, including each run of
a nested SPI statement in a loop: a site reservation and, unless the site
refuses, a provider candidate. The reference site's evidence measures that
cost for one workload.

The receipt counts every proposal in `proposals`. It names the provider of
the last attempt, which is a site reservation and the proposal that follows
it, and gives that attempt's reason: the site's refusal or the proposal's
result. When a provider runs the statement, its attempt is the last. A later
provider without a matching calibration leaves both unchanged. When no
calibration matched any provider, the reason is `calibration` and the
provider is `none`.

## Minimum fail-closed eligibility

The production classifier must positively account for every semantic field
that can affect execution equivalence. At minimum this includes:

- command and query shape;
- relation kind, inheritance, partitioning and table sampling;
- row-security and security-barrier qualifications;
- joins and join qualifications;
- target, filter, grouping, ordering, distinct, limit and offset expressions;
- aggregates, windows, subqueries, CTEs and set operations;
- functions, operators, casts, collations and data types;
- volatile or side-effecting expressions; and
- bound, unbound and parameter-dependent values.

Absence of an explicit safe rule is an ineligible result. A catalogue lookup
failure, unknown AST node or unsupported provider state is also ineligible.

## Prepared and generic plans

The decision is attached to plan creation. Reusing a cached generic plan does
not create a fresh policy decision. Replanning after invalidation does.

The experimental `bound` mode applies the same procedure during custom
planning in extended-protocol Bind. A request requires a matching rule for
the actual typed values, reviewed equivalence and sufficient measured
savings. Generic planning passes through. See
[prepared statements and bound routing](phase7/PQ7-12-plan-lifecycle.md#delegation-with-bound-values).
Disabling `pg_qi` affects future planning; it does not revoke an already cached
plan. Any requirement for per-execution revocation belongs to a separately
designed executor control.

In `qualified` mode the cached plan carries only the analysed query next to
the native plan. Every execution of a custom or generic plan is decided again
at its first `ExecutorRun`, for its own snapshot, inputs, provider build and
calibration. Disabling routing affects the next execution.

## Fallback contract

`pg_qi` fallback is conservative non-intervention:

- ineligible, unknown or unavailable policy means no `pg_qi` force request;
- a declined delegation request leaves the downstream plan authoritative;
- an external force request remains external and is not relabelled as a
  `pg_qi` decision;
- downstream errors propagate unchanged; and
- no automatic executor retry is performed.

In `qualified` mode a provider refusal leaves the preserved native plan to
run. An approved private materialisation that runs out of provider memory or
temporary storage, including a spill that its disabled file system refuses, or
that meets a stored value it cannot read or convert, is
discarded before any row is sent, and the native plan runs instead with the
reason `resource_completion` or `source_data`. Those are the only retries.
Any other provider error takes the normal error path with its SQLSTATE,
whether or not the provider has committed to a result.

Fallback must not be described as guaranteed PostgreSQL execution when an
external force or an unrecognised provider may still determine the engine.

## Reason-code rules

Reason codes are lower-case ASCII identifiers. Their meaning is immutable
within a contract version, precedence is deterministic, and new codes are
added without reusing old values. Consumers must accept and preserve unknown
codes.

The first production version must reserve distinct families for:

- disabled or unavailable control state;
- external force provenance;
- classifier rejection;
- policy rejection;
- delegation request and decline;
- plan verification failure; and
- poisoned cleanup state.

Prototype classifier names may be adopted only after their coverage and
precedence are reviewed as part of the production API.

## Required implementation evidence

Controlled routing must remain default-off and must not be considered
release-ready until the implementation proves:

- production classifier coverage and negative tests for every unsupported
  semantic family;
- planner-hook chaining with another hook on each supported PostgreSQL major;
- balanced frames and GUC restoration on success, subtransaction error and
  propagated error;
- production nested/re-entry handling;
- masking and restoration of parent-owned force for unsupported nested work;
- external-force provenance without false policy attribution;
- custom, generic, reused and invalidated plan semantics;
- authoritative engine verification and the unknown/unverifiable path;
- absence of test controls from the production artefact;
- absence of network operations on hook paths; and
- stable reason-code compatibility tests.

All supported PostgreSQL and pinned `pg_duckdb` combinations must pass the
same acceptance suite. A human review is required before enabling routing in
the default production build.
