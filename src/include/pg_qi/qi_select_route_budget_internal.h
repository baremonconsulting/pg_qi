/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef PG_QI_QI_SELECT_ROUTE_BUDGET_INTERNAL_H
#define PG_QI_QI_SELECT_ROUTE_BUDGET_INTERNAL_H

#include "pg_qi/qi_select_route_internal.h"

extern const QiSelectBudgetProvider *qi_select_budget_registration(const QiSelectProvider *provider) QI_SELECT_ROUTE_PRIVATE;
extern const QiSelectBudgetProvider *qi_select_budget_provider(const QiSelectProvider *provider) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_select_budget_start(QiSelectProposal *proposal) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_select_budget_prepare(QiSelectProposal *proposal) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_select_budget_admit(QiSelectProposal *proposal, const QiBenefitWindow *profile,
                                   QiSelectDelivery delivery) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_select_budget_reached(QiSelectProposal *proposal) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_select_budget_poll(void *argument) QI_SELECT_ROUTE_PRIVATE;
extern void qi_select_budget_record_elapsed(QiSelectExecution *execution) QI_SELECT_ROUTE_PRIVATE;

#endif
