/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef PG_QI_QI_SELECT_ROUTE_SITE_INTERNAL_H
#define PG_QI_QI_SELECT_ROUTE_SITE_INTERNAL_H

#include "pg_qi/qi_select_route_internal.h"

extern void qi_select_site_init(void) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_select_site_builds_named(void) QI_SELECT_ROUTE_PRIVATE;
extern void qi_select_capacity_reset(void) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_select_calibrated_native(const Plan *plan) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_select_calibration_matches(const QiSelectCalibration *site,
                                          const QiSelectProvider *provider) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_select_calibration_current(const QiSelectCalibration *site) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_select_operation_modules_match(const QiSelectCandidate *candidate,
                                              const QiSelectCalibration *site) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_select_measure_workload(QiSelectProposal *proposal,
                                       const QiSelectCandidate *candidate) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_select_recent_capacity_failure(const QiSelectExecution *execution,
                                              const QiSelectCandidate *candidate) QI_SELECT_ROUTE_PRIVATE;
extern void qi_select_note_capacity_failure(const QiSelectExecution *execution) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_select_materialization_has_time(const QiBenefitWindow *profile) QI_SELECT_ROUTE_PRIVATE;

#endif /* PG_QI_QI_SELECT_ROUTE_SITE_INTERNAL_H */
