# Licences and source boundaries

Copyright 2026 Baremon s.r.o.

This revision licenses the first-party pg_qi core under the GNU Affero
General Public License, version 3 only (SPDX: `AGPL-3.0-only`). See
[LICENSE](LICENSE). This is a prospective grant for the independently owned
Baremon code, not a withdrawal of the Apache-2.0 permissions previously
granted. The released [v0.1.0-beta.1](https://github.com/baremonconsulting/pg_qi/releases/tag/v0.1.0-beta.1)
archive, source tag, hashes and licence remain unchanged.

[LICENSE_MAP.tsv](LICENSE_MAP.tsv) records the current tracked paths. It is
a source licensing map, not an installed-component SBOM or a determination
that every dependency is part of a combined work. Entries for mixed or
historical material preserve the existing applicable grants rather than
asserting a new licence over every fragment. A path with an explicit
applicable third-party licence or notice retains those terms.

## Source boundaries

| Material | Licence and scope |
| --- | --- |
| First-party server core and its own SQL, tests, tools, build and CI code | AGPL-3.0-only; explicit exceptions and historical/generated data are listed in the path map. |
| `src/include/pg_qi/qi_loaded_build_id.h`, `qi_select_provider.h` | Apache-2.0, unchanged. |
| `src/include/pg_qi/pgduckdb_local_operators.h`, `pgduckdb_local_read.h`, `pgduckdb_local_types.h` | Existing permissive terms retained for the shared provider contract; Apache-2.0 for Baremon-owned material previously distributed under the root grant, without asserting a new grant over any upstream fragment. No byte or hash change. |
| `providers/pg_duckdb/` | Upstream pg_duckdb material is MIT ([text](providers/pg_duckdb/LICENSE)); Baremon modifications retain their prior applicable grants. The mixed patch series is not relicensed as a whole; patch 0008 embeds an Apache-2.0 header. The applied provider tree, shared-header identities and original notices are retained. |
| DuckDB and vendor/data material | Separate pinned upstream inputs. Preserve their original licences and notices, including [DuckDB data notices](providers/pg_duckdb/notices/duckdb-data/). Do not assign AGPL to the upstream source solely because pg_qi uses it. |
| PostgreSQL and other upstream inputs | Preserve their [original PostgreSQL licence](https://www.postgresql.org/about/licence/) or other applicable input licences and attribution. |
| `scripts/taobench/` | Separate benchmark harness remains Apache-2.0. The mixed upstream patch retains CC0-1.0 for upstream TAOBench source; the archived profile is CC-BY-4.0. Both original upstream licence texts are included under LICENSES/. See [benchmark provenance](scripts/taobench/README.md). |
| Historical documentation, generated outputs and evidence fixtures | Prior Apache-2.0 grant for Baremon-owned material is retained; third-party material, data and generated outputs retain applicable original terms. No byte-level modification to historical release/evidence objects. |
| Independent future clients or integrations | May use separately indicated licences only where independently established; this revision grants no blanket exception for a combined or derivative work. |

The retained [Apache-2.0 text](LICENSES/Apache-2.0.txt) is the original
root licence; retain all applicable copyright, attribution, disclaimers,
NOTICE and prior patent grants. Licence texts for benchmark inputs are
the exact upstream texts at the pins recorded by the benchmark recipe.
See [NOTICE](NOTICE).

## Distributing covered source or runtime artefacts

For a release of this revision, provide the applicable licence texts,
NOTICE, the licence map and corresponding source of the covered work,
including the scripts and interface definitions needed to build, install
and modify it. Actual specifically required linked components must be
considered as part of the corresponding-source and combined-work
assessment. A distinct directory, repository or shared-object file is
not by itself a legal determination of independence.

Section 13 of AGPL addresses modified versions that support remote
interaction. Where applicable, the operator must prominently offer the
corresponding source of the modified version to remote users under the
terms of that section. The licence does not require the entire
customer system or independent external clients to be opened simply
because they use pg_qi. No extra purchasing restriction is imposed on
use allowed by the open-source licence.

For any binary artefact, preserve applicable upstream terms, identify
the exact source commit and build inputs, and qualify the actual
corresponding-source offer and licence contents before release.
[Distribution and notices](docs/public-beta-distribution.md) documents
the existing release/CI artefact paths.

Any separate commercial licence from Baremon applies only to material
for which Baremon has the necessary rights and does not limit rights
already granted under the applicable open-source licences. This source
revision does not create a proprietary core or a new feature-gated
variant. See [editions](docs/editions.md) and [contribution rules](CONTRIBUTING.md).
