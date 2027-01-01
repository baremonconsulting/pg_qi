# Qualified-routing claim boundary

Use this matrix to assess the integrated post-beta.1 candidate for an isolated
technical evaluation. Its reference source is
[`6d5a36a`](https://github.com/baremonconsulting/pg_qi/commit/6d5a36aaf3793541760fb1c7703b808f98fc8649).
The public [Qualified beta run](https://github.com/baremonconsulting/pg_qi/actions/runs/50811505163)
and [compatibility CI run](https://github.com/baremonconsulting/pg_qi/actions/runs/50811505323)
identify the checks at that revision. Those runs predate the separate monitored pilot and calibration ABI version 11.
The published `v0.1.0-beta.1` uses
pg_duckdb 1.2.2. Its archive, measurements and release evidence are recorded
in the [public beta evidence](public-beta-evidence.md).

The [production decision contract](production-decision-contract.md) is the
normative source. Routing defaults to `off`. With external provider force
off and the reference hook chain in place, `qualified` preserves the native
plan until the actual execution passes every gate. Each evaluation requires
matching build identities, configuration, calibration and evidence.

The table below retains the historical qualification boundaries. After
PQ-101 the reference site requires independent data/statistics applicability
evidence and reports `stats_unconfident` for an unproven context. The prior
measurements apply to their exact accepted revisions and settings. Current
measured qualification binds the exact comparison heap and catalogue statistics
to an independently verified, locked reference context. A new candidate still
requires complete measured evidence. Functional fixture execution is covered
separately.

The [versioned monitored qualification and retest protocol](qualification-retest-protocol.md)
defines the prospective four-profile measurement and the exact candidate's
claim result. Each published result identifies its measured revision and
bundle. Unqualified and incomplete profiles remain visible alongside the
complete passing profiles.

The [PQ-102 measured result](qualification-results/93ce6dba.md) records four
complete passing monitored profiles for revision `93ce6dba` under its
prospectively frozen plan. The result is limited to that measured source
and reference context. The separate QIB-06 and total-overhead gates remain
applicable.

The [QIB-06 protocol](../tools/phase7/qib06/README.md) establishes the
separate clean PostgreSQL baseline and the prospective complete mixed-pilot
evaluation. The measured-site point-read gate compares the routed lane
with `loaded_off` inside the loaded stack. A passing incremental-overhead
gate leaves the total-overhead and mixed-pilot claims subject to their own
exact-candidate evidence.

The [PQ-103 measured result](qualification-results/94298763.md) binds the
clean-stock comparison to measured source
`94298763426419ff281c5fd60d45160e9ebaeea4`. The unmonitored qualification
and incremental point-read gate passed. The two prospectively declared
complete QIB-06 confirmations returned PASS and FAIL, respectively, with
the second failing the four-client cooler-cache short-read tail gate.
The complete QIB-06 status is **FAIL**. Broader mixed-workload performance
claims remain subject to a passing exact-candidate qualification. The
separate diagnostic results describe the observed stock variability and
loaded-layer costs within their recorded conditions.

The [PQ-100 integrated qualification](qualification-results/d599f796.md)
records measured source `d599f79628a24d0926b52c8a5a471f2860d0ae5e` with the
49-patch provider tree. The unmonitored qualification, fitted-site differential
and incremental point-read gate passed. Both complete QIB-06 confirmations
passed 12 of 13 gates and failed the absolute p99 overhead bound in the
same four-client cooler-cache `off` cell. The observed deltas were +153.160 µs
and +162.097 µs against the 50 µs limit. The current schema 3 verifies complete
routing receipts and calibrated private completion retries. All historical
report outcomes retain their original scope. The current complete QIB-06
outcome is **FAIL**. A [later diagnosis](qualification-results/qib06-tail-2027-01-01.md)
attributes the tail excess to measurement noise, with the storage of the host
as its largest source, and changes no outcome. Any broader measured claim
requires its own passing qualification under the applicable unchanged gates.

The [64 MB profile on a memory-backed device](qualification-results/40e29c7a.md)
records measured source `40e29c7a931dc2aaa52504babacd749f646ade97`, whose C
and SQL sources equal main `fed8de8`, with a separately fitted `work_mem` of
64 MB. Two complete QIB-06 confirmations in a row, declared in advance, passed
all 13 unchanged gates on a device in memory that completes every request
after a constant time. The qualification applies to that source, profile and
storage only. The two confirmations of the same profile on a Standard HDD
returned **FAIL**, as did those of PQ-100, and these outcomes stand. A real
disk, another `work_mem` and the grouped query family require their own
evidence.

The [PQ-105 measured result](qualification-results/fe38c6a4.md) records the
exact 49-patch provider tree and unmonitored qualification of source
`fe38c6a49d7ffe42b7ffff529e835ce76857e3ac`. It includes a bounded private-attempt
and native-fallback cost experiment, all six independently confirmed reference
windows, the incremental loaded-stack point-read gate and generated qualified
SELECT differential. Attempt-budget policy version 1 applies even with
PostgreSQL timeouts disabled. The prior monitored and QIB-06 measurements
retain their recorded source and profile identities.

The [PQ-106 distribution experiment](qualification-results/113d78c4.md)
records actual fitted reference selections, 128 matched cross-relation
refusals, 32 fully matched drift refusals and 32 further refusals whose sole
differing axis was the new seal’s runtime identity. The data/statistics seal is
an independent requirement of this reference claim even when every nominal
calibration axis matches. The separate low-NDV experiment passed the unchanged fit, independent
confirmation, runtime and point-read checks. Both skewed
distributions failed the interval-margin gate and retain collecting evidence.
Each successful experimental fit is bound to its own seal and evidence. General mutable sites and grouped SELECT require their own
qualification.

The [PQ-107 measured result](qualification-results/9566788f.md) records the
exact runtime's independent six-window reference fit, a controlled prior
behavioural reproduction and 56 paired experimental requests. Four actual
slow successes exceeded the fitted upper bound, followed by ten native
pre-scan refusals and cooldown-separated recovery in both calibrated SQL
forms. The completion feedback history is bounded and backend-local. Every
recovery attempt uses the same independent fit. The observation measures a
server-side lower bound on whole-client completion. Current native benefit,
provider attribution and broader latency claims require their own paired
evidence. The previous monitored qualification retains its original identity.

The [PQ-107 clock refinement](qualification-results/5e8e7c3f.md) verifies
checked monotonic sampling, reversible wall expiry, invalid elapsed refusal,
identity changes and reset. The corrected runtime independently passed the
72/108/72 reference pairs, 259,200 native short reads and 56 paired slowdown
experiment. Both calibrated forms showed actual repeated slow success,
pre-scan suppression and bounded two-trial recovery. The earlier runtime
retains its original evidence and recorded clock limitations.

## Historical qualified scope

| Area | Qualified evaluation scope | Contract or evidence |
|---|---|---|
| Stack | Linux x86_64, PostgreSQL 18.7 with assertions, pg_duckdb 1.2.3 with the historical pinned 48-patch series, and official DuckDB 2.0.1. The reference environment is Ubuntu 24.04 with GCC 13 and Clang 18. Match the exact build manifest. | [Historical dependency pins](https://github.com/baremonconsulting/pg_qi/blob/90a554514db519421b4666414054b657de384cb7/deps/pg_duckdb.env), [current supported stack](qualified-routing-candidate.md#supported-stack) |
| Calibration | The measured site uses schema `pg_qi.select_site.v4` and calibration version 11, bound to the exact binaries, provider attestation, settings and CPU affinity. It expires after 12 hours. Fit, validate and confirm on separate pairs. | [Measured site](../tools/phase7/select_site/README.md), [fit protocol](../tools/phase7/select_site/fit-protocol.txt) |
| Monitored hook chain | Stock PostgreSQL 18.7 `pg_stat_statements` outermost, with the exact loaded provider, measured site and pg_qi; a separate calibration for each tested `track` and `track_planning` profile. The previous unmonitored evidence remains bound to its revisions and settings. | [Monitoring contract](production-decision-contract.md#monitored-hook-chain) |
| Workload and plan | The synthetic comparison heap and its seven `count(DISTINCT ...)` aggregates, with a matching native and provider plan shape and all measured axes inside one confirmed window. | [Workload conditions](qualified-routing-candidate.md#workload-conditions), [fit protocol](../tools/phase7/select_site/fit-protocol.txt) |
| Protocol and plan type | Simple query protocol with the literal predicate, or extended query protocol with a typed Bind and a custom plan. Each execution is decided again. | [Measured site](../tools/phase7/select_site/README.md), [prepared plans](production-decision-contract.md#prepared-and-generic-plans) |
| Result and delivery | Text-format results, materialised delivery and a complete read of the calibrated single-row result. | [Measured site](../tools/phase7/select_site/README.md) |
| Cache state | Fully cached relation files in the measured OS cache, within the fitted residency bounds. | [Measured site](../tools/phase7/select_site/README.md) |
| One connected session | One client connection to the entire server, counting idle clients and connections to other databases. Separate windows cover fresh, reused and reinitialised private provider instances. | [Workload conditions](qualified-routing-candidate.md#workload-conditions), [fit protocol](../tools/phase7/select_site/fit-protocol.txt) |
| Four connected sessions | Separate fresh and reused instance windows may be fitted and confirmed only when the recorded backend CPU affinity contains more than four CPUs. On a four-CPU host, four connected sessions stay native. The reference site has one cluster-wide capacity slot. | [Measured site](../tools/phase7/select_site/README.md), [PQ-91 fit protocol](../tools/phase7/select_site/fit-protocol.txt) |
| Configuration and resources | A read-only transaction, at most five allowed connections, finite 3 GiB address-space limit, 4 MB `work_mem` (the separately fitted 64 MB profile has [its own record](qualification-results/40e29c7a.md), on memory-backed storage only), `duckdb.max_memory = 768`, one DuckDB calling thread, zero asynchronous threads and at most 512 MB of temporary files. Match the other fitted settings, provider permissions and hook preconditions. Keep external access and extension autoloading off. | [Workload conditions](qualified-routing-candidate.md#workload-conditions), [preconditions](production-decision-contract.md#preconditions) |
| Benefit | Positive semantic, transport and resource evidence, a unique current window, and a measured saving of at least 30 ms plus 5% for both first-row and completion latency, confirmed by its independent held-out pairs. | [Qualification contract](production-decision-contract.md#qualification-of-general-select-routing), [fit protocol](../tools/phase7/select_site/fit-protocol.txt) |

## Stays native

These are the refusal reasons for the reference configuration when the
corresponding gate is reached. An earlier gate can refuse the same read.
The current reference site reaches `stats_unconfident` for otherwise eligible
requests without independently established statistical applicability. Benefit
window reasons below require that proof. The [receipt contract](production-decision-contract.md#receipt-fields-and-reason-codes)
defines the complete versioned reason codes and the form of each record.

| Context or request | Expected reason | Contract or evidence |
|---|---|---|
| Read-write transaction block | `context` | [Preconditions](production-decision-contract.md#preconditions) |
| SERIALIZABLE transaction | `context` | [Preconditions](production-decision-contract.md#preconditions) |
| Standby server | `context` | [Preconditions](production-decision-contract.md#preconditions) |
| Unrecognised planner or path hook, or an unsupported monitoring order or profile | `provider`, `capture` or `uncalibrated`, according to the first failed gate. These can appear in `not_observed` receipts. | [Preconditions](production-decision-contract.md#preconditions) |
| Nested statement untracked by pg_stat_statements under `track=top` | No timed monitoring context; native execution. | [Monitoring contract](production-decision-contract.md#monitored-hook-chain) |
| Stock pg_duckdb without the qualified provider interface | `provider` | [Preconditions](production-decision-contract.md#preconditions), [README](../README.md#evaluate-the-full-qualified-stack) |
| Generic plan of the calibrated Bind query | `not_observed;reason=uncalibrated` because its native estimates fall outside every fitted window. | [Measured site](../tools/phase7/select_site/README.md), [prepared plans](production-decision-contract.md#prepared-and-generic-plans) |
| Binary output | `site_scope` | [Measured site](../tools/phase7/select_site/README.md) |
| Partial read through a forward-only cursor or an Execute row limit | `site_scope`; a cursor declared under `pg_stat_statements.track=top` has no per-query timer and refuses earlier with `capture`. | [Measured site](../tools/phase7/select_site/README.md), [fit protocol](../tools/phase7/select_site/fit-protocol.txt) |
| Connected-client count at least the number of CPUs in the backend affinity mask, or an unavailable or empty affinity mask | `capacity` before provider preparation, with zero provider proposals and scans. | [Measured site](../tools/phase7/select_site/README.md), [fit protocol](../tools/phase7/select_site/fit-protocol.txt) |
| Site capacity slot already held | `capacity` | [Measured site](../tools/phase7/select_site/README.md) |
| Unproven data/statistics applicability, including cached, delayed, zero or low modification counts | `stats_unconfident` with `engine=postgresql` and zero provider scans when the benefit gate is reached. | [Production decision contract](production-decision-contract.md), [statistics confidence](phase7/PQ7-9-statistics-confidence.md) |
| Two or three connected sessions with spare CPUs, or the cooler cache control | Historically `profile_unknown` after the statistics-confidence gate passes. | [Measured site](../tools/phase7/select_site/README.md) |
| Missing, expired or incompatible build-bound calibration | `calibration` when the calibration gate is reached. | [Preconditions](production-decision-contract.md#preconditions), [receipt contract](production-decision-contract.md#receipt-fields-and-reason-codes) |
| Missing, ambiguous or incompatible budget registration for the provider's loaded image | `budget_contract`, before a provider attempt. | [Budget policy](production-decision-contract.md#provider-attempt-budget-policy-version-1) |
| Spent preparation allowance or a private-attempt allowance that cannot satisfy policy version 1 | `provider_budget` before any provider scan. | [Budget policy](production-decision-contract.md#provider-attempt-budget-policy-version-1) |
| Exhaustion of the approved private materialisation's cooperative time budget | `time_completion` with native execution after the verified private cleanup. Actual PostgreSQL interrupts and independent cleanup errors follow the error contract. | [Fallback contract](production-decision-contract.md#fallback-contract), [PQ-105 measured result](qualification-results/fe38c6a4.md) |
| Repeated completed-run overruns in one qualified context and backend, exhaustion of its recovery trials, or a full feedback history | `slow_recent`, `slow_requalification` or `slow_state_full` before any provider scan. Recovery uses the unchanged independently fitted region. | [Completion feedback](production-decision-contract.md#completion-feedback) |
| Missing, invalidated or inconsistent completion-feedback timing evidence | `slow_clock_invalid` before any provider scan. An untrusted clock latches local refusal until identity reset. | [Completion feedback](production-decision-contract.md#completion-feedback) |
| Unmeasurable source relation or missing value transport proof | `site_storage` or `transport`, respectively. | [Measured site](../tools/phase7/select_site/README.md), [qualification contract](production-decision-contract.md#qualification-of-general-select-routing) |
| Workload outside all fitted cost and row ranges, or without a unique region or confirmed saving | `uncalibrated`, or, after the statistics-confidence gate passes, a benefit-gate reason such as `profile_unknown`, `profile_ambiguous` or `within_margin`. | [Preconditions](production-decision-contract.md#preconditions), [receipt contract](production-decision-contract.md#receipt-fields-and-reason-codes) |

After the test read, use `SHOW pg_qi.qualified_evidence` in the same
superuser session. A historically selected read of this workload has
`engine=duckdb`, `reason=selected` and a positive `provider_scans` count.
The current reference site must retain native execution for unproven
statistics. Check `engine=postgresql`, the refusal reason and zero provider
scans. `off` and `shadow`
leave caller-owned downstream force in effect. Follow the complete
[STOP procedure](public-beta-rollback.md) for accepted portals.
[Decision evidence](configuration.md#settings-queried-explicitly) · [Fallback contract](production-decision-contract.md#fallback-contract)

## Not guaranteed

| Area | Limit of the claim | Contract or evidence |
|---|---|---|
| Analytical benefit and overhead | A measured benefit or short-read overhead bound applies to the frozen corpus, independent holdout, exact stack and measured host and cache conditions. The paired gates give no unconditional short-read latency bound between runs. Other workloads, plan shapes, cache states, resource settings and hardware require their own evidence. | [Claim boundary](qualified-routing-candidate.md#claim-boundary), [QIB-06 pilot](../tools/phase7/qib06/README.md) |
| Other PostgreSQL versions and stock providers | The stock-provider CI matrix checks native behaviour and fail-closed routing on PostgreSQL 16–19. Delegation on other majors or provider builds requires matching qualification. | [Compatibility CI](production-compatibility-ci.md), [supported stack](qualified-routing-candidate.md#supported-stack) |
| Natural and customer workloads | The analytical comparison and TAOBench use synthetic data. An evaluation of real workloads requires its own approved workload, correctness oracle and measured benefit evidence. | [Claim boundary](qualified-routing-candidate.md#claim-boundary), [TAOBench](../scripts/taobench/README.md) |
| Production use | The prerelease and this candidate are for isolated technical evaluation. Resource controls, privilege boundaries and STOP/restore apply throughout evaluation. | [Public beta](public-beta.md), [security policy](../SECURITY.md#current-safety-boundary), [STOP and restore](public-beta-rollback.md) |
| Runtime failures and spill | The contract permits a native retry when an approved private materialisation fails for resources, source data or its cooperative time budget before exposing any row and releases its private resources. The budget policy has finite preparation and materialisation limits and a measured native reserve. Hard wall-time and native rerun limits depend on execution and scheduling. Other execution errors follow the error contract. The documented disk-spill limitation for pg_duckdb 1.2.1 and 1.2.2 also carries file-privilege restrictions. | [Fallback contract](production-decision-contract.md#fallback-contract), [known issues](../README.md#known-issues), [file privileges](../SECURITY.md#file-privileges-for-disk-spill) |
| Existing installation and catalogue migration | Upgrading or restoring a pg_duckdb 1.2.2 catalogue with the 1.2.3 stack requires separate qualification and a retained matching installation and cluster. | [Qualify and stop](qualified-routing-candidate.md#qualify-and-stop), [upgrade and restore](public-beta-rollback.md) |
