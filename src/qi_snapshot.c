/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: Apache-2.0
 */

#include "postgres.h"

#include "access/htup_details.h"
#include "catalog/pg_authid.h"
#include "common/shortest_dec.h"
#include "fmgr.h"
#include "miscadmin.h"
#include "nodes/parsenodes.h"
#include "pg_qi/qi_delegation.h"
#include "pg_qi/qi_lifecycle.h"
#include "pg_qi/qi_snapshot.h"
#include "utils/acl.h"
#include "utils/guc.h"
#include "utils/syscache.h"

#define QI_SNAPSHOT_INCARNATION_BYTES 16
#define QI_SNAPSHOT_RENDER_BYTES 1024
#define QI_COMPOSITE_SNAPSHOT_RENDER_BYTES 2048
#define QI_COMPOSITE_SNAPSHOT_PREFIX "v=3;sv=3;"
#define QI_PLAN_FEATURE_RENDER_BYTES 1024
#define QI_STATS_CONFIDENCE_RENDER_BYTES 768
#define QI_PROFILE_EVIDENCE_RENDER_BYTES 512
#define QI_BENEFIT_EVIDENCE_RENDER_BYTES 512
#define QI_SPILL_EVIDENCE_RENDER_BYTES 512
#define QI_SELECT_EVIDENCE_RENDER_BYTES 512

typedef struct QiV2SnapshotEvent
{
    QiV2SnapshotCandidate candidate;
    uint64 event_sequence;
} QiV2SnapshotEvent;

typedef struct QiV2SnapshotStore
{
    bool initialized;
    bool available;
    bool exhausted;
    bool has_event;
    uint8 incarnation[QI_SNAPSHOT_INCARNATION_BYTES];
    uint64 generation;
    uint64 event_sequence;
    int active_slot;
    QiV2SnapshotEvent slots[2];
} QiV2SnapshotStore;

static QiV2SnapshotStore qi_snapshot_store;
static char *qi_snapshot_placeholder = NULL;
static char qi_snapshot_render_buffer[QI_SNAPSHOT_RENDER_BYTES];
static char *qi_composite_snapshot_placeholder = NULL;
static char qi_composite_snapshot_buffer[QI_COMPOSITE_SNAPSHOT_RENDER_BYTES];
static char *qi_plan_feature_placeholder = NULL;
static char qi_plan_feature_render_buffer[QI_PLAN_FEATURE_RENDER_BYTES];
static char *qi_stats_confidence_placeholder = NULL;
static char qi_stats_confidence_render_buffer[
    QI_STATS_CONFIDENCE_RENDER_BYTES];
static char *qi_profile_evidence_placeholder = NULL;
static char qi_profile_evidence_render_buffer[
    QI_PROFILE_EVIDENCE_RENDER_BYTES];
static char *qi_benefit_evidence_placeholder = NULL;
static char qi_benefit_evidence_render_buffer[
    QI_BENEFIT_EVIDENCE_RENDER_BYTES];
static char *qi_spill_evidence_placeholder = NULL;
static char qi_spill_evidence_render_buffer[QI_SPILL_EVIDENCE_RENDER_BYTES];
static char *qi_bound_key_placeholder = NULL;
static char *qi_select_evidence_placeholder = NULL;
static char qi_select_evidence_render_buffer[QI_SELECT_EVIDENCE_RENDER_BYTES];

static void
qi_snapshot_initialize(void)
{
    if (qi_snapshot_store.initialized)
        return;

    qi_snapshot_store.initialized = true;
    qi_snapshot_store.generation = 1;
    qi_snapshot_store.active_slot = 0;
    qi_snapshot_store.available =
        pg_strong_random(qi_snapshot_store.incarnation,
                         sizeof(qi_snapshot_store.incarnation));
}

static void
qi_snapshot_reset_lifetime(void)
{
    qi_snapshot_initialize();
    qi_snapshot_store.has_event = false;
    MemSet(qi_snapshot_store.slots, 0, sizeof(qi_snapshot_store.slots));

    /* Counter exhaustion is backend-lifetime state and reconnect-only. */
    if (!qi_snapshot_store.exhausted)
        qi_snapshot_store.event_sequence = 0;

    if (qi_snapshot_store.generation == PG_UINT64_MAX)
    {
        qi_snapshot_store.available = false;
        qi_snapshot_store.exhausted = true;
        return;
    }
    qi_snapshot_store.generation++;
}

static bool
qi_snapshot_authorized(void)
{
    Oid role_oid;
    HeapTuple role_tuple;
    bool authorized;

    if (superuser())
        return true;
    role_oid = get_role_oid(QI_SNAPSHOT_DIAGNOSTIC_ROLE, true);
    if (!OidIsValid(role_oid))
        return false;
    role_tuple = SearchSysCache1(AUTHOID, ObjectIdGetDatum(role_oid));
    if (!HeapTupleIsValid(role_tuple))
        return false;
    authorized = !((Form_pg_authid) GETSTRUCT(role_tuple))->rolcanlogin &&
        has_privs_of_role(GetUserId(), role_oid);
    ReleaseSysCache(role_tuple);
    return authorized;
}

static const char *
qi_mode_name(QiRoutingMode mode)
{
    switch (mode)
    {
        case QI_ROUTING_OFF: return "off";
        case QI_ROUTING_ALLOWLIST: return "allowlist";
        case QI_ROUTING_SHADOW_P0: return "shadow_p0";
        case QI_ROUTING_BOUND: return "bound";
        case QI_ROUTING_SHADOW: return "shadow";
        case QI_ROUTING_QUALIFIED: return "qualified";
    }
    return "invalid";
}

static const char *
qi_gate_name(QiGateState state)
{
    switch (state)
    {
        case QI_GATE_NOT_EVALUATED: return "not_evaluated";
        case QI_GATE_PASS: return "pass";
        case QI_GATE_VETO: return "veto";
        case QI_GATE_UNKNOWN: return "unknown";
    }
    return "invalid";
}

static const char *
qi_recommendation_name(QiV2Recommendation recommendation)
{
    switch (recommendation)
    {
        case QI_V2_WOULD_PASS_THROUGH: return "would_pass_through";
        case QI_V2_WOULD_DELEGATE: return "would_delegate";
        case QI_V2_INSUFFICIENT_EVIDENCE: return "insufficient_evidence";
    }
    return "invalid";
}

static const char *
qi_context_name(QiShadowContext context)
{
    switch (context)
    {
        case QI_SHADOW_CONTEXT_UNPROVED_OUTERMOST: return "unproved_outermost";
        case QI_SHADOW_CONTEXT_NESTED: return "nested";
        case QI_SHADOW_CONTEXT_PROVEN_CLIENT: return "proven_client";
    }
    return "invalid";
}

static const char *
qi_policy_name(QiPolicyIntent policy)
{
    return policy == QI_POLICY_REQUEST_DELEGATION
        ? "request_delegation" : "pass_through";
}

