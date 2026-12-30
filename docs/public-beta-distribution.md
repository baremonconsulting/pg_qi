# Public beta source and notices

## Historical v0.1.0-beta.1

The published v0.1.0-beta.1 technical beta is a source archive built by the
operator on Linux x86_64. That source archive carries the original pg_qi
Apache-2.0 licence and notice and the MIT licence for upstream pg_duckdb
material in the patch series. The applied provider tree retains Apache-2.0
notices on `include/pgduckdb/qi_loaded_build_id.h` and
`include/pgduckdb/qi_select_provider.h`.
[Released licence](https://github.com/baremonconsulting/pg_qi/blob/v0.1.0-beta.1/LICENSE)
· [Released notice](https://github.com/baremonconsulting/pg_qi/blob/v0.1.0-beta.1/NOTICE)
· [Provider licence](https://github.com/baremonconsulting/pg_qi/blob/v0.1.0-beta.1/providers/pg_duckdb/LICENSE)

The change of licence for future core source revisions does not alter this
released archive, its notices, or rights already granted.

The build fetches PostgreSQL 18.7 source and pg_duckdb 1.2.2 source at their
recorded revisions. The normal beta build downloads the pinned upstream
DuckDB 2.0.1 Linux shared-library archive and verifies its checksum. These
are separate upstream inputs. The build manifest records their revisions,
the applied provider tree and the resolved binaries.
[PostgreSQL licence](https://www.postgresql.org/about/licence/) · [DuckDB licence](https://duckdb.org/faq#is-duckdb-open-source) · [Released dependency pins](https://github.com/baremonconsulting/pg_qi/blob/v0.1.0-beta.1/deps/pg_duckdb.env)

## Future source and runtime artefacts

For a candidate incorporating the AGPL-3.0-only core, include the root
`LICENSE`, `NOTICE`, `LICENSING.md`, `LICENSE_MAP.tsv`, all applicable
texts under `LICENSES/`, and provider, vendor and data notices in the
corresponding source archive. Retain the exact source SHA and build inputs.
The root licence of this revision is [AGPL-3.0-only](../LICENSE); the
[original Apache licence](../LICENSES/Apache-2.0.txt) remains available
alongside it. See [Licence boundaries](../LICENSING.md).

When distributing a runtime artefact, provide the corresponding source
for the covered work, including any specifically required linked
components as applicable. Preserve original terms for those components.
The actual licence and source obligations of a combined binary, and
any applicable offer of source to remote users under AGPL section 13,
must be checked by the release owner before distribution.

## CI artefacts

- The audited `duckdb-library-1` ZIP from CI run `46450751775` contained
  `libduckdb.so`. The updated packaging keeps that filename at the archive
  root and adds the upstream DuckDB, vendored code and data licence files under
  `licences/duckdb/`. [Audited run](https://github.com/baremonconsulting/pg_qi/actions/runs/46450751775)
- The audited `asan-postgresql-1` ZIP from the stock Sanitizers run
  `46446939099` held an installed PostgreSQL 18 prefix with PostgreSQL,
  `auto_explain`, pg_qi, stock pg_duckdb and DuckDB. Its member list had no
  dedicated notice or licence files. The updated packaging keeps the runtime
  tarball at the archive root and adds the pg_qi, pg_duckdb, PostgreSQL and
  DuckDB notice files alongside it. For the AGPL core, the CI package also
  includes the exact pg_qi candidate source archive, its SHA and the retained
  Apache licence/other licence texts and path map. [Audited run](https://github.com/baremonconsulting/pg_qi/actions/runs/46446939099)
- The Qualified beta workflow retains the archive it built, build and run
  manifests, binary checksums, receipts, and the measured site inputs and
  reports. Preserve the release record before the workflow artefacts expire.
  [Workflow](../.github/workflows/qualified-beta.yml) · [Release procedure](releasing-public-beta.md)

DuckDB's ICU extension embeds generated collation and time-zone data.
The notices include CLDR 48, Unicode Character Database 17.0 and the ICU
data distribution of IANA tzdb 2026f used by the pinned DuckDB source.
Check the generated source's dataset versions when updating the DuckDB pin.
[Data notices](../providers/pg_duckdb/notices/duckdb-data) · [DuckDB ICU source](https://github.com/duckdb/duckdb/tree/8d78114e90a53823803660bf821f6073ac87da8c/extension/icu)

The release owner confirms the source archive's distribution rights and the
disposition of the CI runtime artefacts. A proposed binary release requires
an SBOM for the actual artefact, the notices of the linked dependencies and
verification of its supported ABI.
