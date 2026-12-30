/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#ifndef PG_QI_QI_SELECT_ROUTE_BUDGET_INTERNAL_H
#define PG_QI_QI_SELECT_ROUTE_BUDGET_INTERNAL_H

#include "pg_qi/qi_select_route_internal.h"

/* Work in differences, avoiding addition of two untrusted time bounds. */
static inline bool
qi_select_budget_deadline_limit(uint64 available, uint64 sampling, uint64 reserve,
								uint64 elapsed, uint64 limit, bool require_full,
								uint64 *result)
{
	if (elapsed >= limit || available <= sampling || available - sampling <= reserve)
		return false;
	available -= sampling + reserve;
	if (require_full && limit - elapsed > available)
		return false;
	*result = elapsed + Min(limit - elapsed, available);
	return true;
}

extern const QiSelectBudgetProvider *qi_select_budget_registration(const QiSelectProvider *provider) QI_SELECT_ROUTE_PRIVATE;
extern const QiSelectBudgetProvider *qi_select_budget_provider(const QiSelectProvider *provider) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_select_budget_start(QiSelectProposal *proposal) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_select_budget_prepare(QiSelectProposal *proposal) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_select_budget_proposal_start(QiSelectProposal *proposal) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_select_budget_proposal_elapsed(QiSelectProposal *proposal,
											  uint64 *elapsed) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_select_budget_admit(QiSelectProposal *proposal, const QiBenefitWindow *profile,
								   QiSelectDelivery delivery) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_select_budget_reached(QiSelectProposal *proposal) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_select_budget_poll(void *argument) QI_SELECT_ROUTE_PRIVATE;
extern void qi_select_budget_record_elapsed(QiSelectExecution *execution) QI_SELECT_ROUTE_PRIVATE;

#endif
