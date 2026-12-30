# Monitored qualification and retest protocol (PQ-102, version 1)

This protocol establishes the evidence for the four supported stock
`pg_stat_statements` profiles on an exact candidate. The existing
[production decision contract](production-decision-contract.md),
[fit protocol](../tools/phase7/select_site/fit-protocol.txt) and
[point-read method](../tools/phase7/select_site/point-reads.json) define the
acceptance thresholds and the bounded measured reference workload. Their
limits are retained by this protocol.

The monitored matrix covers the scalar reference family. PQ-98 adds a separately
sealed and independently fitted grouped family to the unmonitored qualification.
See the fit protocol for its predeclared cohorts and holdouts. Grouped results
do not establish a monitored grouped profile; the earlier monitored evidence
continues to apply to its exact recorded source and installation.

## Freeze the candidate and the plan

Use the approved Linux x86_64 PostgreSQL 18.7 assertion build, the pinned
patched pg_duckdb 1.2.3 tree and prebuilt official DuckDB 2.0.1. Complete
the uninstrumented build using the exact candidate source commit. The
plan records the full commit and tree identity, source archive digest,
every archived source file, build source manifest, dependency pins,
installed binaries (including stock `pg_stat_statements`), compiler
identities and execution environment. Record the actual backend CPU
affinity, CPU model, host boot identity and relevant platform attributes.
Run the measured attempts sequentially on that reserved environment.
The protocol uses 30 lifecycle iterations and eight runtime gate pairs,
as in the existing default harness. The run environment fixes these
counts and excludes caller overrides of connection settings, sample
counts, compiler flags and Python imports.

The immutable plan schedules these four profiles in order, using a fresh
site and cluster for every profile.

| Profile | `pg_stat_statements.track` | `track_planning` | Planned attempts |
|---|---|---|---:|
| `top-off` | top | off | 1 |
| `top-on` | top | on | 1 |
| `all-off` | all | off | 1 |
| `all-on` | all | on | 1 |

Before a measured attempt, the candidate must pass the ordinary
uninstrumented functional qualification, including the statistics-confidence
and PGSS fixture controls. The measured profiles use the real, independently
sealed `comparison_heap` and the existing profile-specific monitor preloads.
The unmonitored configuration, QIB-06 and TAOBench have their own qualification
scope and results. The point-read overhead in this protocol is incremental
overhead within the loaded stack, using `loaded_off` as the baseline with
pg_qi and routing disabled. The [QIB-06 protocol](../tools/phase7/qib06/README.md)
uses the stock PostgreSQL arm with empty preloads for total loaded-stack
overhead and assesses the complete mixed pilot under its own gates.

## Sampling and acceptance

The plan stores the actual randomized block and lane order for every phase.
Training uses seed `16497913` and four pairs per input, validation uses seed
`82401151` and six pairs per input. Both use `190001`, `580001` and `840001`.
Confirmation uses the existing seed `97581397` and six pairs at each of
the untouched inputs `385001` and `710001`. Every group has 12 training,
18 independent validation and 12 confirmation pairs. The runtime CPU
affinity must equal the frozen mask. A four-CPU mask yields six groups
per profile, all at one connected session. Four-session fitted windows
require more than four available CPUs. The capacity control remains required.

Each profile executes this complete sequence once.

1. Instance lifecycle controls, training, independent validation, and fitting.
2. Independent confirmation with the fitted windows and the complete report.
3. Instance-class controls, provider A/B/A replacement and the runtime gates.
4. All point-read cells, PGSS accounting and cancellation controls, and the
   actual positive and negative data/statistics seal checks.

The existing validation coverage threshold is 80% at 90% one-sided exact
binomial confidence. Both fitted latency envelopes must preserve the saving
of 30 ms plus 5%, and the independent validation sign tests must have their
existing 95% confidence. All twelve confirmation pairs per group must
fall inside their intervals and the one-sided 95% upper bound of the
median paired completion ratio must be below one. Every actual request
must satisfy the existing plan, receipt, data-seal and result-parity
requirements.

For the point-read gate, the method remains three runs per query/protocol,
24 blocks of 200 reads per lane in each run, fixed keys from seed `20261130`
and the original paired-block evaluation. The median of the runs must
meet the existing 20 µs absolute median, 15% relative median and 100 µs
p99 overhead limits for every cell, with zero point-read delegations.

Every profile is a separate complete candidate-level qualification.
Per-group tests retain their existing interpretation. Acceptance of a
profile requires all its applicable groups and all its other gates.
Acceptance of the four-profile matrix requires all four profiles to pass.
The single planned attempt avoids selection among successive timing
outcomes. The protocol makes no simultaneous confidence-interval claim
across different groups or profiles.

## Terminal outcomes and retry policy

The protocol records the attempt start, the ordered phase starts and
terminal exits, the measured inputs and code/output hashes. A fit threshold
failure retains diagnostics for every evaluated group without installing
fitted windows. A confirmation timing failure retains the complete group
diagnostics in `confirmation-outcome.json`. The original successful
confirmation report is written only on an entirely successful confirmation.
The point-read report and every raw point sample remain available even
when the latency gate fails.

