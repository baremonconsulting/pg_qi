/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#ifndef PG_QI_QI_SELECT_ROUTE_DECISION_INTERNAL_H
#define PG_QI_QI_SELECT_ROUTE_DECISION_INTERNAL_H

#include "pg_qi/qi_select_route_internal.h"

extern void qi_select_choose(QiSelectExecution *execution,
                            const QiSelectRequest *request) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_select_same_snapshot(const QiSelectRequest *request) QI_SELECT_ROUTE_PRIVATE;

#endif /* PG_QI_QI_SELECT_ROUTE_DECISION_INTERNAL_H */
