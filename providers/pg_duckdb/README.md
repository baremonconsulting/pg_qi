# pg_duckdb provider for qualified routing

`qualified` routing needs a provider that implements
[`qi_select_provider.h`](../../src/include/pg_qi/qi_select_provider.h). The stock pg_duckdb 1.2.3 release lacks this
interface. The downstream development series targets pg_duckdb 1.2.3.

- The 49 patches start at upstream v1.2.3 (`b4ef0b46f024fddbf537d744bff7ebc73a497047`). They retain the
  qualified local-read contract and integrate it with upstream main-thread dispatch and scan cleanup. The
  former query-text lifetime patch is covered by the upstream reader's owned query text. The common adaptation
  also carries the proved TOAST relation through the shared conversion helper and checks cleanup before fallback.
  Patches 0046–0048 add optional stage timings, separate instance-class evidence, and
  private-instance shutdown handling from the extended provider series. Patch 0049 adds the
  proof for direct grouped `COUNT` and `SUM` of `smallint` columns in one ordinary heap.
- The applied tree is `ac17f1bc066e1b91e9b23836ac1e84b9021cc166`, pinned in
  [deps/pg_duckdb.env](../../deps/pg_duckdb.env). Embedded DuckDB remains v2.0.1
  (`8d78114e90a53823803660bf821f6073ac87da8c`).
- The provider attests `pg_duckdb.local_select.36`. Its copy of the interface,
  `include/pgduckdb/qi_select_provider.h`, must be identical to pg_qi's. The qualified suite checks this.
  Calibration and evidence remain bound to the exact binaries, so the new provider tree requires its own
  qualification and site calibration.

For grouped reads, the provider proves one visible `smallint` key, exact key ordering, built-in
aggregate callbacks, one actual PostgreSQL heap scan, and aggregate input/output lineage in an
independent physical hash-group plan. Grouping sets, `HAVING`, `DISTINCT`, aggregate filters or
ordering, and multiplied or derived input rows remain outside that grouped rule. The physical
heap bound proves that every partial `SUM(smallint)` fits `bigint`; the result is transported
from DuckDB's exact `HUGEINT` to the PostgreSQL `bigint` descriptor. A nullable `smallint` key
has at most 65,537 possible result groups, which bounds materialisation independently of estimates.
The provider's functional proof alone does not establish a measured benefit.
- The [PQ-98 candidate evidence](../../docs/qualification-results/22df4f90.md) records separate successful
  unmonitored measured-site qualifications and the complete failed mixed-pilot acceptance result. The
  [claim boundary](../../docs/qualified-claim-boundary.md) preserves the historical accepted pin and scope.
- The released `v0.1.0-beta.1` archive retains pg_duckdb v1.2.2 and provider tree
  `5337861dfac2c41db9d84de65d3abb982b34405a`. Its evidence refers to that released stack.

## Building it

For a Linux x86_64 source build, use [the source archive build](../../scripts/beta/build.sh)
with Clang 18 and Clang++ 18 installed. The recipe selects those compilers
for pg_duckdb and verifies the checksum of the pinned DuckDB 2.0.1 archive.
The build manifest records the PostgreSQL and pg_duckdb compilers separately.

To develop the provider with a separately built DuckDB:

```sh
git clone https://github.com/duckdb/pg_duckdb.git
cd pg_duckdb
git checkout v1.2.3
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
