# Production decision contract

## Status and scope

The production configuration accepts `off`, `shadow` and `qualified`.
`off` is the default. `shadow` adds passive evidence for the ordinary
PostgreSQL planning path. Only `qualified` can select a provider, using
versioned evidence for an actual SELECT execution.
[Beta operator guide](public-beta.md) · [Configuration and evidence](configuration.md)

## Decision record

The V3 shadow snapshot records the effective mode at observation time,
context, force provenance, the observed engine, a verification state and
separate P0 and SELECT subrecords. Its policy is `pass_through`, its
activation barrier is closed and `request_applied` is off. A positive
match at the authoritative planner boundary verifies the presence of a
downstream DuckDB plan. An absent match leaves observation unknown.
[Shadow snapshot wire contract](configuration.md#shadow-snapshots)

The qualified receipt records the provider decision for the actual
execution. It identifies the engine and the gate outcomes, reasons and
initialised provider scans available for that execution.
[Qualified receipt fields](#receipt-fields-and-reason-codes)

## Ordered decision procedure

1. Preserve externally owned provider force and identify whether the planning
   invocation is attributable to the client.
2. Call the saved downstream planner once per invocation. In shadow, gather
   both evidence lanes from that plan and publish one attributable event.
3. In qualified mode, carry the analysed candidate alongside the preserved
   native plan. At the first executor run, evaluate the actual invocation
   and snapshot against the current provider capabilities and calibration.
4. Commit to provider execution only after eligibility, safety and benefit
   pass for the same candidate and the resource grant is valid. On refusal
   before commitment the preserved native plan runs, subject to downstream
   engine ownership.

Planner and executor hooks operate on local state and propagate errors
with their SQLSTATE. The qualified fallback rules describe the cases in
which the provider can decline a private result before exposing rows.
[Fallback contract](#fallback-contract) · [Historical planner-time decisions](phase4/PGQI-4B-controlled-routing.md)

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
error path. A qualified provider must register the versioned cooperative
attempt-budget interface for its own loaded binary. The policy below reserves
measured native retry time even when PostgreSQL timeouts are disabled.
An observed
capacity failure suppresses the same attempt briefly for the current backend
and measured resource context.

### Provider attempt budget, policy version 1

The individually calibrated provider, site and native execution context still
have to pass every existing gate. The provider registers its budget-aware
adoption callback for the exact provider registration and loaded image, using
`pg_qi.select_budget_providers.1` alongside provider ABI 14.

All preparation attempts for one decision share a one-second monotonic
allowance starting before the first site reservation. The fitted proposal-duration
axis samples that same checked budget clock before reservation and after
workload observation. A missing or regressed sample ends the attempt. Before approval, an active
PostgreSQL statement or transaction deadline also leaves the largest native
completion upper bound of that site's windows and 100 ms for cleanup.
The router checks this reserve before the site reservation and again after
it returns. Subsequent proposals retain the remaining preparation allowance,
including time spent between proposals.
At a private materialisation's final vote, the matched provider completion
upper bound is the total attempt budget, including already spent preparation
time. It must be positive and at most five seconds. The remaining provider
allowance, the matched native completion upper bound and the 100 ms cleanup
allowance must fit the remaining earliest active PostgreSQL deadline. With
timeouts disabled the same finite monotonic attempt limit applies.

The provider checks the borrowed budget predicate before approval, at bounded
scan and execution checkpoints, and immediately before making a private
materialised result committed. Exhausted preparation refuses before any scan.
An approved private result stopped at a budget checkpoint is discarded and its
resources released before native execution. Real PostgreSQL timeout,
cancellation, source errors and cleanup failures follow their existing error
contract. After a private stop has been observed, PostgreSQL processes a
pending interrupt when the provider unwinds, including one that arrived during
budget-driven cleanup. In the absence of that interrupt a cleanup error
retains its SQLSTATE and prevents fallback. The search stops on budget expiry,
including when a later provider would otherwise be eligible. A streaming decision uses the preparation
allowance until approval and then its committed-path error contract.

These are cooperative limits. An uninterruptible engine call, OS wait,
scheduling delay or cleanup can cross a checkpoint deadline. The measured
claim remains limited to independently qualified workload windows and exact
binaries. The policy provides no hard elapsed-time guarantee for arbitrary
provider or native execution. Optional stage observations and the proposal
trace report the measured routing time and subsequent execution separately.

The qualified integration suite checks both timeout and cleanup orderings,
reservation recovery, and a materialisation stopped with PostgreSQL timeouts
disabled. On an isolated test host, set `QI_SELECT_BUDGET_BENCHMARK_PAIRS=24`
when running `tests/phase7/select_carrier/check_qualified.sh` against the
exact installed stack. Its synthetic site records paired native and qualified
client durations, disjoint routing and subsequent execution durations, result
identities and receipts in `budget-evidence.json`. The separate measured-site
qualification still applies to every new provider tree.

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
The reference site has one cluster-wide lease, and for each request it
attests the client connections of the whole server, whatever database they
use. A server that allows more connections than the measured one is out of
scope, but the number of connections it allows grants nothing. A delegated
read needs a confirmed window for the attested connection count, and while
one read holds the lease every other read that the site would admit gets
`capacity`. A lease is returned when the provider
declines, when the read fails or is cancelled, and when its portal closes or
its transaction ends.
PostgreSQL and the provider supply plan estimates. The site observes cache
residency and concurrency and reports whether the planner statistics are
current. Unconfident statistics leave the benefit unknown, with the reason
`stats_unconfident`. The benefit model uses those
measurements, delivery mode, fetch demand, result size, resource bounds and
proposal time to find a unique calibrated workload region. The region
includes held-out observations and bounds for first row, completion and the
requested partial fetch where applicable. A one-sided exact binomial test
requires at least 80 percent coverage at 90 percent confidence. The region
also counts, for each of these measures, the independent held-out pairs in
which the provider met the region's required saving: its latency plus the
absolute margin below the native latency less the relative margin. A
one-sided exact sign test must show at 95 percent confidence that more than
half of such pairs meet it. The pairs are end-to-end latencies, so they
include the proposal, the provider's startup, conversion, execution and
delivery. Each region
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
Planner statistics must be current. A site's `stats_confident` attestation
requires evidence independent of cumulative PostgreSQL statistics that binds
the calibrated data and statistical assumptions to the current plan and
snapshot. A zero or low modification counter, even when freshly fetched after
clearing the statistics snapshot, cannot establish that proof. Asynchronous
publication, counter resets and intervening analysis can leave the counter and
the statistics consumed by the plan in different epochs. The classifier's
cumulative observation therefore remains `unknown`.

For the bounded reference comparison heap, the measured site has an explicit
independent seal. Preparation verifies every logical row, captures the exact
catalogue statistics and hashes the stopped heap's main fork. On each
postmaster a reference-site worker verifies the same identities, catalogue
fingerprint and flushed heap under `AccessExclusiveLock`. The worker retains
session `ShareLock` on the heap and the database-local `pg_index` catalogue
before releasing the exclusive lock, and publishes readiness only when no earlier regular client plans can survive. This scope
assumes the isolated reference read workload, with no row-locking clients,
direct catalogue writes or external storage changes. Normal heap changes,
`ANALYZE` and other conflicting maintenance cannot run against the armed
heap. The catalogue lock excludes regular index definition changes, including
`CREATE INDEX` with a compatible heap lock. Unrelated indexed fixtures are
created before loading the reference site. The worker does not add a regular client session. During reservation,
before provider planning or taking ownership of the capacity slot, the backend takes compatible conditional
transaction locks and rechecks readiness and the frozen state. An error or backend exit during the proof cannot
strand capacity. A lost capacity race releases only the reservation's newly acquired locks. The qualification
vote checks the retained attestation and current atomic readiness without
fallible PostgreSQL operations. The transaction locks protect the read if readiness is subsequently revoked
and remain held until transaction end even when a later vote refuses delegation.

An unavailable or revoked seal leaves confidence unproven and the benefit
gate refuses with `stats_unconfident` when that gate is reached, preserving
native execution with zero provider scans. The full seal identity is recorded
in the fit and confirmation evidence, checked by the fitted site, and contributes
to the categorical runtime identity. A fitted window remains tied to its exact build, seal and
expiry. Renewed isolation or preparation requires independent verification;
changed data or statistics require a new fit. Refreshing cumulative counters
alone cannot renew a seal. The [measured site](../tools/phase7/select_site/README.md)
is for the isolated reference profile; mutable workloads require their own
applicable evidence. Separate functional fixtures use synthetic windows for
actual execution tests and cannot produce a fitted performance calibration.

The [distribution applicability experiment](qualification-results/113d78c4.md)
(PQ-106) demonstrates the separate confidence gate with real receipts. Four
other ordinary heaps had all 22 workload axes within the original fitted
windows, including three materially faster native distributions. All 128
requests stayed native with `stats_unconfident` and zero provider scans.
Reloading the bound relation with a different distribution and fresh statistics
produced the same refusal in 32 requests. An independently verified new seal
with the earlier fitted header also refused all 32 requests. These observations
apply to the sealed reference site and its seven-distinct-aggregate query.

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
any subtransaction abort, it also drops the shadow snapshot observations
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
resource limits. It also requires the region's held-out pairs to confirm
the saving for every measure the envelope compares. The intervals are fitted
on other pairs, so they alone do not show that the margin holds.

### Preconditions

`qualified` routing delegates only when all of the following hold. Otherwise
every SELECT keeps its native plan, and the receipt names the cause.

- The unmonitored chain has `pg_qi` as its outermost planner hook. Otherwise
  it captures no carrier unless the [monitored hook chain](#monitored-hook-chain)
  is proved. In the unmonitored chain a current provider that attests native
  plans can still be asked without a carrier.
- A current provider is registered. A provider is current when its interface
  version, size and PostgreSQL version match, it names its builds and
  attestation, and it accepts the planner that `pg_qi` calls. The pg_duckdb
  provider accepts only its own planner hook, which must call
  `standard_planner` directly, and only when no library has set a
  relation-path, join-path, join-search or upper-path hook (on PostgreSQL 19
  also a planner setup, planner shutdown or join-path setup hook). Without a
  current provider every SELECT reports `not_observed;reason=provider`. An
  unrecognised hook in the chain keeps the SELECT native. The observed refusal
  can be `provider` or `capture`, depending on its origin and order. The
  monitored exception is limited to the exact chain below; path hooks remain
  subject to the provider's existing compatibility check.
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
  engine builds and the provider's attestation, and for monitored routing,
  the loaded `pg_stat_statements` build and effective monitoring profile.
  Otherwise the reason is `calibration` when that gate is reached; a site
  with no compatible cost window can refuse earlier as `uncalibrated`.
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

### Monitored hook chain

The monitored pilot targets the stock `pg_stat_statements` from PostgreSQL
18.7 on the qualified Linux x86_64 stack. It uses the same provider ABI and
all existing eligibility, semantic, transport, resource and measured-benefit
gates. Configure the exact preload order:

```text
pg_duckdb,/path/to/qi_measured_site,pg_qi,pg_stat_statements
```

The measured site must be built for the actual monitor binary and settings,
with calibration version 11. Omitting the site leaves the chain native. The
following table gives the outer-to-inner call order for each hook in the
reference chain, before the stock PostgreSQL implementation.

| Hook | Owners in call order |
|---|---|
| Planner | pg_stat_statements, pg_qi, pg_duckdb |
| Post-parse analysis | pg_stat_statements, pg_duckdb |
| ExecutorStart and ExecutorFinish | pg_stat_statements, pg_qi, pg_duckdb |
| ExecutorRun and ExecutorEnd | pg_stat_statements, pg_qi |
| ProcessUtility | pg_stat_statements, pg_qi, pg_duckdb |
| Shared-memory request | pg_stat_statements, measured site |
| Shared-memory startup | pg_stat_statements, pg_qi's monitor-chain verifier, measured site |
| ExplainOneQuery and emit_log | pg_duckdb |

At preload the router verifies the provider and site's hook origins and
registered callbacks using their loaded ELF images. In the postmaster's
shared-memory startup it captures the final monitoring hook vector and
monitor ELF build ID. The verifier resolves the typed GUC variables owned by
that same loaded monitor image. Every later admission checks the hook vector,
the calibrated monitor ID and the current values of those variables, including
changes made by transaction-local settings or configuration reload. Loading the monitor before or between the
inner modules, using an additional or changed hook, changing the calibrated
profile, or failing the monitor identity check leaves the native plan.
Other PostgreSQL versions use the original unmonitored routing contract.

The supported monitor settings are `compute_query_id=on`,
`pg_stat_statements.track_utility=on`, `pg_stat_statements.max=5000` and
`pg_stat_statements.save=on`. Calibrate each pair of
`pg_stat_statements.track=top|all` and `pg_stat_statements.track_planning=on|off`
separately. Keep that pair and these settings stable from planning through
ExecutorEnd of the portal. A cached carrier retains its original profile and
query ID. A changed context before delegation refuses; a changed context
after an irrevocable delegation cannot switch to the native executor.

The original analysed query ID must be nonzero and equal the original native
PlannedStmt query ID. PostgreSQL's own monitor owns its per-query timer and
stores the entry at ExecutorEnd. The router checks that timer before the
provider can run, and the outer pg_stat_statements ExecutorEnd records the
same original query ID, one call per completed execution, and the execution
time including provider work. The monitor retains its ordinary planning,
nested, utility and error-accounting semantics. Nested execution untracked
under `track=top` cannot delegate through this chain, including a cursor
started within DECLARE. The reference measured
windows cover the client literal and typed custom Bind, with materialised
text results; nested execution, generic plans or other contexts need their
own applicable proof and calibration.

The functional attribution and refusal checks are in
[`tests/phase7/pgss_probe`](../tests/phase7/pgss_probe/).
Run the [measured site sequence](../tools/phase7/select_site/README.md) for
each monitoring profile before making a benefit claim.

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

Workload version 5 carries separate identities for the provider's physical
shape and execution class. The execution class is a categorical value in the
provider build and attestation namespace. A measured provider can use
different classes for initial allocation, reuse and replacement of a private
instance. Each class requires its own calibrated interval on the exact stack.
A class without a calibrated window keeps the native plan
(`profile_unknown`), and a candidate without a class has no valid plan
evidence. The `plan` fingerprint continues to identify the inspected
candidate.

Calibration version 11 adds the monitor build identity and profile to
version 10's held-out pair evidence. A site built for an earlier version
cannot authorise a delegation. A version 11 unmonitored site declares no
monitor and a null monitor build ID.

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
- `slow_recent`, `slow_requalification` and `slow_state_full`: the matching
  materialized region is within its completion-feedback cooldown, has
  exhausted its recovery trials, or would exceed the bounded backend-local
  feedback history, respectively. These vetoes precede provider scanning.
- `slow_clock_invalid`: the completion-feedback timing observation is
  unavailable, invalidated or inconsistent with a prior monotonic sample.
  The route refuses before provider scanning.
- `benefit`: the workload could not be measured.
- `profile_unknown`, `profile_ambiguous`, `stats_unconfident`,
  `unfavourable`, `within_margin`, `margin_unvalidated`, `limits_unverified`,
  `input_invalid` and `arithmetic_overflow`: the benefit gate did not pass.
  No calibrated region contains the workload, more than one does, the
  planner statistics are not current, or even the optimistic comparison
  misses the required saving. `within_margin` means that only the optimistic
  comparison meets the saving, or that the held-out pairs do not confirm it,
  as for a near tie or a noisy holdout. `margin_unvalidated` means that a
  compared measure has no held-out pairs, too few to confirm the saving at
  95 percent confidence, or a lower declared confidence. The remaining
  reasons mean unverified resource limits, or inconsistent or overflowing
  measurements.
- `deadline`: a statement or transaction deadline does not cover the measured
  bounds of the provider attempt and a native retry.
- `budget_contract`: the provider has no unique, compatible budget-aware
  registration from its own loaded image.
- `provider_budget`: preparation or the proposed private-attempt allowance
  cannot satisfy budget policy version 1, before any provider scan.
- `resource_completion`, `source_data` and `time_completion`: an approved materialisation was
  discarded before it exposed any row, and the native plan ran.
  `time_completion` records a cooperative time budget refusal.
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
- a completion refusal (`resource_completion`, `source_data` or `time_completion`) or
  completion-feedback veto (`slow_recent`, `slow_requalification`,
  `slow_state_full` or `slow_clock_invalid`) or exhausted time budget ends the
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

The provider evidence must account for the semantic fields that can affect
execution equivalence, including the following.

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

The shadow event belongs to the attributed plan. Cached generic reuse
can retain the event, and replanning after invalidation creates a fresh
candidate. Custom planning can observe the current typed Bind values.
A generic plan can leave the values unknown during planning.

In `qualified` mode the cached plan carries only the analysed query next to
the native plan. Every execution of a custom or generic plan is decided again
at its first `ExecutorRun`, for its own snapshot, inputs, provider build and
calibration. Disabling routing affects the next execution. A portal already
committed to a provider must be closed or drained according to the STOP
procedure.
[STOP and restore](public-beta-rollback.md)

## Fallback contract

`off` and `shadow` leave the downstream plan and externally configured force
in effect. Downstream errors propagate unchanged. Verify the execution
engine independently when external force or another provider can select it.

In `qualified` mode a provider refusal leaves the preserved native plan to
run. An approved private materialisation that runs out of provider memory or
temporary storage, including a spill that its disabled file system refuses, or
that meets a stored value it cannot read or convert, or stops at its
cooperative time budget, is
discarded before any row is sent, and the native plan runs instead with the
reason `resource_completion`, `source_data` or `time_completion` after
successful private cleanup. Those are the only retries.
Any other provider error takes the normal error path with its SQLSTATE,
whether or not the provider has committed to a result.

## Completion feedback

The initial feedback policy covers the first full, forward, materialized
client execution of a read-only simple Query or custom Bind with text
results. It observes successful runs that reach the provider's end of
results, using the existing monotonic preparation-budget start through the
successful executor run. All provider preparation, materialization, delivery
and release after that start contribute to the observed duration. This lower
bound on whole-client completion includes cost outside the provider itself.
Exceeding the fitted completion upper bound establishes deviation from the
measured region. Attribution of the slowdown and present native benefit
require independent whole-client paired measurements.

The feedback history is local to one backend, with sixteen entries keyed by
the exact checked provider, calibration and matched window evidence, runtime
and plan identities, execution class, roles, monitor and request context.
Two completed overruns within sixty seconds suppress that key for thirty
seconds. A single healthy observation does not erase the first strike.
After the cooldown, a single trial remains subject to the same independently validated
region and all ordinary eligibility, resource and budget checks. Two
consecutive completed trials within ninety percent of the fitted upper bound
restore ordinary eligibility for that context. The integer nanosecond limit
is rounded down. Each trial consumes one of
four recovery attempts, and a refusal, error or incomplete run supplies no
recovery credit. Successful receipt reporting precedes the final completion
observation. If that reporting raises an error, the consumed attempt and
cleared healthy credit remain, with the cooldown anchored to admission.
If four trials fail to produce two consecutive healthy
completions, that key stays suppressed until the backend clears its local
state. Independently changed calibration evidence establishes a distinct key
subject to the existing eligibility and history limits. The original fitted
bounds remain authoritative.

First strikes age using elapsed monotonic time. The absolute calibration
validity gate separately controls eligibility. A reversible wall-clock
expiry leaves the local feedback history intact. Live suppressed and
exhausted entries remain until completed recovery or an explicit backend
identity reset. A distinct independently qualified build, seal or region
uses a distinct key, subject to the same bounded history. A full history
vetoes an untracked eligible context, including when old suppressed entries
occupy every slot.

The routing budget and completion feedback use checked samples from the
local monotonic POSIX system-clock source selected by PostgreSQL. PostgreSQL
19 exposes that source separately from the optional TSC instrumentation
clock. The checked sampler uses the system clock regardless of that
instrumentation setting. The two sources' absolute timestamps are never
combined. An invalid or regressed budget sample
exhausts the affected attempt's allowance. Feedback compares its samples with the
budget and previous valid feedback samples. An unavailable or inconsistent
feedback time latches a backend-local `slow_clock_invalid` veto until an
explicit identity reset. An invalid completion gives no recovery credit.
A veto precedes scanning on subsequent requests and retains the existing
native SQL semantics. The checked sampler validates the clock read and its
nanosecond representation. This policy assumes a functioning monotonic
source on the qualified platform.

The receipt names the inspected plan and the pre-scan veto, and the native
plan runs under the existing preparation and deadline allowances. Identity-reset
utilities clear the local history and timing latch. A restart or another
backend has its own history. Streaming, partial, scrollable, holdable, nested
and other invocations remain governed by their existing routing contracts.
The observed duration is an empirical lower bound, which excludes client
transport and later statement completion. The policy supplies a local
operational veto. Independent qualification governs wider latency and benefit
claims and the admission of new regions. The
[PQ-107 refined measured result](qualification-results/5e8e7c3f.md) records
checked-clock tests and independently fitted qualification of the corrected
runtime. The [original measured result](qualification-results/9566788f.md)
retains its exact earlier runtime and controlled observations.

## Reason-code rules

Reason codes are lower-case ASCII identifiers. Their meaning is immutable
within a contract version, precedence is deterministic, and new codes are
added without reusing old values. Consumers must accept and preserve unknown
codes.

The P0 and SELECT subrecords retain independent reason fields. Qualified
execution reasons describe the evaluated provider and execution stage.
[Qualified reason codes](#receipt-fields-and-reason-codes)

## Required implementation evidence

Release verification covers default-off startup, hook chaining on each
supported major, preservation of externally owned force, shadow parity and
provenance, custom and generic plans, reuse and invalidation, verified engine
receipts, qualified refusal and selection, and stable historical evidence
readers. The package checks exclude test-only controls. Hook operations
are local. CI runs the stock-provider compatibility matrix and a separate
exact-stack qualified suite against the declared provider and calibration.
[Compatibility and qualification gates](production-compatibility-ci.md)
