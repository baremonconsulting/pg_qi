/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#ifndef PG_QI_QI_SELECT_ROUTE_FEEDBACK_INTERNAL_H
#define PG_QI_QI_SELECT_ROUTE_FEEDBACK_INTERNAL_H

#include "pg_qi/qi_select_route_internal.h"

extern const char *qi_select_feedback_check(QiSelectExecution *execution,
                                         const QiSelectRequest *request,
                                         const QiSelectCandidate *candidate,
                                         const QiBenefitWindow *profile) QI_SELECT_ROUTE_PRIVATE;
extern const char *qi_select_feedback_admitted(QiSelectExecution *execution) QI_SELECT_ROUTE_PRIVATE;
extern void qi_select_feedback_finish(QiSelectExecution *execution,
                                       bool complete) QI_SELECT_ROUTE_PRIVATE;
extern void qi_select_feedback_reset(void) QI_SELECT_ROUTE_PRIVATE;

#endif /* PG_QI_QI_SELECT_ROUTE_FEEDBACK_INTERNAL_H */
