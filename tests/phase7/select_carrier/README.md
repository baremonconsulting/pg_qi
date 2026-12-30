# Local SELECT routing feasibility tests

`check.sh` starts a disposable PostgreSQL instance with an isolated test
hook. The hook puts the original rewritten query in a copyable carrier and
preserves the native plan, PostgreSQL cost and permissions. At executor
start it restores the original plan in a portal-local `PlannedStmt`.
The test verifies that the typed tree survives custom planning and generic
cache copies, that native results and the active snapshot agree, and that
column authorisation still fails with SQLSTATE 42501 for a pruned scan.

```sh
PG_CONFIG=/path/to/private/prefix/bin/pg_config \
  bash tests/phase7/select_carrier/check.sh /path/to/new/evidence
```

`check_provider.sh` additionally builds against the feasibility header
`pgduckdb/pgduckdb_local_read.h` and uses a private prefix with the matching
provider patch installed. Its explicit test wrapper transfers analysed
literals and Bind inputs as typed slots. Cold and subtransaction probes
decline. The warm probe prepares on a private connection and records the
descriptor. The physical-plan probe intercepts the exact pinned DuckDB
planner before execution and disposes the candidate. In the two successful
physical probes it checks for one PostgreSQL source scan, zero pushed
filters, no nested PostgreSQL execution and no shared DuckDB transaction.
A subsequent savepoint must succeed. The normal query supplies the client
result in the inspection test.

The adoption test keeps the carrier at the top of the executor for its
fixture. The executor checks the ordinary PostgreSQL permissions at Bind.
The saved heap path initialises at Bind and retains its usual relation
reference and built-in function permission checks.
The first Execute gives the provider the active snapshot and typed inputs.
The pinned DuckDB result collector sees the exact plan retained for
execution before any scan initialization. On acceptance the scan verifies
the same operator and binding, and an isolated cursor returns the rows. The
saved native child reads rows when selection declines. The private provider
scan uses the already locked heap relation and numeric attribute positions.
It checks for cancellation between bounded heap ranges and output vectors.

The protocol test compares binary RowDescription and output with PostgreSQL,
checks the heap lock at Bind, and commits a concurrent update before Execute.
It also checks partial execution, read-only and write-before-read pipelines,
holdable and backward cursor fetches, a column permission failure and an
interrupted accepted route. Additional cases compare same-session DDL with an
open portal, execute while a concurrent REINDEX holds an index lock, and
verify SQLSTATE on an accepted scan error. The fixture uses one warm
single-threaded local provider, a UTF-8 database, ordinary heap scans and a
read-committed snapshot. It also covers presorted integer COUNT DISTINCT
and count-only scans with gaps in tuple visibility. Variable-width source
columns qualify when constraints visible to the portal's snapshot bound their
size, and the provider detoasts their values itself. Reads of text or other
variable-width values materialise. A stored value the provider cannot read
or convert, such as damaged compressed data, text that is not valid UTF-8 or
an out-of-line value on a TOAST page that fails verification, returns the
read to the native plan before any row is sent. The suite damages that page
while the server is stopped, and checks that the routed read returns the
native rows without leak warnings and that a full read fails with
PostgreSQL's own error. It also checks that the backend keeps a single thread
with both DuckDB instances, that a portal read again after `SAVEPOINT` or
`SET ROLE` goes only to a provider that can resume it there, and that a
cursor `WHERE CURRENT OF` can reach stays native.

The local-read provider attests transport for the retained scan, each typed
parameter and the physical output. Its type catalogue is exposed through a
versioned rendezvous variable. In shadow, `type_uses` and `type_rules` count
visited type sites and advertised transport rules. A partial walk can
report a prefix of the query.

The wire oracle checks both input and output formats and uses a fresh
engine receipt for each case. It covers PostgreSQL numeric display scale up
to 38, text and a `varchar(18)` column with C collation, dates and time
precision, timestamp ranges and DST instants, UUID, and exact JSON bytes.
The provider declines an unknown domain, lossy numeric inputs, out-of-range
timestamps and a deliberately mismatched slot. Stored numeric and timestamp
columns qualify when CHECK constraints visible to the portal's snapshot bound
their values. Unbounded columns use the native plan.
The native descriptor drives PostgreSQL's result encoding in either lane.
The probe (interface version 5) also checks the same WHERE predicate and output
provenance for COUNT operations on the physical path selected at Execute.
It includes binary C/POSIX comparison, signed widening, and the engine's
shared input and scalar branches for multi-DISTINCT aggregation.

```sh
PG_CONFIG=/path/to/private/prefix/bin/pg_config \
PG_DUCKDB_SOURCE=/path/to/patched/pg_duckdb \
  bash tests/phase7/select_carrier/check_provider.sh /path/to/new/evidence
```

The carrier probes run in private instances with local sockets and automatic
teardown. `check_qualified.sh` runs `qualified_protocol.py`,
`qualified_capabilities.py` and `qualified_portals.py` through the pg_qi
`qualified` mode, and last `qualified_exit.py`, which kills the postmaster
while a delegated stream waits for I/O and checks that the backend exits and
the server starts again. They use a private site, `pg_qi_select_site_lab.c`, whose
calibration matches the installed binaries. Its windows are synthetic and
copy each workload's identities, so the suites test the decision logic, not
latency. The measured site in `tools/phase7/select_site` produces real
calibrations. `pg_qi.qualified_evidence` is visible to superusers and keeps
the client's last decision. Nested decisions appear in DEBUG1 traces, which
`check_qualified.sh` checks against each statement's context.
It checks Bind-only startup, fresh engine evidence, binary input and output,
declines outside the calibrated type or capacity scope, reservation release,
SQLSTATE at Bind and inside a selected scan, recovery after a suspended
portal fails below a savepoint, and a positioned update on a native
protocol portal.

`qualified_feedback.py` delays the real client execution after successful
private adoption, within the test-only executor hook. It checks successful
DuckDB receipts and native-only protocol parity, distinguishes the existing
time-budget refusals and errors, and exercises suppression, context isolation
and two cooldown-separated healthy trials. It verifies the policy with stage
diagnostics disabled as well. Set `QI_SELECT_FEEDBACK_EXTENDED=1` when running
`check_qualified.sh` to exercise persistent slowness, bounded recovery trials
and history saturation. The synthetic timing windows exercise the policy.
Actual fitted-site latencies require independent measurement.

`verify_feedback_clock.sh` links the production feedback, calibration, budget
and monotonic sampler in a standalone sanitizer-checked executable. Injected
clock reads exercise reversible wall-clock expiry, monotonic cooldown and
strike boundaries, invalid readings at check/admission/completion, sticky
budget exhaustion, exact identity changes and reset. The host clock stays
untouched. Production routing CI and the installed-stack qualification both
run this contract. The PostgreSQL 19 executable supplies the fixed standalone
instrumentation state declared by its pinned headers and verifies that the
checked sampler retains its monotonic system-clock source when TSC is selected.
