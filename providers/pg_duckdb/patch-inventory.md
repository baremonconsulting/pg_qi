# Downstream pg_duckdb patch inventory

## Reproduced baseline

The accepted source is pg_duckdb v1.2.3 at
`b4ef0b46f024fddbf537d744bff7ebc73a497047`. Applying the 49 files in
[`patches/`](patches/) in their numeric order reproduces Git tree
`022fb5dfb61d04c8869c0c4e32fb6715bc38b279`. DuckDB is v2.0.1 at
`8d78114e90a53823803660bf821f6073ac87da8c`, with release archive SHA-256
`e25502612fed533a243b61f23a2a574daad030e7e88906222a5f0ab30d06769e`.
The provider interface version is 14 and the attestation is
`pg_duckdb.local_select.36`. The header comparison checks the provider
interface, loaded-build identity, local types, operators and local-read
header against the copy in pg_qi. The local-read header's include prefix
is normalised for that comparison.

| pg_qi interface header | SHA-256 |
| --- | --- |
| `qi_select_provider.h` | `54ebcccd1170830778461766ebda5ea355036ef202defae980551803e121e5ae` |
| `qi_loaded_build_id.h` | `84b99f2dc7a4de470946d6d0180322d80df4f231db37157f93714c0179322014` |
| `pgduckdb_local_types.h` | `ab3d29924cca7425494677b05ec29a8d15debf6bbd50fc335652e5f6dd990f0f` |
| `pgduckdb_local_operators.h` | `2049124872514297705ac7078ab3b9080c7e84c680e3a56e267d20323e12afd7` |
| `pgduckdb_local_read.h` | `d69f1dc6d79ca6681e90c7a702e88e70301636baed57d19541ad9b5ac542e9b6` |

## Licence boundary

The numbered patches and upstream-ready patch retain the applicable original
terms for their upstream and downstream material; the mixed patch series is
not relicensed as a whole. In particular, patch 0008 embeds a shared
Apache-2.0 header. The five shared interface files listed above are outside
the prospective AGPL-3.0-only core change and retain their prior terms and
recorded byte identities. [Upstream MIT licence](LICENSE)
· [Retained Apache licence](../../LICENSES/Apache-2.0.txt)
· [Licence map](../../LICENSING.md)

## Dependencies and reduction candidates

The ordered series is the integration unit. The table records every patch,
its primary responsibility and all earlier patches that modify at least
one of its files. The shared-path predecessors are conservative review
candidates. A removal also requires checking cross-file symbol dependencies,
ABI and behavioural equivalence. Patch order, SHA-256 and the resulting
prefix tree are retained by the compatibility canary on every run.

- **Provider** contains the preview, proof, execution, resource or
  lifecycle contract and its implementation-specific corrections.
- **Integration** changes the provider and shared pg_duckdb code. Its
  general parts are candidates for independent extraction after review.
- **General component** identifies the first independently reviewable
  ownership change within a mixed patch.
- **Documentation** changes the public interface's explanatory comments.

The final column counts paths also changed by upstream between v1.2.3
and the main commit below. The patch file identifies the individual paths.

