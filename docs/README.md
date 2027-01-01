# pg_qi documentation

## Install and operate

- [Public beta quickstart](public-beta.md) covers the pinned source build,
  installation, preflight, actual delegation and a native refusal.
- [Remediated candidate](qualified-routing-candidate.md) states the
  supported stack and workload conditions of the integrated post-beta.1
  candidate.
- [Qualified-routing claim boundary](qualified-claim-boundary.md) lists
  the supported conditions, native refusal reasons and limits of the
  evaluation.
- [Configuration](configuration.md) lists the routing modes, production
  settings and versioned diagnostics.
- [Offline execution trace](execution-trace.md) describes the diagnostic
  export of recorded stage timings and decision evidence to Perfetto.
- [Upgrade, STOP and restore](public-beta-rollback.md) covers configuration
  preflight, prepared plans, open portals and full-stack recovery.
- [Source distribution](public-beta-distribution.md), [release notes](public-beta-release-notes.md)
  and [support](public-beta-support.md) cover the released beta and reporting.
- [Public beta evidence](public-beta-evidence.md) links the released archive,
  checksums and run results. The [release procedure](releasing-public-beta.md)
  describes qualification and independent review for the next prerelease.
- [Known issues](../README.md#known-issues) describes current provider
  limitations, including disk spill.
- [Operator cookbook](phase4/PGQI-4C-operator-cookbook.md) records the
  historical Phase 4 pilot for the planner-time modes.
- [Production compatibility CI](production-compatibility-ci.md) describes
  the tested build matrix and the checks for each supported version.
- [Security policy](../SECURITY.md) explains the current safety boundary and
  how to report a vulnerability privately.

## Understand the design

- [Architecture](architecture.md) covers PostgreSQL hooks, plan selection
  and error handling.
- [Production decision contract](production-decision-contract.md) defines
  the decisions and guarantees available to clients.
- [Plan selection interface](plan-selection-interface.md) records when
  qualified routing selects the engine, how that compares with the original
  goal's exit condition, and the options for the owner's decision.
- [V3 shadow snapshot](configuration.md#shadow-snapshots) describes the two
  evidence records and their shared identity. The [historical V2 contract](phase7/PQ7-1-v2-decision-contract.md)
  describes earlier evidence and reason codes.
- [Editions](editions.md) explains the scope of the extension and the planned
  Baremon platform.

## Review the evidence

- [Spike 1 report](spike1/spike-1-report.md) and [its supporting records](spike1/)
  cover the initial planner integration, scenario matrix and benchmarks.
- [WP14 records](wp14/) cover the classifier prototype and PostgreSQL
  compatibility replays.
- [Shadow decision engine](phase4/PGQI-4A-shadow-decision-engine.md),
  [controlled routing](phase4/PGQI-4B-controlled-routing.md) and
  [pilot closeout](phase4/PGQI-4C-closeout.md) trace the evidence for each stage
  of the production build.
- [Phase 7 records](phase7/) cover decisions and qualification, including
  historical designs for the [differential oracle](phase7/PQ7-4-differential-oracle.md)
  and [prepared-plan lifecycle](phase7/PQ7-12-plan-lifecycle.md).
- [Distribution applicability (PQ-106)](qualification-results/113d78c4.md)
  records measured region matches, independent data seals, reference
  delegations and native drift refusals, with the reproducible distribution lab.
- [Repeated slow delegations (PQ-107)](qualification-results/9566788f.md)
  records the independently fitted completion bounds, controlled slow-success
  and native comparison requests, suppression and recovery evidence.
- [Checked monotonic feedback (PQ-107 refinement)](qualification-results/5e8e7c3f.md)
  records the injected-clock regressions, corrected time contract and the
  separate exact-runtime functional and measured qualification.
- [Integrated qualification and review (PQ-100)](qualification-results/d599f796.md)
  records the updated receipt verifier, precise recovery threshold and
  two complete QIB-06 outcomes with their measured claim limits.
- [I/O and memory configuration study](qualification-results/io-memory-study-2026-12-31.md)
  compares native sort spill, service and queueing latency, actual qualified
  routing, and general provider memory and scan settings, with recommendations
  for tuning and requalification.
- [Short-read tail diagnosis](qualification-results/qib06-tail-2027-01-01.md)
  explains the QIB-06 cooler-cache p99 failures with controlled storage
  comparisons, kernel recordings and the cost of each loaded layer.
- [64 MB profile on a memory-backed device, and recommendations](qualification-results/40e29c7a.md)
  records two complete QIB-06 confirmations on a device in memory with a
  constant response time beside the two failed ones on a Standard HDD, with
  recommendations for the storage, for `work_mem` and for a second version of
  the gate.

The historical qualified-routing lab at pg_qi `444292b` ran on
30 November 2026. Its evidence index has a dated errata section for
replaced attempts, installed provider provenance, the host's available
space and the number of point-read method revisions. The original index
and test outcomes remain in the archive. For new measured evidence, keep
each attempt in its own directory with the source and build identities.
[Measured site evidence](../tools/phase7/select_site/README.md)

## Historical pilot records

[Phase 5 records](phase5/README.md) describe the controlled pilot qualification,
evidence and approval process for that phase.