static const char *
qi_force_name(QiForceOrigin force)
{
    switch (force)
    {
        case QI_FORCE_OFF: return "off";
        case QI_FORCE_EXTERNAL: return "external";
        case QI_FORCE_QI_STACK: return "qi_stack";
    }
    return "invalid";
}

static const char *
qi_engine_name(QiShadowEngine engine)
{
    return engine == QI_SHADOW_ENGINE_DUCKDB ? "duckdb" : "unknown";
}

static const char *
qi_verification_name(QiVerification verification)
{
    return verification == QI_VERIFICATION_VERIFIED
        ? "verified" : "unverified";
}

static const char *
qi_observation_name(QiShadowObservation observation)
{
    switch (observation)
    {
        case QI_SHADOW_OBSERVATION_NONE: return "none";
        case QI_SHADOW_OBSERVATION_NO_AUTHORITATIVE_MATCH:
            return "no_authoritative_match";
        case QI_SHADOW_OBSERVATION_DUCKDB_SCAN_AT_DOWNSTREAM_BOUNDARY:
            return "duckdb_scan_at_downstream_boundary";
    }
    return "invalid";
}

static const char *
qi_p0_state_name(QiShadowP0FactsState state)
{
    return state == QI_SHADOW_P0_FACTS_BOUNDED ? "bounded" : "unknown";
}

static const char *
qi_lifecycle_name(QiPlanLifecycle lifecycle)
{
    switch (lifecycle)
    {
        case QI_PLAN_LIFECYCLE_UNPROVED: return "unproved";
        case QI_PLAN_LIFECYCLE_FRESH_EXECUTION: return "fresh_execution";
    }
    return "invalid";
}

static const char *
qi_p0_reason_name(QiShadowP0FactsReason reason)
{
    switch (reason)
    {
        case QI_SHADOW_P0_FACTS_OK: return "ok";
        case QI_SHADOW_P0_FACTS_NO_QUERY: return "no_query";
        case QI_SHADOW_P0_FACTS_LIMIT: return "limit";
        case QI_SHADOW_P0_FACTS_CATALOG_MISS: return "catalog_miss";
        case QI_SHADOW_P0_FACTS_UNSUPPORTED_SHAPE:
            return "unsupported_shape";
        case QI_SHADOW_P0_FACTS_UNSUPPORTED_NODE:
            return "unsupported_node";
        case QI_SHADOW_P0_FACTS_UNSUPPORTED_RELATION:
            return "unsupported_relation";
        case QI_SHADOW_P0_FACTS_CATALOG_MISMATCH:
            return "catalog_mismatch";
    }
    return "invalid";
}

static void
qi_snapshot_incarnation_hex(char *destination, Size destination_size)
{
    static const char digits[] = "0123456789abcdef";
    Size i;

    if (destination_size < QI_SNAPSHOT_INCARNATION_BYTES * 2 + 1)
        return;
    for (i = 0; i < QI_SNAPSHOT_INCARNATION_BYTES; i++)
    {
        destination[i * 2] = digits[qi_snapshot_store.incarnation[i] >> 4];
        destination[i * 2 + 1] = digits[qi_snapshot_store.incarnation[i] & 15];
    }
    destination[QI_SNAPSHOT_INCARNATION_BYTES * 2] = '\0';
}

static const char *
qi_snapshot_show(void)
{
    QiV2SnapshotEvent *event;
    QiV2SnapshotCandidate *candidate;
    QiV2Decision *decision;
    char incarnation[QI_SNAPSHOT_INCARNATION_BYTES * 2 + 1] = "";
    int written;

    qi_snapshot_initialize();
    if (!qi_snapshot_authorized())
        return "v=2;sv=2;s=denied";
    if (qi_snapshot_store.exhausted)
        return "v=2;sv=2;s=exhausted";
    if (!qi_snapshot_store.available)
        return "v=2;sv=2;s=unavailable";

    qi_snapshot_incarnation_hex(incarnation, sizeof(incarnation));
    if (!qi_snapshot_store.has_event)
    {
        snprintf(qi_snapshot_render_buffer, sizeof(qi_snapshot_render_buffer),
                 "v=2;sv=2;s=none;cid=%s;g=" UINT64_FORMAT ";e=0",
                 incarnation, qi_snapshot_store.generation);
        return qi_snapshot_render_buffer;
    }

    event = &qi_snapshot_store.slots[qi_snapshot_store.active_slot];
    candidate = &event->candidate;
    if (candidate->token.effective_user != GetUserId() ||
        candidate->token.session_user != GetSessionUserId())
        return "v=2;sv=2;s=withheld";

    decision = &candidate->decision;
    written = snprintf(qi_snapshot_render_buffer,
        sizeof(qi_snapshot_render_buffer),
        "v=2;sv=2;s=complete;cid=%s;g=" UINT64_FORMAT
        ";e=" UINT64_FORMAT ";mode=%s;enabled=%s;context=%s"
        ";eligible=%s;safe=%s;beneficial=%s;barrier=%s"
        ";recommendation=%s;reason=%d;rule=%d;model=%d;certificate=%d"
        ";policy=%s;force=%s;engine=%s;verification=%s;observation=%s"
        ";p0=%s;p0_reason=%s;lifecycle=%s",
        incarnation, candidate->token.generation, event->event_sequence,
        qi_mode_name(candidate->mode_at_decision),
        candidate->enabled_at_decision ? "on" : "off",
        qi_context_name(candidate->context),
        qi_gate_name(decision->eligible),
        qi_gate_name(decision->semantically_safe),
        qi_gate_name(decision->beneficial),
        decision->activation_barrier == QI_V2_ACTIVATION_OPEN
            ? "open" : "closed",
        qi_recommendation_name(decision->recommendation),
        decision->reason_code, decision->rule_version,
        decision->model_version, decision->certificate_version,
        qi_policy_name(decision->policy_intent),
        qi_force_name(decision->force_origin),
        qi_engine_name(decision->observed_engine),
        qi_verification_name(candidate->verification),
        qi_observation_name(candidate->observation),
        qi_p0_state_name(candidate->p0_state),
        qi_p0_reason_name(candidate->p0_reason),
        qi_lifecycle_name(candidate->lifecycle));
    if (written < 0 || (Size) written >= sizeof(qi_snapshot_render_buffer))
        return "v=2;sv=2;s=invalid";
    return qi_snapshot_render_buffer;
}

static const char *
qi_p0_observation_state(const QiV2SnapshotCandidate *candidate)
{
    if (!candidate->p0_observed)
        return "not_observed";
    if (candidate->p0_state != QI_SHADOW_P0_FACTS_BOUNDED)
        return "rejected";
    if (candidate->plan_features.state != QI_PLAN_FEATURE_BOUNDED)
        return "bounded";
    if (candidate->lifecycle != QI_PLAN_LIFECYCLE_FRESH_EXECUTION)
        return "plan_observed";
    if (candidate->p0_decision.semantically_safe == QI_GATE_PASS)
        return "execution_certified";
    return "execution_unproved";
}