| Patch | Responsibility | Classification | Shared-path predecessors | Upstream overlap |
| --- | --- | --- | --- | ---: |
| [0001](patches/0001-Observe-an-isolated-typed-local-read-plan-before-exe.patch) | Observe an isolated typed local read plan before execution | Provider | — | 0 |
| [0002](patches/0002-Gate-a-private-read-on-the-exact-active-DuckDB-physi.patch) | Gate a private read on the exact active DuckDB physical plan | Integration | 0001 | 2 |
| [0003](patches/0003-Bind-the-local-source-scan-to-locked-heap-identity-a.patch) | Bind the local source scan to locked heap identity and preserve SQLSTATE | Integration | 0001–0002 | 2 |
| [0004](patches/0004-Poll-interrupts-during-bounded-heap-scans-and-declin.patch) | Poll interrupts during bounded heap scans and decline TOAST access | Integration | 0001–0003 | 1 |
| [0005](patches/0005-Preserve-PostgreSQL-errors-and-interrupt-cleanup-dur.patch) | Preserve PostgreSQL errors and interrupt cleanup during typed Bind | Provider | 0001–0004 | 0 |
| [0006](patches/0006-Attest-typed-SELECT-input-storage-and-output-at-phys.patch) | Attest typed SELECT input, storage and output at physical adoption | Integration | 0001–0005 | 2 |
| [0007](patches/0007-Prove-operations-and-output-provenance-on-the-retain.patch) | Prove operations and output provenance on the retained local SELECT plan | Provider | 0001–0006 | 0 |
| [0008](patches/0008-Prove-composable-pg_duckdb-SELECT-plans-against-the-.patch) | Prove composable pg_duckdb SELECT plans against the native portal | Integration | 0001–0007 | 2 |
| [0009](patches/0009-Attest-exact-directional-mappings-on-the-adopted-SEL.patch) | Attest exact directional mappings on the adopted SELECT plan | Provider | 0001–0008 | 0 |
| [0010](patches/0010-Compose-checked-operation-modules-and-retain-proven-.patch) | Compose checked operation modules and retain proven join pushdown | Provider | 0001–0009 | 0 |
| [0011](patches/0011-Report-candidate-work-and-keep-command-snapshots-acr.patch) | Report candidate work and keep command snapshots across autocommit Bind | Integration | 0001–0010 | 1 |
| [0012](patches/0012-Prove-visible-ordering-and-read-only-repeatable-snap.patch) | Prove visible ordering and read-only repeatable snapshots for local SELECTs | Provider | 0001–0011 | 0 |
| [0013](patches/0013-Attest-physical-plan-sources-and-check-live-provider.patch) | Attest physical plan sources and check live provider resource ceilings | Provider | 0001–0012 | 0 |
| [0014](patches/0014-Attest-original-Bind-inputs-and-initialize-a-contain.patch) | Attest original Bind inputs and initialize a contained cold provider | Provider | 0001–0013 | 0 |
| [0015](patches/0015-Use-native-detoasting-for-bounded-provider-values-an.patch) | Use native detoasting for bounded provider values and reserve conversion buffers | Integration | 0001–0014 | 2 |
| [0016](patches/0016-Compose-proven-single-reference-CTEs-with-local-SELE.patch) | Compose proven single-reference CTEs with local SELECT plans | Provider | 0001–0015 | 0 |
| [0017](patches/0017-Prove-variable-data-bounds-with-constraints-in-the-e.patch) | Prove variable data bounds with constraints in the execution snapshot | Provider | 0001–0016 | 0 |
| [0018](patches/0018-Attest-physical-operator-identities-and-stage-bounde.patch) | Attest physical operator identities and stage bounded materialization | Provider | 0001–0017 | 0 |
| [0019](patches/0019-Prove-stored-decimal-and-temporal-domains-with-snaps.patch) | Prove stored decimal and temporal domains with snapshot-visible constraints | Integration | 0001–0018 | 2 |
| [0020](patches/0020-Propagate-original-PostgreSQL-errors-before-private-.patch) | Propagate original PostgreSQL errors before private resource fallback | General component + integration | 0001–0019 | 2 |
| [0021](patches/0021-Attest-read-only-SPI-SELECTs-and-preserve-extended-e.patch) | Attest read-only SPI SELECTs and preserve extended error context once | Integration | 0001–0020 | 1 |
| [0022](patches/0022-Declare-the-streaming-buffer-and-key-the-plan-struct.patch) | Declare the streaming buffer and key the plan structure by relation position | Provider | 0001–0021 | 0 |
| [0023](patches/0023-Bound-streamed-units-by-DuckDB-s-own-allocation-acco.patch) | Bound streamed units by DuckDB's own allocation accounting | Provider | 0001–0022 | 0 |
| [0024](patches/0024-Name-DuckDB-s-planner-scan-and-decline-forced-execut.patch) | Name DuckDB's planner scan and decline forced execution in the provider | Provider | 0001–0023 | 0 |
| [0025](patches/0025-Keep-private-reads-on-one-thread-and-fall-back-on-un.patch) | Keep private reads on one thread and fall back on unreadable stored values | Integration | 0001–0024 | 1 |
| [0026](patches/0026-Release-failed-TOAST-reads-start-no-async-threads-an.patch) | Release failed TOAST reads, start no async threads and bound empty reads | Integration | 0001–0025 | 2 |
| [0027](patches/0027-Document-which-executions-must-declare-every-later-c.patch) | Document which executions must declare every later context | Documentation | 0008–0011, 0013–0014, 0018, 0021, 0024–0026 | 0 |
| [0028](patches/0028-Roll-back-the-subtransaction-of-every-out-of-line-re.patch) | Roll back the subtransaction of every out-of-line read | Integration | 0001–0026 | 1 |
| [0029](patches/0029-Declare-no-spill-into-a-disabled-file-system.patch) | Declare no spill into a disabled file system | Provider | 0001–0026, 0028 | 0 |
| [0030](patches/0030-Bind-proven-relations-by-OID-and-stream-only-in-free.patch) | Bind proven relations by OID and stream only in free memory | Integration | 0001–0026, 0028–0029 | 0 |
| [0031](patches/0031-Keep-filters-over-toastable-columns-above-the-scan-a.patch) | Keep filters over toastable columns above the scan and serve signals between ranges | Integration | 0001–0026, 0028–0030 | 0 |
| [0032](patches/0032-Pass-a-non-const-TupleDesc-to-TupleDescAttr.patch) | Pass a non-const TupleDesc to TupleDescAttr | Provider | 0001–0026, 0028–0031 | 0 |
| [0033](patches/0033-Build-the-local-read-without-Weffc-warnings.patch) | Build the local read without -Weffc++ warnings | Provider | 0001–0026, 0028–0032 | 0 |
| [0034](patches/0034-Keep-backend-exit-out-of-DuckDB-scan-calls.patch) | Keep backend exit out of DuckDB scan calls | Integration | 0001–0026, 0028–0033 | 0 |
| [0035](patches/0035-Keep-filters-over-every-variable-width-column-above-.patch) | Keep filters over every variable-width column above the scan | Provider | 0001–0026, 0028–0034 | 0 |
| [0036](patches/0036-Leave-a-read-s-DuckDB-objects-alone-when-the-process.patch) | Leave a read's DuckDB objects alone when the process exits inside DuckDB | Provider | 0001–0026, 0028–0035 | 0 |
| [0037](patches/0037-Take-TOAST-locks-without-waiting-inside-a-delegated-.patch) | Take TOAST locks without waiting inside a delegated read | Integration | 0001–0026, 0028–0036 | 1 |
| [0038](patches/0038-Include-storage-ipc.h-on-every-PostgreSQL-major.patch) | Include storage/ipc.h on every PostgreSQL major | Provider | 0001–0026, 0028–0037 | 0 |
| [0039](patches/0039-Test-the-TOAST-read-s-volatile-flags-directly-after-.patch) | Test the TOAST read's volatile flags directly after its error | Integration | 0006, 0008, 0015, 0019, 0025–0026, 0028, 0037 | 1 |
| [0040](patches/0040-Count-a-delegated-read-s-bound-heap-scan-once.patch) | Count a delegated read's bound heap scan once | Integration | 0002–0004, 0008, 0020, 0031, 0034 | 0 |
| [0041](patches/0041-Use-British-spelling-in-the-provider-interface-s-com.patch) | Use British spelling in the provider interface's comments | Documentation | 0008–0011, 0013–0014, 0018, 0021, 0024–0027 | 0 |
| [0042](patches/0042-Decline-qualified-reads-when-proof-locks-are-busy.patch) | Decline qualified reads when proof locks are busy | Provider | 0001–0026, 0028–0038 | 0 |
| [0043](patches/0043-Validate-a-bound-TOAST-source-before-taking-locks.patch) | Validate a bound TOAST source before taking locks | Integration | 0001–0026, 0028–0039, 0042 | 1 |
| [0044](patches/0044-Document-candidate-identities-required-by-qualified-.patch) | Document candidate identities required by qualified routing | Documentation | 0008–0011, 0013–0014, 0018, 0021, 0024–0027, 0041 | 0 |
| [0045](patches/0045-Preserve-bound-scan-identity-and-cleanup-across-prov.patch) | Preserve bound scan identity and cleanup across provider dispatch | Integration | 0001–0026, 0028–0039, 0042–0043 | 1 |
| [0046](patches/0046-Report-optional-qualified-SELECT-stage-timings.patch) | Report optional qualified SELECT stage timings | Provider | 0001–0038, 0041–0045 | 0 |
| [0047](patches/0047-Attest-provider-instance-class-separately-from-plan-.patch) | Attest provider instance class separately from plan shape | Provider | 0001–0038, 0041–0046 | 0 |
| [0048](patches/0048-Destroy-the-private-DuckDB-instance-at-proc_exit.patch) | Destroy the private DuckDB instance at proc_exit | Provider | 0001–0026, 0028–0038, 0042–0043, 0045–0047 | 0 |
| [0049](patches/0049-Bound-qualified-private-read-attempts-cooperatively.patch) | Bound qualified private read attempts cooperatively | Integration | 0001–0038, 0040–0048 | 1 |

