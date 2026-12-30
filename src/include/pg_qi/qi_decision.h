/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#ifndef PG_QI_QI_DECISION_H
#define PG_QI_QI_DECISION_H

#include "postgres.h"
#include "pg_qi/qi_delegation.h"

typedef enum QiShadowContext
{
    QI_SHADOW_CONTEXT_UNPROVED_OUTERMOST = 0,
    QI_SHADOW_CONTEXT_NESTED,
    QI_SHADOW_CONTEXT_PROVEN_CLIENT
} QiShadowContext;

typedef enum QiPolicyIntent
{
    QI_POLICY_PASS_THROUGH = 0,
    QI_POLICY_REQUEST_DELEGATION
} QiPolicyIntent;

typedef enum QiShadowClassifierStatus
{
    QI_SHADOW_CLASSIFIER_NOT_EVALUATED = 0,
    QI_SHADOW_CLASSIFIER_CANDIDATE,
    QI_SHADOW_CLASSIFIER_REJECTED
} QiShadowClassifierStatus;

typedef enum QiShadowReason
{
    QI_SHADOW_NO_COMPLETED_PLAN = 0,
    QI_SHADOW_CONTROL_DISABLED,
    QI_SHADOW_CONTEXT_NESTED_REASON,
    QI_SHADOW_FORCE_EXTERNAL,
    QI_SHADOW_CLASSIFIER_REJECTED_REASON,
    QI_SHADOW_CONTEXT_UNPROVED_REASON,
    QI_SHADOW_DECISION_ONLY
} QiShadowReason;

typedef enum QiShadowEngine
{
    QI_SHADOW_ENGINE_UNKNOWN = 0,
    QI_SHADOW_ENGINE_DUCKDB
} QiShadowEngine;

typedef enum QiVerification
{
    QI_VERIFICATION_UNVERIFIED = 0,
    QI_VERIFICATION_VERIFIED
} QiVerification;

typedef enum QiShadowObservation
{
    QI_SHADOW_OBSERVATION_NONE = 0,
    QI_SHADOW_OBSERVATION_NO_AUTHORITATIVE_MATCH,
    QI_SHADOW_OBSERVATION_DUCKDB_SCAN_AT_DOWNSTREAM_BOUNDARY
} QiShadowObservation;

extern void qi_shadow_init_gucs(void);
extern void qi_shadow_publish(QiShadowContext context,
                              QiForceOrigin force_origin,
                              QiShadowClassifierStatus classifier_status,
                              QiShadowReason reason,
                              QiShadowEngine observed_engine,
                              QiVerification verification,
                              QiShadowObservation observation);

#endif /* PG_QI_QI_DECISION_H */
