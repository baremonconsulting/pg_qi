/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef PG_QI_QI_SELECT_ROUTE_INTERNAL_H
#define PG_QI_QI_SELECT_ROUTE_INTERNAL_H

#include "postgres.h"

#include "executor/executor.h"
#include "pg_qi/qi_decision_v2.h"
#include "pg_qi/qi_select_route.h"
#include "portability/instr_time.h"
#include "utils/memutils.h"

/* Private interfaces between routing translation units. */
#ifdef HAVE_VISIBILITY_ATTRIBUTE
#define QI_SELECT_ROUTE_PRIVATE __attribute__((visibility("hidden")))
#else
#define QI_SELECT_ROUTE_PRIVATE
#endif

/* A value snapshot of the exact region observed at the vote. */
typedef struct QiSelectFeedbackKey
{
    const QiSelectProvider *provider;
    const QiSelectCalibration *calibration;
    const QiBenefitWindow *window;
    TimestampTz valid_from;
    TimestampTz expires_at;
    QiBenefitWindow profile;
    uint64 plan_fingerprint;
    uint64 native_structure;
    uint64 provider_structure;
    uint64 runtime_identity;
    uint64 execution_class;
    Oid role;
    Oid session_role;
    uint32 context;
    int isolation_level;
    QiSelectInvocation invocation;
    QiSelectMonitorProfile monitor_profile;
} QiSelectFeedbackKey;

typedef struct QiSelectFeedbackObservation
{
    QiSelectFeedbackKey key;
    uint64 generation;
    unsigned int prior_healthy;
    bool candidate;
    bool active;
    bool probe;
} QiSelectFeedbackObservation;

struct QiSelectExecution
{
    QueryDesc *desc;
    Query *query;
    List *planned_providers;
    List *external_parameters;
    QiSelectExecution *next;
    MemoryContextCallback cleanup;
    Oid startup_role;
    Oid startup_session_role;
    int flags;
    bool planning_with_params;
    QiSelectMonitorProfile monitor_profile;
    bool evaluated;
    bool eligible;
    bool safe;
    bool exhausted;
    bool client_started;
    bool reported;
    bool report_run;
    bool top_level_run;
    bool resumable;
    bool rewindable;
    unsigned int proposals;
    /* Site reservations attempted, whether or not a proposal followed. */
    unsigned int attempts;
    /* The engine that runs the native plan: unknown when a custom scan in it belongs to no registered provider. */
    const char *native_engine;
    QiGateState benefit;
    const char *reason;
    QiSelectInvocation invocation;
    uint32 request_context;
    uint64 plan_fingerprint;
    uint64 native_structure;
    bool workload_measured;
    QiBenefitWorkload workload;
    const char *benefit_evidence;

    /* One preparation budget across all possible providers and calibrations. */
    bool budget_started;
    bool budget_expired;
    bool budget_terminal;
    uint64 budget_started_ns;
    uint64 budget_preparation_ns;
    uint64 budget_limit_ns;
    uint64 budget_reserve_ns;
    uint64 budget_elapsed_ns;

    /* A completed-run feedback veto is distinct from an exhausted budget. */
    bool feedback_veto;
    QiSelectFeedbackObservation feedback;

    const QiSelectProvider *provider;
    const QiSelectCalibration *calibration;
    const void *plan_token;
    QiSelectProviderReceipt receipt;
    QiSelectDelivery delivery;
    uint32 contexts;
    Snapshot snapshot;
    CommandId snapshot_command_id;
    void *lease;
    void *cursor;
    MemoryContext proposal_memory;

    TupleTableSlot *slot;
    MemoryContext row_memory;
    PlanState *native_planstate;
    JunkFilter *native_junk_filter;
};

typedef struct QiSelectProposal
{
    QiSelectExecution *execution;
    const QiSelectRequest *request;
    QiSelectResources grant;
    instr_time started;
    bool voted;
    bool approved;
    bool budget_active;
    bool budget_polled_expired;
} QiSelectProposal;

static inline bool
qi_select_build_named(const char *build)
{
    return build != NULL && build[0] != '\0' && build[strspn(build, "0")] != '\0';
}

#endif /* PG_QI_QI_SELECT_ROUTE_INTERNAL_H */