## Upstream comparison, 2026-12-30

The latest stable release was v1.2.3. Upstream main was
`0562a536ecabdac67f4fdf0e181fd5145095ffd1` (tree
`26c12a43196d2b11bfd4ce69d0d0dc34c40c4b9e`), sixteen commits ahead of
that release, with the same DuckDB gitlink. Eighteen downstream patches
share files with those upstream changes. The earlier comparison at
`3da010d64150fc3ecea6d7275e46f85983b58b54` had already stopped at patch
0003. The current strict application again succeeds for 0001 and 0002
(prefix tree `f348ba9e19ef0c041f549d745e8cc3425fc24d7e`) and fails at
0003 in `include/pgduckdb/utility/cpp_wrapper.hpp`. Upstream commit
`933604fa081ee47ef5c78371d861715cd462b9fd` changed the wrapper's rvalue
forwarding. Applying a partial provider series cannot establish its ABI
or qualified execution contract.

The upstream reader's owned query text in
`ec90a4e31f92a7dfcd8dc7681ef7ef447a2feb0b` covers the historical query-text
lifetime correction removed during the v1.2.3 rebase. Upstream
`f981cfa82c525f2824090de24a647d1b325c2803` already supplies SQLSTATE,
DETAIL and HINT transport for ordinary errors, and
`c1bf9efa5d55f92d39237782b1cfd1fac882d966` supplies main-thread scan
dispatch. The retained qualified error contract and local scan ownership
add further requirements. The overlapping changes are review inputs;
this audit identifies no additional complete downstream patch that can
be removed safely.