static const char *
qi_select_observation_state(const QiV2SnapshotCandidate *candidate)
{
    const QiSelectEvidence *select = &candidate->select;

    if (select->preflight == QI_SELECT_NOT_OBSERVED)
        return "not_observed";
    if (select->preflight != QI_SELECT_PREFLIGHT_PASSED)
        return "rejected";
    if (!select->native_estimate.known)
        return "preflight_candidate";
    if (candidate->lifecycle != QI_PLAN_LIFECYCLE_FRESH_EXECUTION)
        return "native_plan_observed";
    if (select->execution_snapshot && select->origin != QI_SELECT_ORIGIN_UNPROVED)
        return "execution_attributed";
    return "execution_unproved";
}

static const char *
qi_composite_snapshot_show(void)
{
    const QiV2SnapshotEvent *event = NULL;
    const QiV2SnapshotCandidate *candidate = NULL;
    const QiV2Decision *p0;
    const QiSelectEvidence *select;
    char incarnation[QI_SNAPSHOT_INCARNATION_BYTES * 2 + 1] = "";
    bool select_observed;
    int written;

    qi_snapshot_initialize();
    if (!qi_snapshot_authorized())
        return QI_COMPOSITE_SNAPSHOT_PREFIX "s=denied";
    if (qi_snapshot_store.exhausted)
        return QI_COMPOSITE_SNAPSHOT_PREFIX "s=exhausted";
    if (!qi_snapshot_store.available)
        return QI_COMPOSITE_SNAPSHOT_PREFIX "s=unavailable";
    if (qi_snapshot_store.has_event)
    {
        event = &qi_snapshot_store.slots[qi_snapshot_store.active_slot];
        candidate = &event->candidate;
        if (candidate->token.effective_user != GetUserId() ||
            candidate->token.session_user != GetSessionUserId())
            return QI_COMPOSITE_SNAPSHOT_PREFIX "s=withheld";
    }

    qi_snapshot_incarnation_hex(incarnation, sizeof(incarnation));
    if (candidate == NULL ||
        (candidate->mode_at_decision != QI_ROUTING_OFF &&
         candidate->mode_at_decision != QI_ROUTING_SHADOW))
    {
        snprintf(qi_composite_snapshot_buffer, sizeof(qi_composite_snapshot_buffer),
                 QI_COMPOSITE_SNAPSHOT_PREFIX "s=none;cid=%s;g=" UINT64_FORMAT ";e=0",
                 incarnation, qi_snapshot_store.generation);
        return qi_composite_snapshot_buffer;
    }
    if (candidate->decision.policy_intent != QI_POLICY_PASS_THROUGH ||
        candidate->decision.force_origin == QI_FORCE_QI_STACK ||
        candidate->p0_decision.activation_barrier != QI_V2_ACTIVATION_CLOSED)
        return QI_COMPOSITE_SNAPSHOT_PREFIX "s=invalid";

    p0 = &candidate->p0_decision;
    select = &candidate->select;
    select_observed = select->preflight != QI_SELECT_NOT_OBSERVED;
    written = snprintf(qi_composite_snapshot_buffer, sizeof(qi_composite_snapshot_buffer),
        QI_COMPOSITE_SNAPSHOT_PREFIX "s=complete;cid=%s;g=" UINT64_FORMAT
        ";e=" UINT64_FORMAT ";mode=%s;enabled=%s;context=%s"
        ";barrier=closed;policy=pass_through;request_applied=off;force=%s;engine=%s"
        ";verification=%s;observation=%s;lifecycle=%s"
        ";legacy_p0.present=%s;legacy_p0.version=%d;legacy_p0.state=%s"
        ";legacy_p0.facts=%s;legacy_p0.reason=%s;legacy_p0.capability=%s"
        ";legacy_p0.eligible=%s;legacy_p0.safe=%s;legacy_p0.beneficial=%s"
        ";legacy_p0.recommendation=%s;legacy_p0.decision_reason=%d"
        ";legacy_p0.rule=%d;legacy_p0.model=%d;legacy_p0.certificate=%d"
        ";select.present=%s;select.version=%d;select.state=%s;select.preflight=%s"
        ";select.eligible=%s;select.safe=%s;select.beneficial=%s",
        incarnation, candidate->token.generation, event->event_sequence,
        qi_mode_name(candidate->mode_at_decision),
        candidate->enabled_at_decision ? "on" : "off",
        qi_context_name(candidate->context),
        qi_force_name(candidate->decision.force_origin),
        qi_engine_name(candidate->decision.observed_engine),
        qi_verification_name(candidate->verification),
        qi_observation_name(candidate->observation),
        qi_lifecycle_name(candidate->lifecycle),
        candidate->p0_observed ? "on" : "off", candidate->p0_observed ? 1 : 0,
        qi_p0_observation_state(candidate),
        candidate->p0_observed ? qi_p0_state_name(candidate->p0_state) : "not_observed",
        qi_p0_reason_name(candidate->p0_reason),
        qi_shadow_p0_capability_name(candidate->p0_capability),
        qi_gate_name(p0->eligible), qi_gate_name(p0->semantically_safe),
        qi_gate_name(p0->beneficial), qi_recommendation_name(p0->recommendation),
        p0->reason_code, p0->rule_version, p0->model_version, p0->certificate_version,
        select_observed ? "on" : "off", select_observed ? 1 : 0,
        qi_select_observation_state(candidate), qi_select_reason_name(select->preflight),
        qi_gate_name(select->eligible), qi_gate_name(select->safe),
        qi_gate_name(select->beneficial));
    if (written < 0 || (Size) written >= sizeof(qi_composite_snapshot_buffer))
        return QI_COMPOSITE_SNAPSHOT_PREFIX "s=invalid";
    return qi_composite_snapshot_buffer;
}

