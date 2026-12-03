# Public beta qualification evidence

## v0.1.0-beta.1 · 3 December 2026

| Identity | Value |
|---|---|
| pg_qi source | `de2a4628af066f1880003db83f8fe27b88680c88` |
| pg_duckdb 1.2.2 patched tree | `5337861dfac2c41db9d84de65d3abb982b34405a` |
| Public source gzip SHA-256 | `6c35e97c4e49eac1729fbf3852e681a5475d06ca1a5bebd8a6d657dcd76b0ff6` |
| Decompressed tar SHA-256 | `f73d2c1cfa5c52eae622ffd8954030659f1894e1c98ec78abb4fdae014fcbcdf` |

The public asset uses gzip level 9 and the original CI build used level 6.
Their decompressed tar checksums match. The public asset is the reference
for operator installation and long-term retention.
[Public release](https://github.com/baremonconsulting/pg_qi/releases/tag/v0.1.0-beta.1) · [Source archive](https://github.com/baremonconsulting/pg_qi/releases/download/v0.1.0-beta.1/pg_qi-v0.1.0-beta.1.tar.gz)

| Gate | Result | Scope |
|---|---|---|
| Functional | PASS | Exact main SHA, with stock PostgreSQL 16–19 checks and the pinned patched stack on PostgreSQL 18.7. [Main CI](https://github.com/baremonconsulting/pg_qi/actions/runs/46960264125) |
| Measured | PASS | Post-merge Qualified beta, uninstrumented PostgreSQL 18.7, patched pg_duckdb 1.2.2 and DuckDB 2.0.1. [Qualified beta](https://github.com/baremonconsulting/pg_qi/actions/runs/46960263619) |
| Patched ASan | PASS | Exact release source with ASan-instrumented PostgreSQL, pg_qi, pg_duckdb, DuckDB and `auto_explain`. Leak and stack use-after-return detection were disabled. |
| Patched UBSan | PASS | Exact release source with instrumented PostgreSQL, pg_qi, pg_duckdb and `auto_explain`. Function and vptr checks were disabled in the recipe. UBSan for the pinned prebuilt DuckDB was NOT_RUN. |
| Stock sanitisers | Separate | The stock workflow exercises PostgreSQL with the upstream pg_duckdb build. [Stock Sanitizers](https://github.com/baremonconsulting/pg_qi/actions/runs/47016966449) |
| Independent operator review | Signed | Installation, STOP and restore and private reporting access were confirmed for the exact release SHA on 3 December 2026 UTC. The maintainer's GO and the signed review are retained in the private release record. |

The patched Azure runs rebuilt pg_qi and verified the reused, pinned
dependencies and their binary checksums.

The focused checks used the installed beta.1 stack for the positive
controls and an isolated provider fixture built from its pinned tree for
synthetic refusal inputs. PQ-63 verified native results and zero provider
scans for all three simulated busy proof checks. The unmodified provider
gave a native `deadline` receipt under a short statement deadline.
Subsequent queries delegated in both sessions after the shared lease was
released. PQ-64 verified a native `source_data` receipt with equal rows
after a simulated identity mismatch. One provider scan had been
initialised. The fixture verified refusal before trying to lock the TOAST
source for the value, and the peer session could still delegate.
[PQ-63](https://baremon.atlassian.net/browse/PQ-63) · [PQ-64](https://baremon.atlassian.net/browse/PQ-64)

The confirmation used one fully cached read-only workload with
materialised text results. For 12 paired simple-protocol literal runs the
median completion times were 1,994 ms on PostgreSQL and 577 ms on DuckDB.
For 12 paired custom typed Bind runs the medians were 1,978 ms and 572 ms.
The one-sided 95% upper bounds on the median paired ratio were about
0.298 for each form. The delegated control reported `engine=duckdb` and
`provider_scans=1`. The concurrency control stayed native with zero
provider scans. [Measured site and method](../tools/phase7/select_site/README.md)

## Future prereleases

Record the exact source SHA, public archive hashes, public run links and
gate outcomes for each release. The evidence schema distinguishes
`PASS`, `FAIL` and `NOT_RUN`. Include the measured workload scope, patched
sanitiser limits and review completion with each candidate. Keep the
verified archive and retained evidence with the release record.
[Qualification and sign-off procedure](releasing-public-beta.md)
