# One extension, one commercial platform

> [!NOTE]
> This document defines the intended editions model. Items marked **planned**
> are future work. The public modes are `off`, `shadow` and `qualified`.
> Routing defaults to `off`. Earlier planner-time lab modes appear in
> historical records and the upgrade guide.
> [Public technical beta](public-beta.md)

## The single-extension rule

There is exactly one production PostgreSQL extension: `pg_qi`. The same source code, the same SQL objects, the same safety features and the same extension name are used for every user, whether or not they are a commercial customer.

The repository also contains `pg_qi_spike_test`, a dependent extension built only in explicit test builds (`PG_QI_TESTING=1`) for the Spike 1 verification surface. It is not an edition and is not part of the default production installation; see [WP14](phase2/WP14-production-test-boundary.md).

Certified builds distributed by Baremon (for example RPM or DEB packages, or container images published under a name such as `baremon-pg_qi`) may differ in packaging name, build provenance and support terms — never in functionality. Inside the database it is always:

```sql
CREATE EXTENSION pg_qi;
```

There are no proprietary, feature-gated or functionally different binary variants of `pg_qi`. This keeps bug reports unambiguous, upgrades predictable and the loaded library identity transparent.

## Open-source scope

The first-party pg_qi core in this source revision is licensed under
AGPL-3.0-only. The provider patch series, shared interfaces, benchmark
material and fetched build inputs retain their applicable licences and
notices. The published v0.1.0-beta.1 and previously granted rights remain
under their original terms. There is no requirement to buy a licence for
commercial use that complies with the applicable open-source terms.
[Licence boundaries](../LICENSING.md) · [Distribution and notices](public-beta-distribution.md)

The single-instance router and its safety mechanisms are open source in
this repository.

| Component | Status |
|---|---|
| Planner-hook integration and `pg_duckdb` delegation adapter | The planner preserves a native plan and can attach a carrier for execution-time provider selection. |
| Off switch | Set `pg_qi.routing_mode` to `off` to stop new routing requests. Use the STOP procedure for accepted portals and external force. |
| Query classification | Qualified routing uses provider capability proofs for each execution candidate. |
| Routing rules and eligibility policy | Execution-time selection uses matching semantic and calibrated benefit evidence. External policy is planned. |
| Admission control | Qualified routing requires a provider resource grant and site lease. Fleet-wide limits are planned. |
| Execution watchdog | Planned |
| Quarantine | Planned |
| Manual allow-lists and block-lists | Planned |
| Explain reason codes | Versioned backend-local shadow and qualified reason codes |
| Local decision telemetry | Read-only backend-local shadow and qualified receipts. Export and durable telemetry are planned. |

Once these components exist, everything needed to operate one instance safely will live in this repository.
[STOP and upgrade procedure](public-beta-rollback.md)

## Commercial scope

The commercial product, the **Baremon Query Intelligence Platform**, is planned and not yet available. It is designed to run outside the database and to provide fleet-scale analytics, cross-instance comparison, ROI evidence, recommendations, governance (RBAC, SSO, audit, compliance exports) and central policy authoring with signed distribution.

The platform will integrate with `pg_qi` exclusively through deliberate, public and versioned telemetry and policy interfaces. These interfaces are planned and not yet defined. Baremon may also provide certified builds, assessments, support and professional services under commercial terms. Any alternative commercial licence applies only to material for which Baremon has the necessary rights; it is optional and cannot supersede third-party obligations or existing open-source grants. A separate process, API or repository alone does not determine whether code forms an independent work. Proprietary source code, licensing mechanisms, private policy logic, customer-specific rules and commercial build material must not be committed to this repository.

## Dependency direction

```text
commercial platform  ─────►  deliberate public pg_qi interfaces (SQL / telemetry / policy contracts)
open-source pg_qi    ──X──►  commercial implementation
```

The open-source build must never require proprietary headers, source files, generated artefacts or credentials.

## Future proprietary database code

Commercial logic is designed to stay outside the database. If a compelling technical reason ever requires proprietary code to run inside PostgreSQL, it will ship as a clearly separate companion extension (for example `pg_qi_enterprise`, depending on `pg_qi`) — never as a modified or extended build of `pg_qi` itself. No such companion extension is currently planned.
