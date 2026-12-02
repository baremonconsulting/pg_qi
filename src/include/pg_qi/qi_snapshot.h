/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef PG_QI_QI_SNAPSHOT_H
#define PG_QI_QI_SNAPSHOT_H

#include "postgres.h"

#include "nodes/nodes.h"
#include "pg_qi/qi_benefit.h"
#include "pg_qi/qi_bound.h"
#include "pg_qi/qi_decision_v2.h"
#include "pg_qi/qi_plan_features.h"
#include "pg_qi/qi_profile.h"
#include "pg_qi/qi_select.h"
#include "pg_qi/qi_semantic.h"
#include "pg_qi/qi_shadow_p0.h"
#include "pg_qi/qi_stats_confidence.h"

#define QI_SNAPSHOT_ENVELOPE_VERSION 1
#define QI_SNAPSHOT_DIAGNOSTIC_ROLE "pgqi_diagnostic"

typedef enum QiRoutingMode
{
    QI_ROUTING_OFF = 0,
    QI_ROUTING_ALLOWLIST,
    QI_ROUTING_SHADOW_P0,
    QI_ROUTING_BOUND,
    QI_ROUTING_SHADOW,
    QI_ROUTING_QUALIFIED
} QiRoutingMode;

typedef enum QiPlanLifecycle
{
    QI_PLAN_LIFECYCLE_UNPROVED = 0,
    QI_PLAN_LIFECYCLE_FRESH_EXECUTION
} QiPlanLifecycle;

typedef struct QiV2SnapshotToken
{
    uint64 generation;
    Oid effective_user;
    Oid session_user;
    bool valid;
} QiV2SnapshotToken;

typedef struct QiV2SnapshotCandidate
{
    QiV2SnapshotToken token;
    QiRoutingMode mode_at_decision;
    bool enabled_at_decision;
    QiShadowContext context;
    QiV2Decision decision;
    QiV2Decision p0_decision;
    QiVerification verification;
    QiShadowObservation observation;
    QiShadowP0FactsState p0_state;
    QiShadowP0FactsReason p0_reason;
    QiShadowP0Capability p0_capability;
    bool p0_observed;
    QiSemanticFacts semantic;
    QiNativePlanFeatures plan_features;
    QiStatsConfidence stats_confidence;
    QiProfileEvidence profile_evidence;
    QiBenefitResult benefit;
    QiSpillEvidence spill;
    QiSelectEvidence select;
    char bound_key[QI_BOUND_KEY_LENGTH + 1];
    QiPlanLifecycle lifecycle;
    bool valid;
} QiV2SnapshotCandidate;

extern void qi_snapshot_init_guc(void);
extern QiV2SnapshotToken qi_snapshot_begin(void);
extern bool qi_snapshot_prepare(QiV2SnapshotCandidate *candidate,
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
                                const QiSelectEvidence *select);
extern bool qi_snapshot_commit(const QiV2SnapshotCandidate *candidate);
extern bool qi_snapshot_can_certify_count(const QiV2SnapshotCandidate *candidate);
extern void qi_snapshot_confirm_count(QiV2SnapshotCandidate *candidate,
                                      const QueryDesc *query_desc);
extern bool qi_snapshot_utility_resets(const Node *utility_stmt);
extern void qi_snapshot_handle_utility(bool reset);

#if PG_QI_TESTING
extern PGDLLEXPORT Datum qi_test_v2_snapshot_contract(PG_FUNCTION_ARGS);
#endif

#endif /* PG_QI_QI_SNAPSHOT_H */
