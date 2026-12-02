# Security Policy

## Supported versions

Until the first stable release, security fixes are provided only for the latest code on the `main` branch and the latest published pre-release, where applicable.

## Reporting a vulnerability

Report suspected security problems privately. When GitHub Private
Vulnerability Reporting is available, use **Security**, **Advisories**,
then **Report a vulnerability**. If the option is unavailable, use
Baremon's contact page to request a confidential reply.
[Security advisories](https://github.com/baremonconsulting/pg_qi/security/advisories) · [Baremon contact](https://www.baremon.eu/contact/)

Provide the PostgreSQL version, pg_qi tag or commit SHA, provider variant
and patch tree, operating system, operating configuration and a sanitised
decision reason. Describe the observed behaviour, its impact and any
ordinary test scenario that demonstrates it. Remove credentials, customer
SQL, query values and customer data before sharing diagnostics.

The maintainers review proposed public descriptions for sensitive content
before disclosure. The beta support guide describes the version and
configuration information that helps with triage.
[Beta support](docs/public-beta-support.md)

## Current safety boundary

The production build defaults to `off`. The `SUSET` routing control also
allows `shadow` and `qualified`. Shadow observation leaves the downstream
plan and any externally owned provider force unchanged. It publishes only
attributable client evidence to the session's current authorised reader.

Only `qualified` can select a provider. It requires a supported provider,
matching calibration and positive proof for the actual candidate, including
permissions, RLS, snapshot, result transport and cost. PostgreSQL retains
its plan for refusals before provider commitment. The qualified receipt
records engine, reason, scan count and build-bound plan and calibration
identities. The shadow snapshot has independent evidence records. Server
logs can contain query text when statement logging or `auto_explain` is
enabled. Share only the sanitised fields relevant to a report.
[Architecture](docs/architecture.md) · [Decision contract](docs/production-decision-contract.md)

Reports about planner-hook ordering, provider-force provenance, incorrect
delegation, plan verification or leakage of test-only controls
are security-relevant and should use the private reporting channel above.

## File privileges for disk spill

Stock pg_duckdb 1.2.1 and 1.2.2 require the effective non-superuser
PostgreSQL role to belong to both `pg_read_server_files` and
`pg_write_server_files` to keep `LocalFileSystem` available. The provider's
filesystem settings and the operating system's file permissions still apply.
[pg_duckdb 1.2.2 role check](https://github.com/duckdb/pg_duckdb/blob/v1.2.2/src/pg/permissions.cpp#L11-L15)

These grants cover files that PostgreSQL can read or write through its
operating system account. PostgreSQL warns that the roles bypass
database-level checks for direct file access and can lead to
superuser-level access. Reserve them for a dedicated execution role you
already trust with server files.
[PostgreSQL predefined roles](https://www.postgresql.org/docs/current/predefined-roles.html)

An upstream fix or a reviewed local pg_duckdb patch should let DuckDB write
its own spill files while preserving the usual file access checks for
application roles. [Upstream issue #864](https://github.com/duckdb/pg_duckdb/issues/864)
