# Run the public technical beta

Use an isolated Linux x86_64 host and disposable PostgreSQL instances. The
beta qualification uses PostgreSQL 18.7, pg_duckdb 1.2.2 with the pinned
provider patch series, and DuckDB 2.0.1. The validated build environment
uses Ubuntu 24.04, GCC 13 and Clang 18. The build downloads and checks upstream
inputs. Its manifest records the revisions, toolchain and installed binaries.
[Released dependency pins](https://github.com/baremonconsulting/pg_qi/blob/v0.1.0-beta.1/deps/pg_duckdb.env) · [Source and notices](public-beta-distribution.md)

## Install and preflight

Download and verify the source archive for `v0.1.0-beta.1`. Its Git
release version identifies the source. `SELECT qi.version()` reports the SQL extension
version `0.0.1`. Use Bash, Git, Make, GCC, Clang 18, Python 3, curl,
ripgrep and the PostgreSQL build dependencies listed in the workflow.
[Release](https://github.com/baremonconsulting/pg_qi/releases/tag/v0.1.0-beta.1) · [Qualified beta run](https://github.com/baremonconsulting/pg_qi/actions/runs/46960263619) · [Build dependencies](../.github/workflows/qualified-beta.yml)

```bash
set -o pipefail
download=$(mktemp -d)
archive="$download/pg_qi-v0.1.0-beta.1.tar.gz"
curl --fail --location --output "$archive" \
  https://github.com/baremonconsulting/pg_qi/releases/download/v0.1.0-beta.1/pg_qi-v0.1.0-beta.1.tar.gz
printf '%s  %s\n' 6c35e97c4e49eac1729fbf3852e681a5475d06ca1a5bebd8a6d657dcd76b0ff6 "$archive" |
  sha256sum --check &&
  gzip -dc "$archive" | sha256sum |
  grep -Fx 'f73d2c1cfa5c52eae622ffd8954030659f1894e1c98ec78abb4fdae014fcbcdf  -' &&
  mkdir "$download/source" &&
  tar -xzf "$archive" -C "$download/source" &&
  cd "$download/source" &&
  export PG_QI_BETA_REVISION=de2a4628af066f1880003db83f8fe27b88680c88
```

Run these commands from the archive root. The qualification creates and
stops its own local test clusters and also runs the measured-site sequence.

```bash
: "${PG_QI_BETA_REVISION:?Set it to the full commit SHA from the archive record}"
work=$(mktemp -d)
bash scripts/beta/build.sh "$work/build" "$PG_QI_BETA_REVISION"
BETA_MEASURE=1 bash scripts/beta/qualify.sh \
  "$work/build" "$work/qualification" "$PG_QI_BETA_REVISION"
cat "$work/qualification/result.txt" "$work/qualification/measurement.status"
(cd "$work/build" && sha256sum -c install.sha256)
```

Look for `Qualified beta PASS` with that SHA and a measurement status of
`PASS`. The verifier checks the source, installed files, provider patch
tree and engine against the manifest. It also starts PostgreSQL with
`pg_duckdb,pg_qi` preloaded, creates both extensions and checks that routing
starts `off`. The manifest's `sql_extension_version` is the version that
`pg_extension` reports. The source revision identifies the beta build.
[Build and verification scripts](../scripts/beta/) · [Upgrade preflight for an existing cluster](public-beta-rollback.md#upgrade-routing-configuration)

## Verify the engine

The functional suites cover typed literal and Bind values, binary and text
protocol paths, native fallback, snapshots and portals. Their fixture
uses synthetic calibration windows to exercise decisions. The measured
sequence fits a separate calibration for the actual installed binaries.

```bash
evidence=$(cat "$work/qualification/measurement-directory.txt")
python3 - "$evidence/gates-report.json" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as evidence:
    report = json.load(evidence)
selected = report["control"]
refused = report["concurrency"]
assert selected["engine"] == "duckdb" and selected["reason"] == "selected"
assert int(selected["provider_scans"]) > 0
affinity = report.get("cpu_affinity")
expected_reason = "capacity" if affinity and len(affinity) == 2 else "profile_unknown"
assert refused["engine"] == "postgresql" and refused["reason"] == expected_reason
assert int(refused["provider_scans"]) == 0
print("Selected DuckDB:", selected["reason"], selected["provider_scans"])
print("Kept PostgreSQL:", refused["reason"], refused["provider_scans"])
PY
```

The control verifies actual DuckDB scans. The concurrency case verifies
that PostgreSQL runs the saved plan when a second session moves the read
outside the fitted workload or occupies the remaining CPU. Keep `gates-report.json`, the build
manifest, `confirmation-report.json` for paired timings, and
`replacement-report.json` for the provider replacement check. The
confirmation report covers seven distinct aggregates on one fully cached
workload, with one read-only session, additional four-session pairs where
the recorded backend affinity allows them, a five-connection cluster,
`work_mem = 4MB`, `duckdb.max_memory = 768` and a 3 GiB process
address-space limit. It measures the simple-protocol literal and custom-plan
Bind with text results and materialised delivery. Generic plans, binary
output, other cache states and partial reads require matching calibration
before this site can delegate them.
[Measured site and evidence](../tools/phase7/select_site/README.md)

## Configure a test session

For your own isolated cluster, preload the patched provider, the site
module and then pg_qi, and create both extensions after startup. Use UTF-8, leave
`duckdb.force_execution` off and use the exact settings and calibration
that the site fitted. The reference provider requires a finite
`RLIMIT_AS`, a positive DuckDB memory limit and a site lease. For the
provider's shared DuckDB instance, keep `duckdb.threads = 1`,
`duckdb.async_threads = 0` and external access and extension autoloading
off. The beta's qualified site leaves additional planner or path hooks
such as `pg_stat_statements` outside its proved scope. The native fallback
is expected with those hooks. Use a test role with the privileges of `duckdb.postgres_role` and follow the
snapshot and transaction constraints. Use `NO SCROLL` for a test cursor.
[Provider preconditions](production-decision-contract.md#preconditions)

Select `off` for the native control and run the test read with external
force off. Select `shadow` to observe the P0 and SELECT subrecords in the
V3 record from `SHOW pg_qi.decision_snapshot` on the same connection. For an execution
proof, select `qualified`, execute the test read and immediately use
`SHOW pg_qi.qualified_evidence` in the same superuser session. Confirm the
engine, reason and provider scan count in the V1 execution receipt.
[Configuration and read-back](configuration.md)

Functional tests cover bounded numeric values and their PostgreSQL display
scale, C/POSIX collation, date and timestamp ranges including time zones,
UUID, exact JSON bytes and typed transport. Unknown domains, lossy values,
unsupported operations and unproved runtime contexts use the native plan.
A read-write transaction block, SERIALIZABLE and a standby all stay
native with this provider.
Provider errors after acceptance follow the SQLSTATE contract. Record the
actual scope that passed for your candidate.
[Functional suite](../tests/phase7/select_carrier/README.md) · [Receipt and reasons](production-decision-contract.md#receipt-fields-and-reason-codes)

## Stop, restore and report

Pause new requests, switch affected sessions and connection defaults to
`off`, leave external force off, and close or drain accepted portals before
reusing their sessions. Follow the restore procedure to recover the
matching prefix, provider, site, calibration and settings, then repeat the
native and delegated controls. Record the effective settings and redact
logs before using the public or private reporting route.
[STOP and restore](public-beta-rollback.md) · [Reporting and support](public-beta-support.md) · [Known issues](../README.md#known-issues)