| Outcome | Meaning and subsequent action |
|---|---|
| `PASS` | Every declared phase, actual monitoring identity, seal and raw-data check passed on this attempt. Continue to the next profile. |
| `PERFORMANCE_FAIL` | A complete fit, confirmation or point-read timing gate exceeded an existing limit. Preserve the original outcome and raw observations. Proceed to the next independent profile only after verifying unchanged installation/host identity and clean shutdown. |
| `GATE_FAIL` | Witnessed result, routing or delegation gate failure. Stop further profile execution and retain the evidence. |
| `INFRA_INVALID` | A documented, pre-attempt environment, input, identity or resource preflight failed. Record the specific failed check and leave the affected profile unqualified with zero actual attempts. |
| `UNQUALIFIED_ERROR` | Interrupted execution, invalid evidence, incomplete phase, unexpected command failure or unclassified cause. Retain the artefacts and stop further profiling. A command error alone does not establish an infrastructure incident. |
| `NOT_RUN` | The planned profile was not reached. |

A failed ordinary functional prerequisite retains its terminal exit,
stage statuses and logs. Further measured attempts stop, and the cause
remains unclassified until supported by the actual evidence.

The first terminal phase failure ends that attempt. There is one attempt
per profile, with no retry or continuation within the frozen plan after
a terminal attempt. An infrastructure-invalid preflight or interrupted
run has its own retained identity and evidence. A subsequent explicitly
authorised, prospective plan may follow a documented infrastructure fix
or a separately justified engineering change. Every earlier result stays
attributed to its original plan and candidate. Neither selecting a later
passing attempt nor combining successful fragments from different attempts
can turn a valid failed attempt into a qualified profile. If a future
protocol needs repeated independent tests, freeze their number, stopping
rules and statistical error control before taking any new samples.

## Reproducible execution

Create an exact source archive from a clean Git worktree and export it to
the qualification host. The measurement harness works on that exported
source. Use a short isolated directory path for PostgreSQL Unix sockets.
For an existing build, verify the original full source, installed and
dependency manifests; otherwise the ordinary beta build supplies the
needed stack.

```bash
# At the candidate checkout, before any performance observations.
revision=$(git rev-parse HEAD)
tree=$(git rev-parse 'HEAD^{tree}')
bash scripts/beta/archive.sh "$revision" /absolute/candidate.tar.gz

# In a new directory exported from that archive on the measurement host.
mkdir /absolute/export
tar -xzf /absolute/candidate.tar.gz -C /absolute/export
cd /absolute/export
bash scripts/beta/build.sh /absolute/build "$revision"

python3 scripts/beta/monitored_qualification.py freeze \
    --build /absolute/build --archive /absolute/candidate.tar.gz \
    --revision "$revision" --tree "$tree" --directory /absolute/run
```

Retain `plan.json`, `plan.sha256` and their exact identity outside the
execution host before launching measurements. Supply that recorded digest
to the following run. The exclusive run-start record prevents a second
execution using the same plan. A nonzero terminal status is an evidence
outcome; preserve the run and its results.

```bash
python3 scripts/beta/monitored_qualification.py run \
    --directory /absolute/run --plan-sha256 "$recorded_plan_sha256"
```

After the run process and its own database servers have stopped, collect
the single candidate evidence bundle. All attempts, including partial
samples, phase logs, raw timings, inputs, outcome records, actual fitted
module and provider hashes, and the declared status of every profile are
retained. The manifest lists excluded bulk working data, duplicate
installations and compilation intermediates; the original working copies
must be preserved separately. If a run was interrupted before a terminal
summary, the bundle remains explicitly unqualified.

```bash
python3 scripts/beta/monitored_qualification.py bundle \
    --directory /absolute/run --plan-sha256 "$recorded_plan_sha256" \
    --output /absolute/evidence
sha256sum /absolute/evidence/evidence-manifest.json
```

Retain the evidence manifest SHA-256, transfer the bundle and verify it
from the exact archived candidate source. Verification checks the whole
manifest, immutable plan, source and binary identities, phase and attempt
sequence and the actual sample order, receipts and data seal. It
re-evaluates the fitting and confirmation arithmetic without timing new
queries, and independently recomputes the point-read aggregates from the
raw samples. All applicable actual control artefacts must be present for
a PASS. The verifier's successful exit means evidence verification
completed; its result can report failed qualification gates.

```bash
python3 scripts/beta/monitored_qualification.py verify \
    --directory /absolute/evidence --plan-sha256 "$recorded_plan_sha256" \
    --manifest-sha256 "$recorded_manifest_sha256" \
    --claims /absolute/qualification-claims.md
```

The generated claim matrix names the exact measured revision, plan and
bundle identity, observed profile outcomes, exclusions and complete
confirmation results for passing profiles. Include that matrix in the
candidate's qualification evidence. A subsequent documentation-only
commit can record the measured revision explicitly; it does not transfer
that result to a different source identity. The public matrix excludes
private execution paths and operational metadata. The
[claim boundary](qualified-claim-boundary.md) governs the extent of the
resulting statement. Unqualified profiles and the independent QIB-06 and
total-overhead gates remain explicitly visible.