static const char *
qi_plan_features_show(void)
{
    QiV2SnapshotEvent *event;
    QiV2SnapshotCandidate *candidate;
    QiNativePlanFeatures *features;
    char incarnation[QI_SNAPSHOT_INCARNATION_BYTES * 2 + 1] = "";
    char relpages[32];
    char reltuples[64];
    int written;

    qi_snapshot_initialize();
    if (!qi_snapshot_authorized())
        return "v=1;s=denied";
    if (qi_snapshot_store.exhausted)
        return "v=1;s=exhausted";
    if (!qi_snapshot_store.available)
        return "v=1;s=unavailable";
    qi_snapshot_incarnation_hex(incarnation, sizeof(incarnation));
    if (!qi_snapshot_store.has_event)
    {
        snprintf(qi_plan_feature_render_buffer,
                 sizeof(qi_plan_feature_render_buffer),
                 "v=1;s=none;cid=%s;g=" UINT64_FORMAT ";e=0",
                 incarnation, qi_snapshot_store.generation);
        return qi_plan_feature_render_buffer;
    }

    event = &qi_snapshot_store.slots[qi_snapshot_store.active_slot];
    candidate = &event->candidate;
    if (candidate->token.effective_user != GetUserId() ||
        candidate->token.session_user != GetSessionUserId())
        return "v=1;s=withheld";
    features = &candidate->plan_features;
    if (features->state != QI_PLAN_FEATURE_BOUNDED)
    {
        written = snprintf(qi_plan_feature_render_buffer,
            sizeof(qi_plan_feature_render_buffer),
            "v=1;s=complete;cid=%s;g=" UINT64_FORMAT ";e=" UINT64_FORMAT
            ";state=%s;reason=%s;spine=%s;known=" UINT64_FORMAT
            ";nodes=%u;depth=%u",
            incarnation, candidate->token.generation, event->event_sequence,
            qi_plan_feature_state_name(features->state),
            qi_plan_feature_reason_name(features->reason),
            qi_plan_feature_spine_name(features->spine),
            features->known_fields, features->nodes_seen,
            features->max_depth_seen);
        if (written < 0 ||
            (Size) written >= sizeof(qi_plan_feature_render_buffer))
            return "v=1;s=invalid";
        return qi_plan_feature_render_buffer;
    }
    if ((features->known_fields & QI_PLAN_KNOWN_RELPAGES) != 0)
        snprintf(relpages, sizeof(relpages), "%d", features->relpages);
    else
        strlcpy(relpages, "unknown", sizeof(relpages));
    if ((features->known_fields & QI_PLAN_KNOWN_RELTUPLES) != 0)
        snprintf(reltuples, sizeof(reltuples), "%.17g", features->reltuples);
    else
        strlcpy(reltuples, "unknown", sizeof(reltuples));
    written = snprintf(qi_plan_feature_render_buffer,
        sizeof(qi_plan_feature_render_buffer),
        "v=1;s=complete;cid=%s;g=" UINT64_FORMAT ";e=" UINT64_FORMAT
        ";state=%s;reason=%s;spine=%s;known=" UINT64_FORMAT
        ";relation=%u;agg_startup=%.17g;agg_total=%.17g;agg_rows=%.17g"
        ";agg_width=%d;scan_startup=%.17g;scan_total=%.17g"
        ";scan_rows=%.17g;scan_width=%d"
        ";catalog_relpages=%s;catalog_reltuples=%s"
        ";agg_parallel_safe=%s;scan_parallel_safe=%s;parallel_aware=%s"
        ";parallel_mode_needed=%s;workers=%d;has_limit=%s"
        ";nodes=%u;depth=%u",
        incarnation, candidate->token.generation, event->event_sequence,
        qi_plan_feature_state_name(features->state),
        qi_plan_feature_reason_name(features->reason),
        qi_plan_feature_spine_name(features->spine),
        features->known_fields, features->relation_oid,
        features->aggregate.startup_cost, features->aggregate.total_cost,
        features->aggregate.rows, features->aggregate.width,
        features->scan.startup_cost, features->scan.total_cost,
        features->scan.rows, features->scan.width,
        relpages, reltuples,
        features->aggregate_parallel_safe ? "true" : "false",
        features->scan_parallel_safe ? "true" : "false",
        features->parallel_aware ? "true" : "false",
        features->parallel_mode_needed ? "true" : "false",
        features->workers_planned,
        features->has_limit ? "true" : "false",
        features->nodes_seen, features->max_depth_seen);
    if (written < 0 || (Size) written >= sizeof(qi_plan_feature_render_buffer))
        return "v=1;s=invalid";
    return qi_plan_feature_render_buffer;
}

static const char *
qi_stats_confidence_show(void)
{
    QiV2SnapshotEvent *event;
    QiV2SnapshotCandidate *candidate;
    QiStatsConfidence *confidence;
    char incarnation[QI_SNAPSHOT_INCARNATION_BYTES * 2 + 1] = "";
    char relation[32];
    char relpages[32];
    char reltuples[64];
    char scan_rows[64];
    char scan_width[32];
    char modifications[64];
    char analyze_age[64];
    int written;

    qi_snapshot_initialize();
    if (!qi_snapshot_authorized())
        return "v=1;s=denied";
    if (qi_snapshot_store.exhausted)
        return "v=1;s=exhausted";
    if (!qi_snapshot_store.available)
        return "v=1;s=unavailable";
    qi_snapshot_incarnation_hex(incarnation, sizeof(incarnation));
    if (!qi_snapshot_store.has_event)
    {
        snprintf(qi_stats_confidence_render_buffer,
                 sizeof(qi_stats_confidence_render_buffer),
                 "v=1;s=none;cid=%s;g=" UINT64_FORMAT ";e=0",
                 incarnation, qi_snapshot_store.generation);
        return qi_stats_confidence_render_buffer;
    }

    event = &qi_snapshot_store.slots[qi_snapshot_store.active_slot];
    candidate = &event->candidate;
    if (candidate->token.effective_user != GetUserId() ||
        candidate->token.session_user != GetSessionUserId())
        return "v=1;s=withheld";
    confidence = &candidate->stats_confidence;
    if ((confidence->known_fields & QI_STATS_KNOWN_RELATION) != 0)
        snprintf(relation, sizeof(relation), "%u", confidence->relation_oid);
    else
        strlcpy(relation, "unknown", sizeof(relation));
    if ((confidence->known_fields & QI_STATS_KNOWN_CATALOG_SIZE) != 0)
    {
        snprintf(relpages, sizeof(relpages), "%d", confidence->relpages);
        snprintf(reltuples, sizeof(reltuples), "%.17g",
                 confidence->reltuples);
    }
    else
    {
        strlcpy(relpages, "unknown", sizeof(relpages));
        strlcpy(reltuples, "unknown", sizeof(reltuples));
    }
    if ((confidence->known_fields & QI_STATS_KNOWN_PLAN_ESTIMATE) != 0)
    {
        snprintf(scan_rows, sizeof(scan_rows), "%.17g",
                 confidence->scan_rows);
        snprintf(scan_width, sizeof(scan_width), "%d",
                 confidence->scan_width);
    }
    else
    {
        strlcpy(scan_rows, "unknown", sizeof(scan_rows));
        strlcpy(scan_width, "unknown", sizeof(scan_width));
    }
    if ((confidence->known_fields & QI_STATS_KNOWN_MODIFICATIONS) != 0)
        snprintf(modifications, sizeof(modifications), INT64_FORMAT,
                 confidence->modifications_since_analyze);
    else
        strlcpy(modifications, "unknown", sizeof(modifications));
    if ((confidence->known_fields & QI_STATS_KNOWN_ANALYZE_AGE) != 0)
        snprintf(analyze_age, sizeof(analyze_age), INT64_FORMAT,
                 confidence->analyze_age_ms);
    else
        strlcpy(analyze_age, "unknown", sizeof(analyze_age));
    written = snprintf(qi_stats_confidence_render_buffer,
        sizeof(qi_stats_confidence_render_buffer),
        "v=1;s=complete;cid=%s;g=" UINT64_FORMAT ";e=" UINT64_FORMAT
        ";state=%s;reason=%s;known=" UINT64_FORMAT
        ";relation=%s;source=%s;catalog_relpages=%s"
        ";catalog_reltuples=%s;scan_rows=%s;scan_width=%s"
        ";n_mod_since_analyze=%s;analyze_age_ms=%s",
        incarnation, candidate->token.generation, event->event_sequence,
        qi_stats_confidence_state_name(confidence->state),
        qi_stats_confidence_reason_name(confidence->reason),
        confidence->known_fields, relation,
        qi_stats_analyze_source_name(confidence->analyze_source),
        relpages, reltuples, scan_rows, scan_width,
        modifications, analyze_age);
    if (written < 0 ||
        (Size) written >= sizeof(qi_stats_confidence_render_buffer))
        return "v=1;s=invalid";
    return qi_stats_confidence_render_buffer;
}

