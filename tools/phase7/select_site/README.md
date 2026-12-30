# Measured site for qualified SELECT routing

`qualified` routing delegates a SELECT only when a site calibration bound to the exact PostgreSQL, pg_qi, provider
and engine binaries shows a benefit. This directory holds a reference site module and the tools that calibrate it
from paired measurements. The functional suites in `tests/phase7/select_carrier` use a fixture site with synthetic
windows instead. Their latencies are not measurements.

- `qi_measured_site.c` registers the calibration through `src/include/pg_qi/qi_select_route.h`. It reserves one
  cluster-wide capacity slot and refuses requests outside the configuration it was calibrated for: a read-only
  transaction, a server that allows at most five connections, 4 MB work_mem and the 3 GiB RLIMIT_AS
  (`site_scope.h`, checked by `tests/phase7/verify_site_scope.sh`). The connection limit is only an upper bound. For
  each request the site counts the client connections of the whole server, whatever database they use, and reports
  them as concurrent queries, and a confirmed window must hold that count. `SHOW qi_select_test.connections` gives
  the same count, and `SHOW qi_select_test.capacity` shows whether a read holds the slot. Four connected sessions
  therefore never mean four delegations: the one slot lets one read delegate at a time, and any other read that the
  site would admit gets `capacity`. When the client connections occupy every CPU the backend may run on (its CPU
  affinity mask), the site also refuses with `capacity` before it samples anything: a delegated read is one
  continuous CPU burst and would hold a CPU that the other sessions' short reads need (PQ-91). An unavailable
  or empty backend affinity mask also gives `capacity`. The site scope contract test covers the affinity adapter.
  The site samples OS cache residency with `mincore` for the heap, TOAST
  and index files of the relations the plan reads. A relation it cannot sample, such as a partitioned parent, a
  foreign table or one whose heap, TOAST or index file has reached the segment size (1 GiB in a default build),
  makes it refuse with `site_storage`. It requires independent evidence that the calibrated data and planner
  statistics still apply, and it digests the effective settings and measurement seal into the runtime identity.
  The unbound functional reference passes `stats_confident=false`, so otherwise eligible requests preserve the
  native plan with `stats_unconfident` and no provider scans. The actual measured site requires the real seal
  described below. Updating the cumulative counter or
  clearing its cache cannot create a proof. `build_ids.h` binds it to the binaries and a validity
  window, and `windows.h` holds the fitted workload windows. Before it samples anything, it refuses with
  `site_scope` a request that no fitted window could hold on the axes the native plan and the request already fix:
  native startup cost, total cost and rows, fetch demand, invocation and output formats. pg_qi itself attaches no
  carrier to a plan whose native cost and rows are outside every window (`not_observed;reason=uncalibrated`).
  Workload version 5 keeps the physical plan identity stable across instance
  states and treats execution class as a distinct categorical axis.
  `calibration.json` records separate verified windows for initial creation,
  reuse and reinitialisation of the private instance for each SQL form. No window
  holds the class of pg_duckdb's shared instance, so a read on it keeps the native
  plan (`profile_unknown`).

  The functional `check_measured_stats.sh` covers the actual reference site and a separately bound verified
  fixture. The fixture build validates its exact data before testing, uses synthetic collecting windows and
  checks the fixture's relation identity and frozen heap state. Its controlled fixture excludes maintenance
  resealing or restoration from a copy after setup, and has no concurrent heap writes during the proof and vote. This makes the
  visibility-map count applicable to the quiescent fixture. Actual positive provider execution can then be
  observed, and ordinary committed heap changes invalidate the fixture proof. This proof cannot be compiled
  into fitted windows.
  For actual measurements, `prepare.sh` independently checks all 2,100,000 logical rows of `comparison_heap`
  after the final committed load and `VACUUM FREEZE, ANALYZE`. It captures the binary catalogue fingerprint
  and the exact main-fork SHA-256 after a clean checkpoint and stop. `seal-binding.json`, `site-binding.h`
  and `prepared-seal.sha256` retain this proof. A dedicated site worker acquires `AccessExclusiveLock`, flushes
  the relation and re-verifies its identity, frozen state, catalogue fingerprint and file digest at each startup.
  It then holds session `ShareLock` on the heap and the database-local `pg_index` catalogue without an active
  transaction snapshot. Regular `CREATE INDEX` can take `ShareLock` on a heap, so the catalogue lock also protects
  the bound no-index definition. The worker publishes the full seal identity
  only after excluding pre-existing regular client plans. The worker does not count as a client connection.
  The actual site requires this identity for collecting and fitted windows. During reservation, before provider
  planning and capacity acquisition, it takes compatible conditional transaction locks on both relations and
  rechecks readiness and the frozen state. An error or backend exit during the proof cannot strand the slot;
  a reservation that loses the capacity race releases only its newly acquired locks. At the
  vote the callback only checks the retained attestation and the atomic readiness flag. Fitted windows
  also carry and check the full seal identity. Old windows cannot qualify another seal. The paired samples, fitted calibration and independent confirmation all carry the same seal identity.

  This guard belongs to the isolated, read-only reference benchmark. Ordinary modifications and conflicting
  maintenance of the sealed heap and index definition changes in the database wait behind these locks. Create
  unrelated indexed tables before loading the site, as QIB-06 does. Unrelated ordinary heap writes remain
  possible. Row-locking clients, privileged direct catalogue writes and external storage alterations are outside
  the profile. The guard stops on site shutdown, normal termination or expiry;
  its readiness becomes unavailable before the session lock is released. A transaction that proves applicability
  and acquires the capacity lease retains both locks until transaction end, including when a later vote refuses
  delegation. Routing `off` stops adoption and the reference guard continues to protect
  the heap until site shutdown or revocation. A stopped QIB-06 copy is eligible only after its own startup verifies
  the same exact seal. Unrelated datasets stay native.

  `run-all.sh` preserves the fit, independent validation, confirmation and runtime acceptance thresholds. It also
  runs `check-seal.sh` on stopped copies of the reference heap: actual simple and Bind delegations, normal write and
  analysis exclusion, guard termination, cached and fresh low counters after a committed ordinary change,
  statistics-only changes, and refusal of old windows under a new genuine seal. A separate test-only site build
  interposes the visibility-map call to exercise a controlled reservation error, normal backend termination,
  recovery within the same postmaster, and guard revocation between the initial proof and the vote. The latter must refuse natively while the transaction
  retains protection. These controls are outside the timed measurement. Previous results are historical
  evidence for their exact builds.
  Each window also carries its held-out pairs for first row and completion:
  how many independent validation pairs met the window's saving. pg_qi delegates only when a one-sided exact sign
  test shows at 95 percent confidence that more than half of them did. `margin_evidence.py` holds that rule and the
  stage checks. Fewer pairs or a lower confidence give `margin_unvalidated`, and a near tie or a noisy holdout gives
  `within_margin`.
