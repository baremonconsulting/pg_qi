/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#include "postgres.h"

#include <limits.h>

#include "pg_qi/qi_decision.h"
#include "utils/guc.h"

enum
{
    QI_CLASSIFIER_REASON_CANDIDATE = 0,
    QI_CLASSIFIER_REASON_UNSUPPORTED_EXPRESSION
};

static int qi_shadow_contract_version = 1;
static int qi_shadow_decision_id = 0;
static int qi_shadow_policy_intent = QI_POLICY_PASS_THROUGH;
static int qi_shadow_reason = QI_SHADOW_NO_COMPLETED_PLAN;
static int qi_shadow_force_origin = QI_FORCE_OFF;
static int qi_shadow_observed_engine = QI_SHADOW_ENGINE_UNKNOWN;
static int qi_shadow_verification = 0;
static int qi_shadow_context = QI_SHADOW_CONTEXT_UNPROVED_OUTERMOST;
static int qi_shadow_classifier_status = QI_SHADOW_CLASSIFIER_NOT_EVALUATED;
static int qi_shadow_classifier_reason = QI_CLASSIFIER_REASON_CANDIDATE;
static int qi_shadow_observation = QI_SHADOW_OBSERVATION_NONE;
static bool qi_shadow_request_applied = false;

static const struct config_enum_entry qi_policy_intent_options[] = {
    {"pass_through", QI_POLICY_PASS_THROUGH, false},
    {NULL, 0, false}
};

static const struct config_enum_entry qi_shadow_reason_options[] = {
    {"no_completed_plan", QI_SHADOW_NO_COMPLETED_PLAN, false},
    {"control_disabled", QI_SHADOW_CONTROL_DISABLED, false},
    {"context_nested", QI_SHADOW_CONTEXT_NESTED_REASON, false},
    {"force_external", QI_SHADOW_FORCE_EXTERNAL, false},
    {"classifier_rejected", QI_SHADOW_CLASSIFIER_REJECTED_REASON, false},
    {"context_unproved", QI_SHADOW_CONTEXT_UNPROVED_REASON, false},
    {"decision_only", QI_SHADOW_DECISION_ONLY, false},
    {NULL, 0, false}
};

static const struct config_enum_entry qi_force_origin_options[] = {
    {"off", QI_FORCE_OFF, false},
    {"external", QI_FORCE_EXTERNAL, false},
    {NULL, 0, false}
};

static const struct config_enum_entry qi_engine_options[] = {
    {"unknown", QI_SHADOW_ENGINE_UNKNOWN, false},
    {"duckdb", QI_SHADOW_ENGINE_DUCKDB, false},
    {NULL, 0, false}
};

static const struct config_enum_entry qi_verification_options[] = {
    {"unverified", QI_VERIFICATION_UNVERIFIED, false},
    {"verified", QI_VERIFICATION_VERIFIED, false},
    {NULL, 0, false}
};

static const struct config_enum_entry qi_context_options[] = {
    {"unproved_outermost", QI_SHADOW_CONTEXT_UNPROVED_OUTERMOST, false},
    {"nested", QI_SHADOW_CONTEXT_NESTED, false},
    {"proven_client", QI_SHADOW_CONTEXT_PROVEN_CLIENT, false},
    {NULL, 0, false}
};

static const struct config_enum_entry qi_classifier_status_options[] = {
    {"not_evaluated", QI_SHADOW_CLASSIFIER_NOT_EVALUATED, false},
    {"candidate", QI_SHADOW_CLASSIFIER_CANDIDATE, false},
    {"rejected", QI_SHADOW_CLASSIFIER_REJECTED, false},
    {NULL, 0, false}
};

static const struct config_enum_entry qi_classifier_reason_options[] = {
    {"candidate", QI_CLASSIFIER_REASON_CANDIDATE, false},
    {"unsupported_expression", QI_CLASSIFIER_REASON_UNSUPPORTED_EXPRESSION, false},
    {NULL, 0, false}
};

static const struct config_enum_entry qi_observation_options[] = {
    {"none", QI_SHADOW_OBSERVATION_NONE, false},
    {"no_authoritative_match",
     QI_SHADOW_OBSERVATION_NO_AUTHORITATIVE_MATCH, false},
    {"duckdb_scan_at_downstream_boundary",
     QI_SHADOW_OBSERVATION_DUCKDB_SCAN_AT_DOWNSTREAM_BOUNDARY, false},
    {NULL, 0, false}
};