static const char *
qi_profile_evidence_show(void)
{
    QiV2SnapshotEvent *event;
    QiV2SnapshotCandidate *candidate;
    QiProfileEvidence *evidence;
    char incarnation[QI_SNAPSHOT_INCARNATION_BYTES * 2 + 1] = "";
    int written;

    qi_snapshot_initialize();
    if (!qi_snapshot_authorized())
        return "v=1;s=denied";
    if (qi_snapshot_store.exhausted)
        return "v=1;s=exhausted";
    if (!qi_snapshot_store.available)
        return "v=1;s=unavailable";
    qi_snapshot_incarnation_hex(incarnation, sizeof(incarnation));
    if (!qi_snapshot_store.has_event)
    {
        snprintf(qi_profile_evidence_render_buffer,
                 sizeof(qi_profile_evidence_render_buffer),
                 "v=1;s=none;cid=%s;g=" UINT64_FORMAT ";e=0",
                 incarnation, qi_snapshot_store.generation);
        return qi_profile_evidence_render_buffer;
    }

    event = &qi_snapshot_store.slots[qi_snapshot_store.active_slot];
    candidate = &event->candidate;
    if (candidate->token.effective_user != GetUserId() ||
        candidate->token.session_user != GetSessionUserId())
        return "v=1;s=withheld";
    evidence = &candidate->profile_evidence;
    written = snprintf(qi_profile_evidence_render_buffer,
        sizeof(qi_profile_evidence_render_buffer),
        "v=1;s=complete;cid=%s;g=" UINT64_FORMAT ";e=" UINT64_FORMAT
        ";state=%s;reason=%s;present=%s;limits_verified=%s"
        ";envelope=%s;generation=" UINT64_FORMAT
        ";install_sequence=" UINT64_FORMAT ";fingerprint=%08x"
        ";expires_at=" UINT64_FORMAT,
        incarnation, candidate->token.generation, event->event_sequence,
        evidence->profile_present ? "present" : "unknown",
        qi_profile_reason_name(evidence->reason),
        evidence->profile_present ? "true" : "false",
        evidence->limits_verified ? "true" : "false",
        evidence->envelope_hypothetical ? "hypothetical" : "invalid",
        evidence->generation, evidence->install_sequence,
        evidence->fingerprint, evidence->expires_at_unix);
    if (written < 0 ||
        (Size) written >= sizeof(qi_profile_evidence_render_buffer))
        return "v=1;s=invalid";
    return qi_profile_evidence_render_buffer;
}

static const char *
qi_benefit_evidence_show(void)
{
    QiV2SnapshotEvent *event;
    QiV2SnapshotCandidate *candidate;
    QiBenefitResult *benefit;
    char incarnation[QI_SNAPSHOT_INCARNATION_BYTES * 2 + 1] = "";
    const char *state;
    int written;

    qi_snapshot_initialize();
    if (!qi_snapshot_authorized())
        return "v=1;s=denied";
    if (qi_snapshot_store.exhausted)
        return "v=1;s=exhausted";
    if (!qi_snapshot_store.available)
        return "v=1;s=unavailable";
    qi_snapshot_incarnation_hex(incarnation, sizeof(incarnation));
    if (!qi_snapshot_store.has_event)
    {
        snprintf(qi_benefit_evidence_render_buffer,
                 sizeof(qi_benefit_evidence_render_buffer),
                 "v=1;s=none;cid=%s;g=" UINT64_FORMAT ";e=0",
                 incarnation, qi_snapshot_store.generation);
        return qi_benefit_evidence_render_buffer;
    }
    event = &qi_snapshot_store.slots[qi_snapshot_store.active_slot];
    candidate = &event->candidate;
    if (candidate->token.effective_user != GetUserId() ||
        candidate->token.session_user != GetSessionUserId())
        return "v=1;s=withheld";
    benefit = &candidate->benefit;
    state = benefit->state == QI_BENEFIT_PASS ? "pass" :
        benefit->state == QI_BENEFIT_VETO ? "veto" :
        benefit->state == QI_BENEFIT_UNKNOWN ? "unknown" : "not_evaluated";
    written = snprintf(qi_benefit_evidence_render_buffer,
        sizeof(qi_benefit_evidence_render_buffer),
        "v=1;s=complete;cid=%s;g=" UINT64_FORMAT ";e=" UINT64_FORMAT
        ";state=%s;reason=%s;postgres_ns_low=" UINT64_FORMAT
        ";duckdb_ns_high=" UINT64_FORMAT ";margin_ns=" UINT64_FORMAT,
        incarnation, candidate->token.generation, event->event_sequence,
        state, qi_benefit_reason_name(benefit->reason),
        benefit->postgres_ns_low, benefit->duckdb_ns_high,
        benefit->absolute_margin_ns);
    if (written < 0 ||
        (Size) written >= sizeof(qi_benefit_evidence_render_buffer))
        return "v=1;s=invalid";
    return qi_benefit_evidence_render_buffer;
}

static const char *
qi_spill_evidence_show(void)
{
    const QiV2SnapshotEvent *event;
    const QiSpillEvidence *spill;
    char incarnation[QI_SNAPSHOT_INCARNATION_BYTES * 2 + 1] = "";
    char threshold[DOUBLE_SHORTEST_DECIMAL_LEN] = "unknown";
    int written;

    qi_snapshot_initialize();
    if (!qi_snapshot_authorized())
        return "v=1;s=denied";
    if (qi_snapshot_store.exhausted)
        return "v=1;s=exhausted";
    if (!qi_snapshot_store.available)
        return "v=1;s=unavailable";
    qi_snapshot_incarnation_hex(incarnation, sizeof(incarnation));
    if (!qi_snapshot_store.has_event)
    {
        snprintf(qi_spill_evidence_render_buffer,
                 sizeof(qi_spill_evidence_render_buffer),
                 "v=1;s=none;cid=%s;g=" UINT64_FORMAT ";e=0",
                 incarnation, qi_snapshot_store.generation);
        return qi_spill_evidence_render_buffer;
    }
    event = &qi_snapshot_store.slots[qi_snapshot_store.active_slot];
    if (event->candidate.token.effective_user != GetUserId() ||
        event->candidate.token.session_user != GetSessionUserId())
        return "v=1;s=withheld";
    spill = &event->candidate.spill;
    if (spill->threshold > 0.0)
        double_to_shortest_decimal_buf(spill->threshold, threshold);
    written = snprintf(qi_spill_evidence_render_buffer,
        sizeof(qi_spill_evidence_render_buffer),
        "v=1;s=complete;cid=%s;g=" UINT64_FORMAT ";e=" UINT64_FORMAT
        ";state=%s;reason=%s;shape=%s;estimated_bytes=" UINT64_FORMAT
        ";unadjusted_bytes=" UINT64_FORMAT
        ";budget_bytes=" UINT64_FORMAT ";threshold=%s",
        incarnation, event->candidate.token.generation, event->event_sequence,
        qi_spill_state_name(spill->state), qi_spill_reason_name(spill->reason),
        qi_spill_shape_name(spill->shape), spill->estimated_bytes,
        spill->unadjusted_bytes, spill->budget_bytes, threshold);
    if (written < 0 || (Size) written >= sizeof(qi_spill_evidence_render_buffer))
        return "v=1;s=invalid";
    return qi_spill_evidence_render_buffer;
}

