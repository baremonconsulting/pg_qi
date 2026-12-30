/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#ifndef PG_QI_QI_SELECT_ROUTE_H
#define PG_QI_QI_SELECT_ROUTE_H

#include "postgres.h"

#include "pg_qi/qi_benefit_model.h"
#include "pg_qi/qi_select_provider.h"
#include "utils/portal.h"

#define QI_SELECT_CALIBRATIONS_SLOT "pg_qi.select_calibrations.8"
#define QI_SELECT_CALIBRATION_VERSION 11U

/* A monitored calibration is bound to one exact pg_stat_statements profile. */
typedef enum QiSelectMonitorProfile
{
    QI_MONITOR_NONE,
    QI_MONITOR_UNSUPPORTED,
    QI_MONITOR_PGSS_TOP_OFF,
    QI_MONITOR_PGSS_TOP_ON,
    QI_MONITOR_PGSS_ALL_OFF,
    QI_MONITOR_PGSS_ALL_ON
} QiSelectMonitorProfile;

typedef struct QiSelectRuntimeMeasurements
{
    uint32 cache_resident_ppm;
    uint32 concurrent_queries;
    /* Independent evidence that this calibration's data and statistics still apply. */
    bool stats_confident;
    /* Site digest of the effective configuration and sampled data context. */
    uint64 runtime_identity;
} QiSelectRuntimeMeasurements;

/* Why a site declined to reserve capacity for a request. */
typedef enum QiSelectSiteRefusal
{
    /* No capacity lease is free now. */
    QI_SELECT_SITE_CAPACITY = 0,
    /* The request is outside the configuration the site was calibrated for. */
    QI_SELECT_SITE_SCOPE,
    /* The site cannot measure the storage or cache state of a relation. */
    QI_SELECT_SITE_STORAGE,
} QiSelectSiteRefusal;

/*
 * Site modules register immutable evidence for a deployed build. Reserve
 * samples runtime conditions and obtains capacity before provider planning.
 * Observe supplies locally measured conditions for the candidate workload,
 * including independently established applicability of the planner statistics
 * to the calibrated data. A cached or freshly fetched cumulative modification
 * count, including zero, is not such evidence. Unknown applicability is false.
 * The router adds
 * elapsed proposal time and the observed runtime axes after observe
 * returns. Observe runs in a provider callback and release can run during
 * error cleanup. Neither callback can use SQL or throw. A failed reserve
 * returns NULL and sets its refusal.
 */
typedef struct QiSelectCalibration
{
    unsigned int version;
    unsigned int size;
    /* Keep the registry prefix fixed across versions of this slot. */
    const struct QiSelectCalibration *next_calibration;
    unsigned int postgres_version;
    unsigned int provider_abi_version;
    TimestampTz valid_from;
    TimestampTz expires_at;
    const char *postgres_build;
    const char *pg_qi_build;
    const char *provider_name;
    const char *provider_build;
    const char *engine_build;
    const char *attestation;
    const QiSelectOperationIdentity *operation_modules;
    unsigned int operation_module_count;
    void *(*reserve)(const QiSelectRequest *request, QiSelectResources *grant,
                     QiSelectSiteRefusal *refusal);
    bool (*observe)(void *lease, const QiSelectCandidate *candidate,
                    const QiBenefitWorkload *workload,
                    QiSelectRuntimeMeasurements *measurements);
    const QiBenefitWindow *windows;
    unsigned int window_count;
    void (*release)(void *lease);
    const char *pgss_build;
    QiSelectMonitorProfile monitor_profile;
} QiSelectCalibration;

typedef struct QiSelectExecution QiSelectExecution;

extern bool qi_select_route_enabled(void);
extern void qi_select_route_init(planner_hook_type downstream);
extern List *qi_select_route_capture(Query *parse, bool planning_with_params, bool nested);
extern void qi_select_route_attach(List *captured, PlannedStmt *native);
/* The engine of a provider whose own planner integration already runs the plan, or NULL. */
extern const char *qi_select_route_planned_engine(const PlannedStmt *planned);
/*
 * Planning while a provider's own engine runs a plan is that provider's work,
 * such as the PostgreSQL scans of its engine, so it captures no carrier.
 */
extern bool qi_select_route_engine_enter(const QueryDesc *desc);
extern void qi_select_route_engine_leave(void);
extern bool qi_select_route_inside_engine(void);
extern List *qi_select_route_start(QueryDesc *desc);
extern void qi_select_route_release_native(QueryDesc *desc);
extern void qi_select_route_started(QueryDesc *desc, List *captured, bool outermost, int flags);
extern void qi_select_route_start_failed(QueryDesc *desc, bool outermost, int sqlstate);
extern QiSelectExecution *qi_select_route_active(void);
extern uint64 qi_select_route_receipt_sequence(void);
extern bool qi_select_route_client_started(const QueryDesc *desc);
extern void qi_select_route_run(QueryDesc *desc, ScanDirection direction, uint64 count,
                                bool outermost, NodeTag utility, Portal output_portal);
extern void qi_select_route_restore(QueryDesc *desc, QiSelectExecution *previous, bool outermost, int failure_sqlstate);
extern void qi_select_route_end(QueryDesc *desc);
extern void qi_select_route_reset(void);

#endif