### First general component

[`upstream-ready/0001-Release-owned-PostgreSQL-error-copy.patch`](upstream-ready/0001-Release-owned-PostgreSQL-error-copy.patch)
extracts a small ownership correction from the responsibility of patch 0020.
It gives the copied PostgreSQL `ErrorData` an explicit C++ lifetime in
`ThrowAsDuckdbException`, preserving the existing message, SQLSTATE,
DETAIL and HINT transport. It applies to both v1.2.3 and the observed
main commit. The prepared main-based candidate commit is
`9f845bd0cc24fbd12a85ac5bffdc26f2d08d5c7f` (tree
`04f7f04f317002640ac3396a43e584d0acfc6ff1`); the patch file SHA-256 is
`a978a96258b6b8a9914d83e4484c0abc6c2c64f09c4d0b463012a146f877b1b0`.
The canary's optional upstream-ready lane compares the existing upstream
error regression, stock native fallback and instrumented execution on
independent builds. The integrated patch 0020 also transports qualified
error metadata and preserves the refusal and cleanup contract. Those
responsibilities and the 48-patch prefix of the current series remain in use.

Any future extraction or rebase must repeat the header and binary
identity checks, functional positive and negative controls, relevant
sanitizer/lifecycle tests, and measured qualification for a proposed new
pin. See [production compatibility CI](../../docs/production-compatibility-ci.md)
for the canary and the required qualification process.
