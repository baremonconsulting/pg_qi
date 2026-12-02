# Public beta source and notices

The public technical beta is a source archive built by the operator on
Linux x86_64. The source archive carries the pg_qi Apache-2.0 licence and
notice and the MIT licence for upstream pg_duckdb material in the patch
series. The applied provider tree retains Apache-2.0 notices on
`include/pgduckdb/qi_loaded_build_id.h` and
`include/pgduckdb/qi_select_provider.h`.
[pg_qi licence](../LICENSE) · [pg_qi notice](../NOTICE) · [Provider licence](../providers/pg_duckdb/LICENSE)

The build fetches PostgreSQL 18.7 source and pg_duckdb 1.2.2 source at their
recorded revisions. The normal beta build downloads the pinned upstream
DuckDB 2.0.1 Linux shared-library archive and verifies its checksum. These
are separate upstream inputs. The build manifest records their revisions,
the applied provider tree and the resolved binaries.
[PostgreSQL licence](https://www.postgresql.org/about/licence/) · [DuckDB licence](https://duckdb.org/faq#is-duckdb-open-source) · [Dependency pins](../deps/pg_duckdb.env)

## CI artefacts

- The audited `duckdb-library-1` ZIP from CI run `46450751775` contained
  `libduckdb.so`. The updated packaging keeps that filename at the archive
  root and adds the upstream DuckDB and vendored licence files under
  `licences/duckdb/`. [Audited run](https://github.com/baremonconsulting/pg_qi/actions/runs/46450751775)
- The audited `asan-postgresql-1` ZIP from the stock Sanitizers run
  `46446939099` held an installed PostgreSQL 18 prefix with PostgreSQL,
  `auto_explain`, pg_qi, stock pg_duckdb and DuckDB. Its member list had no
  dedicated notice or licence files. The updated packaging keeps the runtime
  tarball at the archive root and adds the pg_qi, pg_duckdb, PostgreSQL and
  DuckDB notice files alongside it. [Audited run](https://github.com/baremonconsulting/pg_qi/actions/runs/46446939099)
- The Qualified beta workflow retains build and test evidence. Its upload list
  covers manifests, checksums, receipts and logs.
  [Workflow](../.github/workflows/qualified-beta.yml)

The release owner confirms the source archive's distribution rights and the
disposition of the CI runtime artefacts. A proposed binary release requires
an SBOM for the actual artefact, the notices of the linked dependencies and
verification of its supported ABI.