static const char *
qi_bound_key_show(void)
{
    const QiV2SnapshotCandidate *candidate;

    if (!qi_snapshot_authorized() || !qi_snapshot_store.has_event)
        return "";
    candidate = &qi_snapshot_store.slots[qi_snapshot_store.active_slot].candidate;
    if (candidate->token.effective_user != GetUserId() ||
        candidate->token.session_user != GetSessionUserId())
        return "";
    return candidate->bound_key;
}

static const char *
qi_select_evidence_show(void)
{
    const QiV2SnapshotEvent *event;
    const QiSelectEvidence *select;
    char incarnation[QI_SNAPSHOT_INCARNATION_BYTES * 2 + 1];
    char startup_cost[DOUBLE_SHORTEST_DECIMAL_LEN] = "unknown";
    char total_cost[DOUBLE_SHORTEST_DECIMAL_LEN] = "unknown";
    char rows[DOUBLE_SHORTEST_DECIMAL_LEN] = "unknown";
    char width[16] = "unknown";
    int written;

    qi_snapshot_initialize();
    if (!qi_snapshot_authorized())
        return "v=1;s=denied";
    if (qi_snapshot_store.exhausted)
        return "v=1;s=exhausted";
    if (!qi_snapshot_store.available)
        return "v=1;s=unavailable";
    if (!qi_snapshot_store.has_event)
        return "v=1;s=none";

    event = &qi_snapshot_store.slots[qi_snapshot_store.active_slot];
    if (event->candidate.token.effective_user != GetUserId() ||
        event->candidate.token.session_user != GetSessionUserId())
        return "v=1;s=withheld";
    select = &event->candidate.select;
    if (select->preflight == QI_SELECT_NOT_OBSERVED)
        return "v=1;s=none";

    if (select->native_estimate.known)
    {
        const QiSelectNativeEstimate *estimate = &select->native_estimate;

        double_to_shortest_decimal_buf(estimate->startup_cost, startup_cost);
        double_to_shortest_decimal_buf(estimate->total_cost, total_cost);
        double_to_shortest_decimal_buf(estimate->rows, rows);
        snprintf(width, sizeof(width), "%d", estimate->width);
    }

    qi_snapshot_incarnation_hex(incarnation, sizeof(incarnation));
    written = snprintf(qi_select_evidence_render_buffer,
        sizeof(qi_select_evidence_render_buffer),
        "v=1;s=complete;cid=%s;g=" UINT64_FORMAT ";e=" UINT64_FORMAT
        ";preflight=%s;nodes=%u;depth=%u;relations=%u;literals=%u;binds=%u"
        ";in_block=%s;root=%s;origin=%s;exec_snapshot=%s;exact_plan=%s"
        ";startup_cost=%s;total_cost=%s;rows=%s;width=%s"
        ";type_uses=%u;type_rules=%u;transport_revision=%u",
        incarnation, event->candidate.token.generation, event->event_sequence,
        qi_select_reason_name(select->preflight), select->nodes,
        select->max_depth, select->relations, select->literal_slots,
        select->bound_slots, select->transaction_block ? "on" : "off",
        qi_select_native_root_name(select->native_root),
        qi_select_origin_name(select->origin), select->execution_snapshot ? "on" : "off",
        select->exact_plan ? "on" : "off", startup_cost, total_cost, rows, width,
        select->type_uses, select->supported_type_uses, select->transport_revision);
    if (written < 0 || (Size) written >= sizeof(qi_select_evidence_render_buffer))
        return "v=1;s=invalid";
    return qi_select_evidence_render_buffer;
}

void
qi_snapshot_init_guc(void)
{
    DefineCustomStringVariable("pg_qi.decision_v2",
                               "Reports the private atomic V2 decision record.",
                               NULL, &qi_snapshot_placeholder, "",
                               PGC_INTERNAL,
                               GUC_NO_SHOW_ALL | GUC_NOT_IN_SAMPLE,
                               NULL, NULL, qi_snapshot_show);
    DefineCustomStringVariable("pg_qi.decision_snapshot",
                               "Reports the private atomic routing observation.",
                               NULL, &qi_composite_snapshot_placeholder, "",
                               PGC_INTERNAL, GUC_NO_SHOW_ALL | GUC_NOT_IN_SAMPLE,
                               NULL, NULL, qi_composite_snapshot_show);
    DefineCustomStringVariable("pg_qi.plan_features",
                               "Reports private bounded native plan features.",
                               NULL, &qi_plan_feature_placeholder, "",
                               PGC_INTERNAL,
                               GUC_NO_SHOW_ALL | GUC_NOT_IN_SAMPLE,
                               NULL, NULL, qi_plan_features_show);
    DefineCustomStringVariable("pg_qi.stats_confidence",
                               "Reports private statistics confidence evidence.",
                               NULL, &qi_stats_confidence_placeholder, "",
                               PGC_INTERNAL,
                               GUC_NO_SHOW_ALL | GUC_NOT_IN_SAMPLE,
                               NULL, NULL, qi_stats_confidence_show);
    DefineCustomStringVariable("pg_qi.profile_evidence",
                               "Reports private immutable profile evidence.",
                               NULL, &qi_profile_evidence_placeholder, "",
                               PGC_INTERNAL,
                               GUC_NO_SHOW_ALL | GUC_NOT_IN_SAMPLE,
                               NULL, NULL, qi_profile_evidence_show);
    DefineCustomStringVariable("pg_qi.benefit_evidence",
                               "Reports private conservative benefit evidence.",
                               NULL, &qi_benefit_evidence_placeholder, "",
                               PGC_INTERNAL,
                               GUC_NO_SHOW_ALL | GUC_NOT_IN_SAMPLE,
                               NULL, NULL, qi_benefit_evidence_show);
    DefineCustomStringVariable("pg_qi.spill_evidence",
                               "Reports private DuckDB spill estimates.",
                               NULL, &qi_spill_evidence_placeholder, "",
                               PGC_INTERNAL,
                               GUC_NO_SHOW_ALL | GUC_NOT_IN_SAMPLE,
                               NULL, NULL, qi_spill_evidence_show);
    DefineCustomStringVariable("pg_qi.bound_key",
                               "Reports the qualification key of the last bound routing decision.",
                               NULL, &qi_bound_key_placeholder, "", PGC_INTERNAL,
                               GUC_NO_SHOW_ALL | GUC_NOT_IN_SAMPLE,
                               NULL, NULL, qi_bound_key_show);
    DefineCustomStringVariable("pg_qi.select_evidence",
                               "Reports private preflight and plan facts for SELECT routing.",
                               NULL, &qi_select_evidence_placeholder, "",
                               PGC_INTERNAL, GUC_NO_SHOW_ALL | GUC_NOT_IN_SAMPLE,
                               NULL, NULL, qi_select_evidence_show);
}

