/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef PG_QI_QI_SELECT_ROUTE_RECEIPT_INTERNAL_H
#define PG_QI_QI_SELECT_ROUTE_RECEIPT_INTERNAL_H

#include "pg_qi/qi_select_route_internal.h"

extern void qi_select_receipt_init(void) QI_SELECT_ROUTE_PRIVATE;
extern void qi_select_route_state(const char *state) QI_SELECT_ROUTE_PRIVATE;
extern void qi_select_note_failure(bool outermost, int sqlstate,
                                   const char *stage, const char *reason,
                                   const char *provider) QI_SELECT_ROUTE_PRIVATE;
extern void qi_select_trace_failure(bool outermost, int sqlstate,
                                    const char *stage, const char *reason,
                                    const char *provider, bool committed) QI_SELECT_ROUTE_PRIVATE;
extern void qi_select_record_failure(bool outermost, int sqlstate,
                                     const char *stage, const char *reason,
                                     const char *provider, bool committed) QI_SELECT_ROUTE_PRIVATE;
extern void qi_select_audit_proposal(const QiSelectExecution *execution) QI_SELECT_ROUTE_PRIVATE;
extern const char *qi_select_refusal_name(QiSelectRefusal refusal) QI_SELECT_ROUTE_PRIVATE;
extern const char *qi_select_site_refusal_name(QiSelectSiteRefusal refusal) QI_SELECT_ROUTE_PRIVATE;
extern void qi_select_report_run(QiSelectExecution *execution) QI_SELECT_ROUTE_PRIVATE;

#endif /* PG_QI_QI_SELECT_ROUTE_RECEIPT_INTERNAL_H */
