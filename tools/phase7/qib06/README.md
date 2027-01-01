# Mixed routing pilot

Use the QIB-06 pilot to compare stock PostgreSQL, `off`, `shadow` and
`qualified` on the same frozen reads. There are 12 paired blocks for each
combination of one or four clients and warm or cooler cache. Each block has
80 point reads from the synthetic PQ-62 trace, 10 ranges derived from the
traced edge keys, and 10 analytical reads split between literal and typed Bind.
The analytical data and calibration come from the separate measured site.
For a separately fitted 64 MB work_mem site, the pilot derives its session setting from that site's calibration.
Its frozen manifest and actual backends record matching memory and I/O settings in all four modes. The workload,
resource limits, controls and original performance limits remain the same.

The stock `postgresql` arm runs the same fixture with empty preloads.
Each timed backend records its actual preload and extension settings and,
where readable, its mapped extension libraries after the timed requests.
The stock arm must have no pg_qi, pg_duckdb, measured-site or PGSS module
loaded. The other three arms use the loaded provider, measured site and
pg_qi. The report verifies their actual routing modes, data seal and CPU
affinity. These comparisons measure total loaded-stack overhead against
stock PostgreSQL. The [measured-site point-read gate](../select_site/README.md)
uses a separate `loaded_off` baseline with both pg_qi and routing disabled
inside the loaded stack, and measures incremental overhead.

## Reproduce the archived result

Run from the root of the source tree. Use the SHA-256 recorded separately
when the archive was verified. The command combines the preserved 101
visits and the resumed 91, then applies the same report to the raw data.

```sh
python3 -m tools.phase7.qib06.report archive "$archive" "$archive_sha256"
```

The original archived result is `FAIL`. It includes 192 completed visits,
zero parity divergences, 12 of 120 qualifying warm analytical controls,
and an upper paired completion ratio of 1.003480177989841.
The report command exits with 1 for an evaluated result other than `PASS`.
Invalid inputs raise an error before a report is printed.

## Prepare and exercise an exact installation

Use a private Linux lab account with cgroup v2, systemd and noninteractive
sudo for the transient PostgreSQL service. The harness limits the server
cgroup to 8 GiB. Keep short paths for the private Unix socket. Use a
filesystem with room for its own PGDATA copy, WAL, temp files and evidence.
Confirmation requires eviction with `posix_fadvise`; verify the cooler
cohort on the fixture filesystem before committing to a full run.

The build directory comes from the beta build recipe and contains
`prefix`, `compiled-revision.txt`, `install.sha256`, and the dependency
source manifest. The site library and sibling `calibration.json` come
from the measured-site qualification of those binaries. Use the stopped
synthetic comparison heap PGDATA from that qualification as the base.
Use the synthetic PQ-62 trace with its separately recorded SHA-256
or the frozen inputs from the approved historical archive.

```sh
python3 -m tools.phase7.qib06.freeze "$trace" "$trace_sha256" "$frozen"
python3 -m tools.phase7.qib06.prepare "$base_pgdata" "$frozen" "$build" "$site" "$fixture" \
    "$corpus_sha256" "$oltp_sha256"
python3 -m tools.phase7.qib06.run "$fixture" "$build" "$site" "$smoke" --smoke
```

The frozen input digests are recorded in `frozen/SHA256SUMS`. For the
historical comparison use the values from the verified archive. The smoke
uses separate inputs outside confirmation and requires matched rows,
metadata and SQLSTATE plus a real DuckDB receipt. It cannot satisfy the
confirmation gate.

For stage attribution run the smoke again in a separate output directory
with `--smoke --stage-timings`. Its sealed evidence joins client first-row
and completion times to the same backend's V1 execution sequence. It
reports the residual between the client clock and the observed planner and
executor intervals. The individual provider intervals can overlap.

## Storage of the fixture

The cooler cells read evicted pages from the device below the fixture. The
p99 of an arm is the 11th slowest of its 1,080 short reads and may exceed
stock by 50 µs at most. On a device whose single reads vary more than that,
the storage decides the verdict instead of the compared arms
([diagnosis](../../../docs/qualification-results/qib06-tail-2027-01-01.md)).

The run manifest records the mount of the fixture's data and the queue
settings of its block device in `fixture_storage`. Devices with the same
settings get the same record, so declare the type, the size and the response
time of the device in the plan. The settings do not show how steady the device
is either: a network-attached Standard HDD can report itself as non-rotational.
Check it before freezing the plan:

```sh
python3 -m tools.phase7.qib06.storage "$fixture"
```

The check takes 2,000 single reads past the page cache in about ten seconds.
It exits with 1 if p99 exceeds 1.5 times p50 or one read takes more than 2 ms,
and with 2 if it cannot read the relations. The times include the wake-up of
the reading process, so a host that shares its CPUs with others can fail the
check on any device. A passed check does not show a spread below 50 µs. With
four clients the competition for the CPUs can decide the verdict on steady
storage as well. This is advice for planning a run and not a gate. Keep the
output with the plan.

A host without a steady disk can use a memory-backed device that completes
every request after a constant time. It needs the Linux `null_blk` module and
noninteractive sudo:

```sh
bash tools/phase7/qib06/steady-storage.sh up "$directory" 6144 200
bash tools/phase7/qib06/steady-storage.sh down "$directory"
```