void
qi_shadow_init_gucs(void)
{
    DefineCustomIntVariable("pg_qi.shadow_contract_version", NULL, NULL,
                            &qi_shadow_contract_version, 1, 1, 1,
                            PGC_INTERNAL, 0, NULL, NULL, NULL);
    DefineCustomIntVariable("pg_qi.shadow_decision_id", NULL, NULL,
                            &qi_shadow_decision_id, 0, 0, INT_MAX,
                            PGC_INTERNAL, 0, NULL, NULL, NULL);
    DefineCustomEnumVariable("pg_qi.shadow_policy_intent", NULL, NULL,
                             &qi_shadow_policy_intent, QI_POLICY_PASS_THROUGH,
                             qi_policy_intent_options, PGC_INTERNAL, 0,
                             NULL, NULL, NULL);
    DefineCustomEnumVariable("pg_qi.shadow_reason", NULL, NULL,
                             &qi_shadow_reason, QI_SHADOW_NO_COMPLETED_PLAN,
                             qi_shadow_reason_options, PGC_INTERNAL, 0,
                             NULL, NULL, NULL);
    DefineCustomEnumVariable("pg_qi.shadow_force_origin", NULL, NULL,
                             &qi_shadow_force_origin, QI_FORCE_OFF,
                             qi_force_origin_options, PGC_INTERNAL, 0,
                             NULL, NULL, NULL);
    DefineCustomEnumVariable("pg_qi.shadow_observed_engine", NULL, NULL,
                             &qi_shadow_observed_engine,
                             QI_SHADOW_ENGINE_UNKNOWN, qi_engine_options,
                             PGC_INTERNAL, 0, NULL, NULL, NULL);
    DefineCustomEnumVariable("pg_qi.shadow_verification", NULL, NULL,
                             &qi_shadow_verification, 0,
                             qi_verification_options, PGC_INTERNAL, 0,
                             NULL, NULL, NULL);
    DefineCustomEnumVariable("pg_qi.shadow_context", NULL, NULL,
                             &qi_shadow_context,
                             QI_SHADOW_CONTEXT_UNPROVED_OUTERMOST,
                             qi_context_options, PGC_INTERNAL, 0,
                             NULL, NULL, NULL);
    DefineCustomEnumVariable("pg_qi.shadow_classifier_status", NULL, NULL,
                             &qi_shadow_classifier_status,
                             QI_SHADOW_CLASSIFIER_NOT_EVALUATED,
                             qi_classifier_status_options, PGC_INTERNAL, 0,
                             NULL, NULL, NULL);
    DefineCustomEnumVariable("pg_qi.shadow_classifier_reason", NULL, NULL,
                             &qi_shadow_classifier_reason,
                             QI_CLASSIFIER_REASON_CANDIDATE,
                             qi_classifier_reason_options, PGC_INTERNAL, 0,
                             NULL, NULL, NULL);
    DefineCustomEnumVariable("pg_qi.shadow_observation", NULL, NULL,
                             &qi_shadow_observation,
                             QI_SHADOW_OBSERVATION_NONE,
                             qi_observation_options, PGC_INTERNAL, 0,
                             NULL, NULL, NULL);
    DefineCustomBoolVariable("pg_qi.shadow_request_applied", NULL, NULL,
                             &qi_shadow_request_applied, false,
                             PGC_INTERNAL, 0, NULL, NULL, NULL);
}

void
qi_shadow_publish(QiShadowContext context, QiForceOrigin force_origin,
                  QiShadowClassifierStatus classifier_status,
                  QiShadowReason reason,
                  QiShadowEngine observed_engine,
                  QiVerification verification,
                  QiShadowObservation observation)
{
    if (qi_shadow_decision_id < INT_MAX)
        qi_shadow_decision_id++;
    qi_shadow_reason = reason;
    qi_shadow_force_origin = force_origin;
    qi_shadow_observed_engine = observed_engine;
    qi_shadow_verification = verification;
    qi_shadow_context = context;
    qi_shadow_classifier_status = classifier_status;
    qi_shadow_classifier_reason = classifier_status == QI_SHADOW_CLASSIFIER_REJECTED
        ? QI_CLASSIFIER_REASON_UNSUPPORTED_EXPRESSION : QI_CLASSIFIER_REASON_CANDIDATE;
    qi_shadow_observation = observation;
}
