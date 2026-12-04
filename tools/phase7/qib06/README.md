# Mixed routing pilot

Use the QIB-06 pilot to compare stock PostgreSQL, `off`, `shadow` and
`qualified` on the same frozen reads. There are 12 paired blocks for each
combination of one or four clients and warm or cooler cache. Each block has
80 point reads from the synthetic PQ-62 trace, 10 ranges derived from the
traced edge keys, and 10 analytical reads split between literal and typed Bind.
The analytical data and calibration come from the separate measured site.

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
the cycles in which it was higher. A run is valid only without read errors; `focused.json` also records parity
failures against the block's native visit and DuckDB executions other than qualified analytic reads, and marks
such a run invalid.

## Final candidate and resume

Run confirmation only against a frozen final candidate with a fresh
results directory. The run manifest binds the build, calibration, corpus,
fixture relation bytes and cache setup to the ordered observations.
Each visit has its own server log. To resume an interrupted confirmation,
reuse its output directory and append `--resume`. The inputs must match
and completed observations must form the exact planned prefix. A partial
or modified observation is an error. Preserve failed outputs separately.

```sh
python3 -m tools.phase7.qib06.run "$fixture" "$build" "$site" "$confirmation"
python3 -m tools.phase7.qib06.report run "$confirmation" "$seal_sha256"
```

Record the seal SHA-256 printed by the runner before moving the evidence.
The report checks the seal and compares all four visits in each block
against the same native control. The required limits include both absolute
and relative p95/p99 overhead, parity and routing receipts, at least 50%
warm analytical delegation, an upper paired completion ratio below 1,
8 GiB server memory, a conservative upper bound for the 768 MiB per-backend
DuckDB memory limit and the 512 MiB spill limit, cancellation, and STOP
with portal closure and restore of the same stack. A gate without its
required evidence cannot pass.