`up` hides the content of an existing directory until `down`, and `down` refuses
while the file system is in use. The written data stay in kernel memory, up to
the size of the device, outside the memory limit of a cgroup. Calibrate the
site and prepare the fixture below the directory.
Copy each finished attempt to a disk, because the device loses its data with
`down` or a restart. A result on this device applies to storage with a constant
response time. It does not transfer to a real disk and does not change an
earlier outcome. The [confirmations of 1 January
2027](../../../docs/qualification-results/40e29c7a.md) ran on such a device.

## Focused overhead runs and layer attribution

To recheck the short-read overhead of chosen cells without a full confirmation, replay only their confirmation visits
with `--cells`, for example `--cells 1/cool,4/cool`. The visits, their frozen mode order, cache cohorts and workload
are the confirmation's. The sealed `focused.json` applies the confirmation's p95 and p99 rule to each cell and pairs
every block's visits (median short read of a mode minus the native median, with a one-sided sign test). Add
`--stage-timings` for a separate diagnostic run with stage reports. A focused run is never a confirmation.

```sh
python3 -m tools.phase7.qib06.run "$fixture" "$build" "$site" "$focused" --cells 1/cool,4/cool
python3 -m tools.phase7.qib06.attribution "$fixture" "$build" "$site" "$attribution" --cycles 12
```

`attribution.py` measures the per-read cost of each loaded layer on the same fixture with a warm cache and one
session: stock PostgreSQL, pg_duckdb only, pg_qi `off`, `off` with the runner's receipt query after each read,
`shadow`, and `shadow` with that query. The order rotates, so the cycle count is a multiple of six and in every six
cycles each configuration takes every position once. `attribution.json` reports each layer's median and p95 delta and
the cycles in which it was higher. The receipt query occurs between timed requests. Keep the
attribution samples and actual configuration proof for every visit. This diagnostic explains layer costs under
its own warm conditions. Cold-cache stock/stock pairs on the same frozen blocks can characterize baseline
variability separately. A run is valid only without read errors; `focused.json` also records parity
failures against the block's native visit and DuckDB executions other than qualified analytic reads, and marks
such a run invalid.

## Final candidate and resume

Before confirmation, freeze the exact source revision and archive, dependency
pins, installed binary hashes, calibration and its independent data seal,
corpus, fixture relation bytes, cache policy and execution environment.
Declare the number of complete attempts, their order, separate diagnostic
runs and stopping rule before taking timing samples. A claim of two passing
independent confirmations requires both declared attempts to pass all original
gates. Preserve every failed or interrupted attempt with its own evidence.
Stop further confirmation after a correctness, resource, cancellation,
restore or evidence-integrity failure. A complete performance failure
remains attributable to that attempt. A separate diagnostic or later passing
attempt cannot turn it into a pass.

For each declared attempt, freeze its manifest with an individual identifier
and retain the manifest and printed identity outside the measurement host
before starting the run. Execute with that identity in a new results directory.

```sh
python3 -m tools.phase7.qib06.run "$fixture" "$build" "$site" "$manifest" \
    --attempt-id "$attempt" --freeze-manifest
python3 -m tools.phase7.qib06.run "$fixture" "$build" "$site" "$confirmation" \
    --attempt-id "$attempt" --expected-run-identity "$recorded_run_identity"
python3 -m tools.phase7.qib06.report run "$confirmation" "$seal_sha256"
```

Use the same procedure with `--smoke` in a separate directory for the
declared smoke test. Each visit has its own server log. The older unbound
confirmation interface supports `--resume` for a stopped, unsealed run
whose inputs and completed observations match the exact planned prefix.
A prospectively bound attempt cannot be resumed. A partial or modified
observation is an error.

Record the seal SHA-256 printed by the runner before moving the evidence.
The report checks the seal and compares all four visits in each block
against the same stock control. The required limits include both absolute
and relative p95/p99 overhead, parity and routing receipts, at least 50%
warm analytical delegation, an upper paired completion ratio below 1,
8 GiB server memory, a conservative upper bound for the 768 MiB per-backend
DuckDB memory limit and the 512 MiB spill limit, cancellation, and STOP
with portal closure and restore of the same stack. A gate without its
required evidence cannot pass.

The current report retains the original pooled short-read gates and adds
the measured backend identity, every visit's short and analytical latency
distribution, slowest requests tied to their frozen inputs, per-visit
analytical delegation and per-cell layer comparisons. Each layer comparison
includes median, p95 and p99 deltas plus the paired block median changes.
An invalid actual baseline or loaded-stack identity leaves the attempt
unqualified, with the original observed gate outcomes retained. Historical
sealed runs remain readable under their original report schema. Their
recorded identities and results retain their original scope. Run schema 3
also verifies the V1 execution receipt for every mode. A stock request has
no router receipt, and the passive `off` and `shadow` arms record `none`.
A qualified decision records its actual scan count, sequence and proposal
count; a `not_observed` native receipt has no decision fields. Only qualified
analytical completion refusals (`resource_completion`, `source_data` or
`time_completion`) can report provider scans followed by native execution.
Those attempts must prove the same calibrated profile and workload as a
successful delegation, and their declared spill contributes to the existing
spill gate. The report applies the existing false-accept gate to invalid
receipts. Current smoke and focused runs also require fresh receipts per
worker and the same routing evidence.
Schemas 1 and 2 replay their original evaluation rules.
