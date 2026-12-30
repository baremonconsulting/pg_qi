# Contributing to pg_qi

Thank you for considering a contribution to `pg_qi`.

## Project stage

The project is preparing a public technical beta for isolated evaluation of
the pinned qualified stack. Discuss substantial architectural work in an
issue before implementation.
[Beta operator guide](docs/public-beta.md)

## Development environment

Install PostgreSQL server development packages for a supported major version, then run:

```bash
make PG_QI_TESTING=1 clean
make PG_QI_TESTING=1
sudo make PG_QI_TESTING=1 install
make PG_QI_TESTING=1 installcheck
```

The test server must preload `pg_duckdb,pg_qi`. The current matrix is
PostgreSQL 16–19, with exact GA source pins in the production matrix. See
[WP14 production/test boundary](docs/phase2/WP14-production-test-boundary.md)
for the production and test build contracts.

## Pull requests

A pull request should:

- solve one clearly described problem;
- preserve the PostgreSQL hook chain;
- include tests for observable behaviour;
- document version-specific behaviour;
- avoid allocations or catalogue access in critical paths unless justified;
- explain error-path and memory-context behaviour where relevant;
- update the changelog for user-visible changes.

## Coding conventions

- Write portable C compatible with the supported PostgreSQL versions.
- Follow PostgreSQL naming and formatting conventions where practical.
- Prefix externally visible symbols with `pg_qi_` or `qi_`.
- Treat compiler warnings as defects.
- Avoid undefined behaviour and implicit ownership rules.
- Add comments for invariants and non-obvious PostgreSQL lifecycle constraints.

## Writing

Use plain British English in documentation, code comments, user-facing
messages, commits and pull requests. Use spellings such as `behaviour`,
`optimise` and `organisation`. Use `program` for software.
Keep the original spelling in official names, identifiers, paths and quoted
output.

Start with the result or the action the reader needs to take. Name the
setting, command or observation that supports your point. Include any
condition that changes how the reader should use the result.

## Licence and provenance

For new contributions to the first-party pg_qi core, use AGPL-3.0-only.
Follow the per-path boundaries in [LICENSING.md](LICENSING.md) and
[LICENSE_MAP.tsv](LICENSE_MAP.tsv); shared interfaces, benchmark code and
third-party material retain their applicable licences and attribution.

By submitting a contribution, you confirm that you have the right to submit
it under the relevant open-source licence. This is not a grant of any
additional commercial relicensing rights. The maintainers must obtain
any necessary separately documented permissions before accepting or using
contributions that they intend to license on alternative terms. Do not
submit proprietary code, confidential information, customer query text,
customer schema names, credentials or data values.

Third-party code must have a compatible licence and clear attribution.
Update the licence map when adding or moving tracked files.
[Distribution and notices](docs/public-beta-distribution.md)

## Security

Do not report vulnerabilities publicly. Follow [SECURITY.md](SECURITY.md).
