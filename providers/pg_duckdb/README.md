# pg_duckdb provider for qualified routing

`qualified` routing needs a provider that implements
[`qi_select_provider.h`](../../src/include/pg_qi/qi_select_provider.h). The stock pg_duckdb 1.2.3 release lacks this
interface. The downstream development series targets pg_duckdb 1.2.3.

- The 49 patches start at upstream v1.2.3 (`b4ef0b46f024fddbf537d744bff7ebc73a497047`). They retain the
  qualified local-read contract and integrate it with upstream main-thread dispatch and scan cleanup. The
  former query-text lifetime patch is covered by the upstream reader's owned query text. The common adaptation
  also carries the proved TOAST relation through the shared conversion helper and checks cleanup before fallback.
  The extended provider series adds stage timings, separate instance-class evidence,
  private-instance shutdown handling and the versioned cooperative private-attempt budget.
- The applied tree is `022fb5dfb61d04c8869c0c4e32fb6715bc38b279`, pinned in
  [deps/pg_duckdb.env](../../deps/pg_duckdb.env). Embedded DuckDB remains v2.0.1
  (`8d78114e90a53823803660bf821f6073ac87da8c`).
- The provider attests `pg_duckdb.local_select.36`. Its copy of the interface,
  `include/pgduckdb/qi_select_provider.h`, must be identical to pg_qi's. The qualified suite checks this.
  Calibration and evidence remain bound to the exact binaries, so the new provider tree requires its own
  qualification and site calibration.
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

## Tracking upstream compatibility

The [patch inventory](patch-inventory.md) records the current series, source and
interface identities, shared-file dependencies, upstream overlap and the first
independent general-purpose patch. The scheduled and manual
[provider compatibility canary](../../.github/workflows/provider-compatibility-canary.yml)
resolves the latest stable release and upstream main separately. Each lane
records the exact source SHA and DuckDB gitlink, attempts the full patch series,
and verifies the stock provider's native fallback. Successfully patched trees
also run the synthetic qualified-provider and lifecycle controls.

See [production compatibility CI](../../docs/production-compatibility-ci.md#upstream-provider-compatibility-canary)
for the local commands, evidence format, optional general-patch comparison and
qualification boundary. New dependency pins require their own measured
qualification and approval.

## Licence

The upstream pg_duckdb material in the patch series is under the MIT licence.
In the applied tree, `include/pgduckdb/qi_loaded_build_id.h` and
`include/pgduckdb/qi_select_provider.h` retain their pg_qi Apache-2.0 notices.
The three other shared interface headers (`pgduckdb_local_types.h`,
`pgduckdb_local_operators.h` and `pgduckdb_local_read.h`) retain their
existing rights and remain byte-identical to the pinned contract (subject
to the existing local-read include-prefix normalisation). The downstream
patches retain their original per-component terms; no blanket relicensing
of the patch series or the pinned provider is implied by the prospective
AGPL-3.0-only licence of pg_qi's own core. Assess the corresponding-source
obligations of the actual combined binary before redistribution.
[Upstream licence](LICENSE) · [Retained Apache licence](../../LICENSES/Apache-2.0.txt)
· [Core licence](../../LICENSE) · [Licence map](../../LICENSING.md) · [Notice](../../NOTICE)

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
