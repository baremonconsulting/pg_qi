# pg_qi — PostgreSQL Query Intelligence

[![CI](https://github.com/baremonconsulting/pg_qi/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/baremonconsulting/pg_qi/actions/workflows/ci.yml) [![Licence](https://img.shields.io/badge/license-AGPL--3.0--only-blue.svg)](LICENSE)

Long analytical reads can benefit from DuckDB, but deciding when to use it requires more than recognising an aggregate or a large scan. `pg_qi` is a PostgreSQL extension that makes and records that decision for each eligible execution, with `pg_duckdb` as the first provider.

Routing defaults to `off`. In `qualified` mode, PostgreSQL retains its plan unless the provider and the calibrated site establish eligibility, safety and measured benefit for that execution. The decision records the engine, reason and provider scan count. [Decision contract](docs/production-decision-contract.md)

```mermaid
flowchart LR
    Q["PostgreSQL SELECT"] --> G{"Eligible, safe, and beneficial?"}
    G -->|All gates pass| D["DuckDB via pg_duckdb"]
    G -->|Refused| P["PostgreSQL plan"]
    G --> R["Decision receipt"]
```

In the published technical beta, one fully cached, read-only workload completed in a median of **1,994 ms on PostgreSQL and 577 ms on DuckDB** across 12 paired simple-protocol runs, about **3.5× as fast** on that workload. The measurement used one active session, materialised results, Linux x86_64, PostgreSQL 18.7 and the pinned patched provider and site calibration. [Beta.1 release](https://github.com/baremonconsulting/pg_qi/releases/tag/v0.1.0-beta.1) · [Qualification evidence](docs/public-beta-evidence.md)

## Five-minute check on stock PostgreSQL

Use a disposable cluster and a superuser session. With a C compiler, Make and PostgreSQL 16–19 server development headers installed, build from the checkout. Use `PG_CONFIG=/path/to/pg_config` on both commands if you have several PostgreSQL installations.

```bash
make
sudo make install
```

Add `pg_qi` to the disposable cluster's `shared_preload_libraries` and restart it. For a fresh cluster, set `shared_preload_libraries = 'pg_qi'`. Connect to one database, then run these statements on the same connection.

```sql
CREATE EXTENSION pg_qi;
CREATE TABLE pg_qi_demo_activity (account_id integer, item_id integer);
INSERT INTO pg_qi_demo_activity VALUES (1, 10), (1, 10), (1, 11);

SET pg_qi.routing_mode = 'shadow';
SELECT account_id, count(DISTINCT item_id)
FROM pg_qi_demo_activity GROUP BY account_id;
SHOW pg_qi.shadow_policy_intent;
SHOW pg_qi.shadow_reason;
```

The query returns `1 | 2`. The shadow decision reports `pass_through` and `decision_only`. The query stays on PostgreSQL. Read the full observation with `SHOW pg_qi.decision_snapshot`. This check needs only PostgreSQL and pg_qi. [Snapshot fields and permissions](docs/configuration.md#shadow-snapshots)

## Evaluate the full qualified stack

The [beta quickstart](docs/public-beta.md) verifies the released source archive, builds PostgreSQL 18.7, pg_duckdb 1.2.2 with the pinned 45-patch series, and DuckDB 2.0.1 on Linux x86_64. It builds the reference measured site, then shows one real delegation and one native refusal. The technical beta is for isolated evaluation of the documented stack and workload.

For the integrated post-beta.1 candidate, the [claim-boundary matrix](docs/qualified-claim-boundary.md) lists the qualification conditions, native refusal reasons and limits of the evaluation. The current reference site requires independently proven data/statistics applicability. Until that is established, otherwise eligible reads stay native with `stats_unconfident` and no provider scans. The released beta evidence remains tied to its exact historical build.

The stock pg_duckdb release lacks the qualified provider interface, so pg_qi retains the PostgreSQL plan and reports `reason=provider`. The reference setup preloads the patched provider, the calibrated site module and then pg_qi. The monitored pilot permits stock PostgreSQL 18.7 `pg_stat_statements` as the outermost hook, with its own build-bound calibration for the exact monitoring profile. Other planner or path hooks keep the query native. [Provider patch series](providers/pg_duckdb/README.md) · [Qualification preconditions](docs/production-decision-contract.md#preconditions) · [Measured site](tools/phase7/select_site/README.md)

Use `SELECT qi.version()` for the installed SQL extension version (`0.0.1`). The release tag, source SHA and archive checksums identify the public beta build. [Release notes](docs/public-beta-release-notes.md)

## Routing and diagnostics

`shadow` observation leaves the downstream plan in place. Its P0 record describes plan features and certificates. Its SELECT record describes preflight, typed Bind inputs and execution provenance. Match the backend incarnation, generation and event sequence before joining the two records. [Shadow snapshots](docs/configuration.md#shadow-snapshots) · [Upgrade preflight](docs/public-beta-rollback.md#upgrade-routing-configuration)

`qualified` makes the engine decision when a portal first executes. The provider reports directional type evidence for input datums, source columns and visible results. The site reserves capacity and checks whether the plan, estimates, cache, concurrency and fetch demand match a region with measured latency bounds. PostgreSQL runs the retained plan when capacity or proof is missing.

`SHOW pg_qi.qualified_evidence` reports the latest execution-time decision for the superuser session. Session DEBUG1 traces include nested decisions. The reference provider requires a finite Linux address-space limit, an explicit DuckDB memory limit and a site capacity lease. Follow the [stack configuration](docs/public-beta.md#configure-a-test-session) for DuckDB thread settings, role privileges and cursor rules. [Decision fields and reasons](docs/production-decision-contract.md#receipt-fields-and-reason-codes)

## Development and review

Baremon s.r.o. maintains pg_qi under the lead of Jan Suchánek. Codex assists development and prepares the downstream pg_duckdb patch series. Work on upstream pg_duckdb itself belongs to that project. Codex and Claude help prepare and run tests. The maintainer reviews the results and approves changes for publication.

CI exercises PostgreSQL 16–19 with regression and integration checks, differential semantic tests, ASan and UBSan, and separately required functional, measured and actual delegated-correctness checks on the pinned beta stack. The [sanitiser notes](tests/sanitizers/known-findings.md) describe the coverage and known exclusions. [CI coverage](docs/production-compatibility-ci.md) · [Qualified beta workflow](.github/workflows/qualified-beta.yml)

For the development regression suite, use a test instance that preloads `pg_duckdb,pg_qi`.

```bash
make PG_QI_TESTING=1 clean
make PG_QI_TESTING=1
sudo make PG_QI_TESTING=1 install
make PG_QI_TESTING=1 installcheck
```

The test build adds the `pg_qi_spike_test` extension. Create `pg_qi` first. See the [contribution guide](CONTRIBUTING.md) and [documentation index](docs/README.md) for development, operation and historical evidence.

## Known issues

### Disk spill with pg_duckdb 1.2.1 and 1.2.2

A delegated query can fail when DuckDB needs to spill to disk. A non-superuser missing either PostgreSQL server file role can see `File system LocalFileSystem has been disabled by configuration`. The [security policy](SECURITY.md#file-privileges-for-disk-spill) explains the privileges involved and the scope of any grant. [Upstream issue #864](https://github.com/duckdb/pg_duckdb/issues/864)

## Security

Report vulnerabilities privately through the channels in [SECURITY.md](SECURITY.md).

## Licence

Copyright 2026 Baremon s.r.o. The pg_qi core in this source revision is open source under the [GNU Affero General Public License, version 3 only (AGPL-3.0-only)](LICENSE). This applies prospectively to the core; the provider patches, selected shared interfaces, benchmark material and upstream inputs retain their applicable licences. The published v0.1.0-beta.1 archive remains under its original Apache-2.0 grant, and rights already granted are unchanged. [Licence boundaries and source obligations](LICENSING.md) · [Original Apache licence](LICENSES/Apache-2.0.txt) · [Distribution and notices](docs/public-beta-distribution.md) · [Project and commercial scope](docs/editions.md)
