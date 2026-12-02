# Configuration and decision evidence

On the production build, `pg_qi.enabled` defaults to `on` and
`pg_qi.routing_mode` defaults to `off`. Set controls in a test session
first. Server, database, role and connection overrides can change the
effective values.
[Beta installation and troubleshooting](public-beta.md)

## Routing modes

| Value | Behaviour |
|---|---|
| `off` | Keeps pg_qi routing off and may still observe the planner path. |
| `shadow_p0` | Evaluates bounded planner facts and never requests delegation. |
| `shadow` | Evaluates compositional SELECT preflight and records the three gates without delegating. |
| `allowlist` | Experimental narrow lab classifier with a scoped planner-time request when its gates pass. |
| `bound` | Experimental lab mode for custom typed Bind plans with reviewed equivalence and measured savings. A clean decline from forced planning can cause a second native planning pass. |
| `qualified` | Retains the native plan and can select a provider when the portal first runs, with current capability evidence, a resource grant and a matching calibration. |

Use `qualified` only with the beta stack and measured calibration. The
other modes' laboratory allow-lists and scalar thresholds do not apply to
`qualified`. To stop new qualified decisions, set the mode to `off`,
verify the effective setting and handle already accepted portals.
[STOP and restore](public-beta-rollback.md)

## Settings visible in the production inventory

| Setting | Context | Boot value | Purpose |
|---|---|---|---|
| `pg_qi.enabled` | `superuser` | `on` | Enables pg_qi policy evaluation. |
| `pg_qi.routing_mode` | `superuser` | `off` | Selects the routing mode. |
| `pg_qi.bound_min_saving_ms` | `superuser` | `5000` | Minimum saving in milliseconds for a reviewed `bound` rule. |
| `pg_qi.bound_min_saving_percent` | `superuser` | `10` | Minimum percentage saving for a reviewed `bound` rule. |
| `pg_qi.spill_distinct_threshold` | `superuser` | `5.5` | DISTINCT workload threshold for shadow spill estimates. |
| `pg_qi.spill_group_threshold` | `superuser` | `4` | Grouping threshold for shadow spill estimates. |
| `pg_qi.spill_sort_threshold` | `superuser` | `2.5` | Sort threshold for shadow spill estimates. |
| `pg_qi.qualified_evidence_version` | `internal` | `1` | Version of the qualified receipt fields and reason codes. |
| `pg_qi.shadow_contract_version`, `pg_qi.shadow_decision_id` | `internal` | `1`, `0` | Planner-time contract and backend-local decision identifier. |
| `pg_qi.shadow_classifier_status`, `pg_qi.shadow_classifier_reason`, `pg_qi.shadow_context` | `internal` | `not_evaluated`, `candidate`, `unproved_outermost` | Planner-time classification and context. |
| `pg_qi.shadow_force_origin`, `pg_qi.shadow_policy_intent`, `pg_qi.shadow_request_applied` | `internal` | `off`, `pass_through`, `off` | Planner-time request and force ownership. |
| `pg_qi.shadow_observation`, `pg_qi.shadow_observed_engine`, `pg_qi.shadow_reason`, `pg_qi.shadow_verification` | `internal` | `none`, `unknown`, `no_completed_plan`, `unverified` | Planner-time observation and verification fields. |
| `pg_qi.shadow_p0_capability`, `pg_qi.shadow_p0_facts_reason`, `pg_qi.shadow_p0_facts_state` | `internal` | `unknown`, `no_query`, `unknown` | Bounded shadow P0 facts. |

Check the inventory against the running server after preload.

```sql
SELECT name, context, vartype, boot_val, enumvals
FROM pg_settings
WHERE name LIKE 'pg\_qi.%'
ORDER BY name;
SHOW pg_qi.qualified_evidence_version;
SHOW pg_qi.qualified_evidence;
```

## Settings queried explicitly

The installation also defines settings omitted from `pg_settings` and
`SHOW ALL`. Use explicit `SHOW` for diagnostics.

| Setting | Context | Purpose |
|---|---|---|
| `pg_qi.qualified_evidence` | `internal` | Qualified execution receipt. A fresh superuser session returns `none` before its first qualifying read. |
| `pg_qi.decision_v2` | `internal` | Atomic planner and execution evidence for the V2 contract. |
| `pg_qi.plan_features`, `pg_qi.stats_confidence`, `pg_qi.profile_evidence`, `pg_qi.benefit_evidence`, `pg_qi.spill_evidence`, `pg_qi.select_evidence`, `pg_qi.bound_key` | `internal` | Private V2 evidence and the legacy bound qualification key. Correlate records by their event identity. |
| `pg_qi.bound_policy` | `superuser` | Reviewed `bound` lab rules, empty by default. |
| `pg_qi.site_build_id`, `pg_qi.count_certificate_attestation` | `postmaster` | Shadow site identity and certificate attestation, empty and off by default. |
| `pg_qi.model_profile`, `pg_qi.count_certificate`, `pg_qi.count_certificate_approved_sha256` | `sighup` | Shadow model and certificate configuration, empty by default. |

Use an administrator connection for `qualified_evidence`. V2 records are
available to superusers or members of the administrator-created
`pgqi_diagnostic` role. Preserve unrecognised reason codes and check the
reported schema version before interpreting them. Settings introduced by
the provider and the measured site have their own scope.
[Qualified receipt v1](production-decision-contract.md#receipt-fields-and-reason-codes) · [V2 contract](phase7/PQ7-1-v2-decision-contract.md) · [Measured site settings](../tools/phase7/select_site/README.md)