- `prepare.sh PG_PREFIX PG_DUCKDB_SOURCE WORK_ROOT` creates a new measurement directory for the binaries installed in
  `PG_PREFIX`. Each attempt has its own benchmark database, provider variant and logs. A phase checks the prepared
  checksums before it runs and saves its own evidence. A failed or expired attempt remains in the retained
  evidence. The [versioned monitored qualification and retest protocol](../../../docs/qualification-retest-protocol.md)
  defines the complete prospective attempt sequence, terminal outcomes and rules for a later new plan. For a source
  export, pass the recorded release SHA in `PG_QI_BUILD_ID`. If the provider was
  built with compilers other than the PostgreSQL defaults, pass the same
  `PG_DUCKDB_CC` and `PG_DUCKDB_CXX` when preparing its replacement variant.
  The beta verifier reads the pair from the installed build manifest and checks
  their versions before preparing the site.
- For the monitored pilot, use `prepare.sh PG_PREFIX PG_DUCKDB_SOURCE WORK_ROOT top off`
  (or `top on`, `all off`, `all on`) and run that attempt's `run-all.sh`.
  The prefix must contain the stock PostgreSQL 18.7 pg_stat_statements binary
  from the same PostgreSQL build. Each attempt binds the loaded monitor ELF
  build ID and the selected profile, preloads pg_stat_statements after
  pg_qi, records the exact monitor checksum, and measures with
  `compute_query_id=on`, `track_utility=on`, `max=5000` and `save=on`.
  Keep these settings in every measurement phase. The fit, validation,
  independent confirmation and workload/capacity gates remain the same.
  `check-pgss.sh` verifies client query ID, calls and planning counts, row
  parity and the inclusion of actual DuckDB work in pg_stat_statements
  execution time on the fitted site. The profile's nested accounting and
  native refusals are also checked, along with cancellation after an observed
  provider scan, rollback, released capacity and a successful subsequent
  delegation. The standalone
  [PGSS fixture](../../../tests/phase7/pgss_probe/check.sh) exercises the
  supported and unsupported hook vectors with synthetic windows.
  [Monitoring contract](../../../docs/production-decision-contract.md#monitored-hook-chain).
  Use the versioned qualification protocol for a candidate-level claim covering the four profiles. It records
  the plan before execution, every attempt and phase exit, all raw and failed outcomes, and the verified claim matrix.
- Every measured lane records the stage report of its run (`pg_qi.select_stage_timings`). The fit and the
  confirmation check that each report belongs to its run and lies inside the client's completion time, and they
  report median planning, proposal, transport, provider, conversion and delivery times. `calibration.json` (schema
  `pg_qi.select_site.v4`) lists the training and validation inputs, and `report.py` refuses a confirmation that
  reuses one of them. Its windows are named after the SQL form, instance class and session count
  (`literal-reused-4s-<hash>`). Training records the live backend CPU affinity. Validation, confirmation and the
  runtime checks require the same mask. A session-count group can fit a window only when that mask leaves a CPU
  available for delegation. Each included group keeps its full pair counts and limits.
  The fitted header embeds the exact CPU IDs and the runtime checks them before sampling storage or proposing a
  provider. A changed mask with spare capacity returns `site_scope`. Historical evidence without a measured mask
  remains readable offline and requires fresh calibration for live activation of the rebuilt site.
- `PGQI_SITE_FAMILY=grouped prepare.sh PG_PREFIX PG_DUCKDB_SOURCE WORK_ROOT` prepares the separate unmonitored
  grouped family from `grouped-heap.sql`. Its single nullable `smallint` key, direct `COUNT`/`SUM` values,
  typed `bigint` predicate and explicit `NULLS FIRST` ordering have their own fitted windows.
  The measurement records the complete ordered text row stream's SHA-256, row count and exact descriptor,
  and captures the actual first row. Each of the two prospectively defined cost regions has disjoint fitting,
  validation and confirmation inputs and retains the scalar family's statistical gates. On a four-CPU host
  this requires 144, 216 and 144 pairs, respectively. See `fit-protocol.txt` for the fixed thresholds and
  previous failed-attempt boundary. The fitted windows must distinguish the regions on native cost axes.
  `check-identity.sh fitted` checks both runtime affinity and expiry against a
  confirmed grouped calibration. `check-identity.sh fixture` exercises the same runtime controls using
  synthetic collecting windows for functional testing; its results are functional evidence.
  The ordinary measured beta qualification runs both families in independent directories; its evidence verifier
  requires both actual qualifications and their exact source-bound workload manifests. Generated grouped cases
  use the fitted site for both direct SQL and typed Bind, with native refusal and input-error controls.
- `run-all.sh` runs the chain that `fit-protocol.txt` describes: the instance lifecycle controls in
  `check-lifecycle.sh`, training and validation under `fixture-windows.h`, `fit.py`, confirmation at held-out
  thresholds with the fitted windows, `report.py`, the instance class check in `check-instances.sh`, the A/B/A
  provider replacement in `check-replacement.sh`, the runtime gates in `check-gates.sh` and the point reads in
  `point-reads.sh`.
  `check-lifecycle.sh` runs `tests/phase7/select_carrier/qualified_instance_exit.py` in its `constant`, `replace`
  and `native` modes, each with 30 new backends, and fails if any backend ends abnormally.
  `check-instances.sh` runs `qualified_reuse.py` with the confirmed calibration. For each SQL form, a new, a reused
  and a reinitialised private instance must select DuckDB under its own window, with the same rows, types and
  SQLSTATE, and a changed DuckDB memory budget must fall back to PostgreSQL with a reason.
  `report.py` gives first-row and completion latency for each form and instance
  class. It reports the Bind form's Parse on its own and added to completion, because that form parses its prepared
  statement once per backend, before the measured interval. The gate checks also record, for the literal and the
  Bind, the PostgreSQL scan that pg_duckdb runs for DuckDB (`duckdb.log_pg_explain`), in `gates-report.json`.
  With four connected sessions and more than four available CPUs, `gates.py` checks the fresh and reused windows,
  first-row and completion times, declared memory and spill, each backend's peak resident memory, and the delegated
  backend's writes. Two reads that ask at once get one delegation and one `capacity` refusal. When four sessions
  occupy the available CPUs, the gate requires result parity, the `capacity` reason, and zero provider proposals
  and scans. A cooler QIB-06 cohort, three connected sessions and a second session connected to another database
  keep the read native. A connected-session control expects `capacity` at saturation and `profile_unknown` with
  spare CPU capacity.
  `session_load.py` holds the other sessions of a block.
- `point-reads.sh` creates a cluster of TAO-style tables inside the attempt and runs `point-reads.py`
  with this directory's site: object gets, association ranges and association counts by key, through literals and
  typed Binds. One backend runs three lanes in blocks that cycle through every lane order: `loaded_off` with pg_qi
  disabled, `observing` with routing off and `routed` with qualified routing. Disabled pg_qi makes no routing decision
  and still observes each statement in the production build (a decision snapshot and a digest of the plan). The
  reported overhead is incremental within the loaded stack. The clean PostgreSQL baseline for total extension cost
  is the `postgresql` arm of [QIB-06](../qib06/README.md). Each block first reads its keys once, untimed, so that no lane pays for cold pages. The whole
  measurement runs three times. Within each run the overhead of the routed lane over the disabled one is paired by
  block, because latency regimes that last several blocks affect every lane in a block alike, and the check uses the
  median of the runs' overheads. It fails unless every query kind and protocol stays within the limits in
  `point-reads.json` and unless no point read is delegated. `point-reads.json` records when its limits and method
  were fixed, the owner's decision on the ratio limit, and every revision of the method. Every read's latency is kept
  in `point-read-samples.csv.gz`.

The historical results cover one workload and one configuration. The literal form runs over the simple query protocol and the
Bind form as a custom plan, both with text results. The same query through Parse and Bind without parameters, or with
binary results, has no fitted window, and the site refuses it with `site_scope` before a candidate is planned. So does
a partial read, through a cursor or through a row limit on Execute. When PostgreSQL switches the prepared statement to
a generic plan, that plan estimates its rows without the bound value, its native cost is below every window, and pg_qi
attaches no carrier (`uncalibrated`). The windows admit only the cache residency that the fitting samples measured,
and every one of them was fully cached. The results show that a calibrated region selects DuckDB where it is faster
for that workload, including between the fitted thresholds, and falls back when the provider build changes, when a
second or third session connects (`profile_unknown`, after the provider planned its candidate), when the cache is
cooler than in every fitting sample, when another read holds the capacity slot (`capacity`), and for partial reads
and the generic plan. They also report what a declined proposal costs when the site can make one. When the backend
can run on more than four CPUs, the four-session fresh and reused instance groups have their own windows, fitted
while three other sessions loop on the native analytic read. The separate QIB-06 workload still exercises both
session counts in both cache cohorts. Other workloads, streaming delivery, partial reads, other session counts,
other cache residencies and default settings need their own calibration.