QiV2SnapshotToken
qi_snapshot_begin(void)
{
    QiV2SnapshotToken token;

    qi_snapshot_initialize();
    token.generation = qi_snapshot_store.generation;
    token.effective_user = GetUserId();
    token.session_user = GetSessionUserId();
    token.valid = qi_snapshot_store.available && !qi_snapshot_store.exhausted;
    return token;
}

bool
qi_snapshot_prepare(QiV2SnapshotCandidate *candidate,
                    QiV2SnapshotToken token,
                    QiRoutingMode mode_at_decision,
                    bool enabled_at_decision,
                    QiShadowContext context,
                    QiPolicyIntent policy_intent,
                    QiForceOrigin force_origin,
                    QiShadowEngine observed_engine,
                    QiVerification verification,
                    QiShadowObservation observation,
                    QiSemanticFacts semantic,
                    QiNativePlanFeatures plan_features,
                    QiStatsConfidence stats_confidence,
                    QiProfileEvidence profile_evidence,
                    QiBenefitResult benefit,
                    QiSpillEvidence spill,
                    const QiShadowP0Facts *p0,
                    const QiBoundAssessment *bound,
                    const QiSelectEvidence *select)
{
    QiV2Decision decision;
    QiGateState eligible = QI_GATE_NOT_EVALUATED;
    QiGateState safe = qi_semantic_gate_state(&semantic);
    QiGateState beneficial = qi_benefit_gate_state(&benefit);
    QiV2ActivationBarrier barrier = QI_V2_ACTIVATION_CLOSED;

    if (candidate == NULL || !token.valid ||
        mode_at_decision < QI_ROUTING_OFF ||
        mode_at_decision > QI_ROUTING_SHADOW ||
        (bound != NULL && mode_at_decision != QI_ROUTING_BOUND) ||
        (select != NULL && mode_at_decision != QI_ROUTING_SHADOW) ||
        (p0 != NULL && mode_at_decision != QI_ROUTING_SHADOW &&
         mode_at_decision != QI_ROUTING_SHADOW_P0) ||
        context != QI_SHADOW_CONTEXT_PROVEN_CLIENT)
        return false;

    if (bound != NULL)
    {
        eligible = bound->eligible;
        safe = bound->semantically_safe;
        beneficial = bound->beneficial;
        barrier = QI_V2_ACTIVATION_OPEN;
    }
    else if (select != NULL)
    {
        eligible = select->eligible;
        safe = select->safe;
        beneficial = select->beneficial;
    }
    decision = qi_v2_evaluate(eligible, safe, beneficial, barrier,
                              QI_DECISION_V2_RULE_VERSION,
                              QI_DECISION_V2_MODEL_VERSION,
                              QI_DECISION_V2_CERTIFICATE_VERSION);
    decision.policy_intent = policy_intent;
    decision.force_origin = force_origin;
    decision.observed_engine = observed_engine;
    if (!qi_v2_decision_valid(&decision))
        return false;

    MemSet(candidate, 0, sizeof(*candidate));
    candidate->token = token;
    candidate->mode_at_decision = mode_at_decision;
    candidate->enabled_at_decision = enabled_at_decision;
    candidate->context = context;
    candidate->decision = decision;
    candidate->p0_decision = qi_v2_evaluate(
        p0 != NULL ? QI_GATE_UNKNOWN : QI_GATE_NOT_EVALUATED,
        p0 != NULL ? qi_semantic_gate_state(&semantic) : QI_GATE_NOT_EVALUATED,
        p0 != NULL ? qi_benefit_gate_state(&benefit) : QI_GATE_NOT_EVALUATED,
        QI_V2_ACTIVATION_CLOSED, QI_DECISION_V2_RULE_VERSION,
        QI_DECISION_V2_MODEL_VERSION, QI_DECISION_V2_CERTIFICATE_VERSION);
    candidate->verification = verification;
    candidate->observation = observation;
    candidate->p0_observed = p0 != NULL;
    candidate->p0_state = p0 != NULL ? p0->state : QI_SHADOW_P0_FACTS_UNKNOWN;
    candidate->p0_reason = p0 != NULL ? p0->reason : QI_SHADOW_P0_FACTS_NO_QUERY;
    candidate->p0_capability = p0 != NULL ? p0->capability : QI_SHADOW_P0_CAPABILITY_UNKNOWN;
    candidate->semantic = semantic;
    candidate->plan_features = plan_features;
    candidate->stats_confidence = stats_confidence;
    candidate->profile_evidence = profile_evidence;
    candidate->benefit = benefit;
    candidate->spill = spill;
    if (bound != NULL)
        memcpy(candidate->bound_key, bound->key, sizeof(candidate->bound_key));
    if (select != NULL)
        candidate->select = *select;
    candidate->lifecycle = QI_PLAN_LIFECYCLE_UNPROVED;
    candidate->valid = true;
    return true;
}

bool
qi_snapshot_can_certify_count(const QiV2SnapshotCandidate *candidate)
{
    return candidate != NULL && candidate->valid && candidate->enabled_at_decision &&
        (candidate->mode_at_decision == QI_ROUTING_SHADOW ||
         candidate->mode_at_decision == QI_ROUTING_SHADOW_P0) &&
        candidate->p0_observed && candidate->p0_state == QI_SHADOW_P0_FACTS_BOUNDED &&
        candidate->p0_capability == QI_SHADOW_P0_CAPABILITY_COUNT_STAR &&
        candidate->semantic.count_scope &&
        candidate->plan_features.state == QI_PLAN_FEATURE_BOUNDED &&
        candidate->plan_features.spine == QI_PLAN_SPINE_PLAIN_AGG_SEQ_SCAN &&
        !candidate->plan_features.parallel_mode_needed &&
        candidate->decision.policy_intent == QI_POLICY_PASS_THROUGH &&
        candidate->decision.force_origin == QI_FORCE_OFF &&
        candidate->decision.observed_engine != QI_SHADOW_ENGINE_DUCKDB;
}

