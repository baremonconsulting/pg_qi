/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#ifndef PG_QI_QI_SELECT_ROUTE_PROVIDER_INTERNAL_H
#define PG_QI_QI_SELECT_ROUTE_PROVIDER_INTERNAL_H

#include "pg_qi/qi_select_route_internal.h"

/* One backend-wide recursion guard, shared by routing and provider callbacks. */
extern unsigned int qi_select_provider_depth QI_SELECT_ROUTE_PRIVATE;
extern void qi_select_provider_init(planner_hook_type downstream) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_select_provider_current(const QiSelectProvider *provider) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_select_planner_attested(const QiSelectExecution *execution,
                                      const QiSelectProvider *provider) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_select_accepts_native_plan(bool *any_current) QI_SELECT_ROUTE_PRIVATE;
extern const char *qi_select_native_engine(PlanState *planstate) QI_SELECT_ROUTE_PRIVATE;
extern const char *qi_select_downstream_engine(PlanState *planstate) QI_SELECT_ROUTE_PRIVATE;
extern void qi_select_release(QiSelectExecution *execution) QI_SELECT_ROUTE_PRIVATE;
extern void qi_select_serial_native(QueryDesc *desc) QI_SELECT_ROUTE_PRIVATE;
extern void qi_select_install_state(QiSelectExecution *execution) QI_SELECT_ROUTE_PRIVATE;
extern void qi_select_resume(QiSelectExecution *execution,
                             const QiSelectRequest *request) QI_SELECT_ROUTE_PRIVATE;

#endif /* PG_QI_QI_SELECT_ROUTE_PROVIDER_INTERNAL_H */
