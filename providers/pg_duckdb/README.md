# pg_duckdb provider for qualified routing

`qualified` routing needs a provider that implements
[`qi_select_provider.h`](../../src/include/pg_qi/qi_select_provider.h). The stock pg_duckdb 1.2.2 release does not.
This directory holds the provider that pg_qi is developed and qualified with, as a series of patches against
pg_duckdb 1.2.2.

- `patches/0001-…` to `patches/0042-…` are `git format-patch` output of the provider branch `qualified-select-provider`,
  from pg_duckdb v1.2.2 (`4e921ffbe4a16b3caec6cf24ca0151fa9d88032d`) to `b4df1b0c42776dafd8093f5c7a9aee46043af242`.
  The internal beta of 30 November was qualified at `a8a82bd` (patch 0041); patch 0042 changes only comments in the interface header.
  Patch 0043 declines a candidate when its storage proof would wait for a relation lock.
  Patch 0044 checks the TOAST reference against the bound heap before taking read locks.
  Patch 0045 documents the existing request, plan token and fingerprint requirements in the shared interface.
  Patch 0046 reports optional qualified SELECT stage timings.
  Patch 0047 reports the instance class (shared, new, reused or reinitialised private instance) apart from the
  physical plan shape.
  Patch 0048 destroys the private DuckDB instance in `on_proc_exit`, before the C library runs its thread-local and
  static destructors. pg_duckdb's shared instance keeps its upstream lifecycle.
  The DuckDB submodule is unchanged: DuckDB v2.0.1, `8d78114e90a53823803660bf821f6073ac87da8c`.
- Applied to v1.2.2, the series gives the tree pinned by `PG_DUCKDB_QUALIFIED_TREE` in
  [deps/pg_duckdb.env](../../deps/pg_duckdb.env). The public beta
  `v0.1.0-beta.1` uses tree `5337861dfac2c41db9d84de65d3abb982b34405a`.
- The provider attests `pg_duckdb.local_select.35`. Its copy of the interface,
  `include/pgduckdb/qi_select_provider.h`, must be identical to pg_qi's; the qualified suite checks this.

## Building it

For the Linux x86_64 public beta, use [the source archive build](../../scripts/beta/build.sh)
with Clang 18 and Clang++ 18 installed. The recipe selects those compilers
for pg_duckdb and verifies the checksum of the pinned DuckDB 2.0.1 archive.
The build manifest records the PostgreSQL and pg_duckdb compilers separately.

To develop the provider with a separately built DuckDB:

```sh
git clone https://github.com/duckdb/pg_duckdb.git
cd pg_duckdb
git checkout v1.2.2
git submodule update --init --recursive
git am /path/to/pg_qi/providers/pg_duckdb/patches/*.patch
git rev-parse 'HEAD^{tree}'    # Compare with PG_DUCKDB_QUALIFIED_TREE.
ERROR_ON_WARNING=1 make -j4 PG_CONFIG=/path/to/pg_config install
```

The lab builds the provider this way for PostgreSQL 16, 17, 18 and 19, with warnings treated as errors as pg_duckdb's
CI builds it. `tests/phase7/select_carrier/check_qualified.sh` takes the patched tree as `PG_DUCKDB_SOURCE`, and
`tools/phase7/select_site/prepare.sh` takes it as its provider source.

## Licence

The upstream pg_duckdb material in the patch series is under the MIT licence.
In the applied tree, `include/pgduckdb/qi_loaded_build_id.h` and
`include/pgduckdb/qi_select_provider.h` retain their pg_qi Apache-2.0 notices.
[Upstream licence](LICENSE) · [pg_qi licence](../../LICENSE) · [pg_qi notice](../../NOTICE)

## Known issues

The fixes for PQ-63 and PQ-64 are in the public beta. Positive controls
passed on the installed beta.1 stack. A lab provider built from its pinned
tree exercised the busy proof and mismatched identity refusals with valid
source data. The qualification index records the engine receipts and
lease recovery for these scenarios.

The stock provider can load with pg_qi. Stock CI observes PostgreSQL
fallback, while the patched build and a matching site calibration supply
the qualified DuckDB path.
[Qualification evidence](../../docs/public-beta-evidence.md)