void
qi_snapshot_confirm_count(QiV2SnapshotCandidate *candidate,
                          const QueryDesc *query_desc)
{
    QiSemanticFacts semantic;
    QiV2Decision decision;
    QiV2Decision *prior;
    const char *active_mode;

    if (!qi_snapshot_can_certify_count(candidate) ||
        candidate->lifecycle != QI_PLAN_LIFECYCLE_FRESH_EXECUTION)
        return;
    active_mode = GetConfigOption("pg_qi.routing_mode", true, false);
    if (active_mode == NULL || strcmp(active_mode, qi_mode_name(candidate->mode_at_decision)) != 0)
        return;

    semantic = candidate->semantic;
    if (!qi_semantic_confirm_count_execution(&semantic, query_desc,
                                              candidate->plan_features.relation_oid) ||
        qi_current_force_origin() != QI_FORCE_OFF)
        return;
    prior = candidate->mode_at_decision == QI_ROUTING_SHADOW
        ? &candidate->p0_decision : &candidate->decision;
    decision = qi_v2_evaluate(prior->eligible, qi_semantic_gate_state(&semantic),
                              prior->beneficial, QI_V2_ACTIVATION_CLOSED,
                              prior->rule_version, prior->model_version,
                              prior->certificate_version);
    decision.policy_intent = prior->policy_intent;
    decision.force_origin = prior->force_origin;
    decision.observed_engine = prior->observed_engine;
    if (qi_v2_decision_valid(&decision))
    {
        candidate->semantic = semantic;
        *prior = decision;
    }
}

bool
qi_snapshot_commit(const QiV2SnapshotCandidate *candidate)
{
    int inactive_slot;
    QiV2SnapshotEvent event;

    if (candidate == NULL || !candidate->valid ||
        candidate->lifecycle != QI_PLAN_LIFECYCLE_FRESH_EXECUTION ||
        !qi_snapshot_store.available || qi_snapshot_store.exhausted ||
        candidate->token.generation != qi_snapshot_store.generation ||
        candidate->token.effective_user != GetUserId() ||
        candidate->token.session_user != GetSessionUserId())
        return false;

    if (qi_snapshot_store.event_sequence == PG_UINT64_MAX)
    {
        qi_snapshot_store.exhausted = true;
        return false;
    }

    event.candidate = *candidate;
    event.event_sequence = qi_snapshot_store.event_sequence + 1;
    inactive_slot = qi_snapshot_store.active_slot == 0 ? 1 : 0;
    qi_snapshot_store.slots[inactive_slot] = event;
    qi_snapshot_store.event_sequence = event.event_sequence;
    qi_snapshot_store.active_slot = inactive_slot;
    qi_snapshot_store.has_event = true;
    return true;
}

bool
qi_snapshot_utility_resets(const Node *utility_stmt)
{
    if (utility_stmt == NULL)
        return false;
    if (IsA(utility_stmt, DiscardStmt))
        return ((const DiscardStmt *) utility_stmt)->target == DISCARD_ALL;
    if (IsA(utility_stmt, VariableSetStmt))
    {
        const VariableSetStmt *set = (const VariableSetStmt *) utility_stmt;

        return set->kind == VAR_RESET_ALL ||
            (set->name != NULL &&
             (pg_strcasecmp(set->name, "role") == 0 ||
              pg_strcasecmp(set->name, "session_authorization") == 0));
    }
    return false;
}

void
qi_snapshot_handle_utility(bool reset)
{
    if (reset)
    {
        qi_lifecycle_reset();
        qi_snapshot_reset_lifetime();
    }
}

#if PG_QI_TESTING
Datum
qi_test_v2_snapshot_contract(PG_FUNCTION_ARGS)
{
    QiV2SnapshotStore saved = qi_snapshot_store;
    QiV2SnapshotToken token;
    QiV2SnapshotCandidate candidate;
    bool first_commit;
    bool unproved_rejected;
    bool sequence_one;
    bool saturation_rejected;
    bool saturation_latched;
    bool reset_changed_generation;
    bool generation_saturation_latched;
    uint64 original_generation;

    MemSet(&qi_snapshot_store, 0, sizeof(qi_snapshot_store));
    token = qi_snapshot_begin();
    original_generation = token.generation;
    first_commit = qi_snapshot_prepare(
        &candidate, token, QI_ROUTING_SHADOW_P0, true,
        QI_SHADOW_CONTEXT_PROVEN_CLIENT, QI_POLICY_PASS_THROUGH,
        QI_FORCE_OFF, QI_SHADOW_ENGINE_UNKNOWN,
        QI_VERIFICATION_UNVERIFIED,
        QI_SHADOW_OBSERVATION_NO_AUTHORITATIVE_MATCH,
        (QiSemanticFacts) {.status = QI_SEMANTIC_UNKNOWN,
                           .profile = QI_SEMANTIC_PROFILE_COUNT_STAR,
                           .blockers = QI_SEMANTIC_BLOCKER_INACTIVE |
                               QI_SEMANTIC_BLOCKER_BUILD_IDENTITY_UNVERIFIED |
                               QI_SEMANTIC_BLOCKER_SNAPSHOT_UNPROVEN},
        qi_plan_features_unknown(QI_PLAN_FEATURE_NOT_OBSERVED),
        qi_stats_confidence_unknown(QI_STATS_NOT_OBSERVED),
        qi_profile_not_observed(),
        (QiBenefitResult) {QI_BENEFIT_NOT_EVALUATED,
                           QI_BENEFIT_NOT_OBSERVED, 0, 0, 0},
        (QiSpillEvidence) {0},
        &(QiShadowP0Facts) {.state = QI_SHADOW_P0_FACTS_BOUNDED,
                           .reason = QI_SHADOW_P0_FACTS_OK,
                           .capability = QI_SHADOW_P0_CAPABILITY_COUNT_STAR},
        NULL, NULL);
    unproved_rejected = !qi_snapshot_commit(&candidate);
    candidate.lifecycle = QI_PLAN_LIFECYCLE_FRESH_EXECUTION;
    first_commit = first_commit && qi_snapshot_commit(&candidate);
    sequence_one = qi_snapshot_store.has_event &&
        qi_snapshot_store.event_sequence == 1;
    qi_snapshot_store.event_sequence = PG_UINT64_MAX;
    saturation_rejected = !qi_snapshot_commit(&candidate);
    saturation_latched = qi_snapshot_store.exhausted &&
        qi_snapshot_store.event_sequence == PG_UINT64_MAX;
    qi_snapshot_reset_lifetime();
    reset_changed_generation = !qi_snapshot_store.has_event &&
        qi_snapshot_store.generation == original_generation + 1 &&
        qi_snapshot_store.exhausted &&
        qi_snapshot_store.event_sequence == PG_UINT64_MAX;
    qi_snapshot_store.exhausted = false;
    qi_snapshot_store.available = true;
    qi_snapshot_store.generation = PG_UINT64_MAX;
    qi_snapshot_reset_lifetime();
    generation_saturation_latched = !qi_snapshot_store.available &&
        qi_snapshot_store.exhausted &&
        qi_snapshot_store.generation == PG_UINT64_MAX;
    qi_snapshot_store = saved;

    PG_RETURN_BOOL(unproved_rejected && first_commit && sequence_one &&
                   saturation_rejected &&
                   saturation_latched && reset_changed_generation &&
                   generation_saturation_latched);
}
#endif
