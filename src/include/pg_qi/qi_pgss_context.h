/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef PG_QI_QI_PGSS_CONTEXT_H
#define PG_QI_QI_PGSS_CONTEXT_H

#include "nodes/value.h"
#include "pg_qi/qi_select_route_internal.h"

extern void qi_pgss_init(void) QI_SELECT_ROUTE_PRIVATE;
extern void qi_pgss_fini(void) QI_SELECT_ROUTE_PRIVATE;
extern QiSelectMonitorProfile qi_pgss_profile(void) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_pgss_provider_matches(const QiSelectProvider *provider) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_pgss_calibration_matches(const QiSelectCalibration *site) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_pgss_plan_matches(QiSelectMonitorProfile profile, const Query *query,
                                 const PlannedStmt *plan) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_pgss_execution_matches(const QiSelectExecution *execution) QI_SELECT_ROUTE_PRIVATE;

static inline bool
qi_pgss_verified(QiSelectMonitorProfile profile)
{
    return profile >= QI_MONITOR_PGSS_TOP_OFF && profile <= QI_MONITOR_PGSS_ALL_ON;
}

/* Ordinary carriers retain their existing private-list representation. */
static inline QiSelectMonitorProfile
qi_pgss_carrier_profile(List *captured)
{
    return list_length(captured) == 4 ? (QiSelectMonitorProfile) intVal(lfourth(captured)) : QI_MONITOR_NONE;
}

#endif
