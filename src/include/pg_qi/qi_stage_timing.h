/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#ifndef PG_QI_STAGE_TIMING_H
#define PG_QI_STAGE_TIMING_H

#include "postgres.h"

#include "executor/executor.h"
#include "pg_qi/qi_select_route.h"
#include "utils/portal.h"

typedef struct QiStageRun QiStageRun;

#define QI_STAGE_MISSING PG_UINT64_MAX

extern bool qi_stage_measure;
extern QiStageRun *qi_stage_current;

extern void qi_stage_init(void);
extern void qi_stage_reset(void);
extern void qi_stage_clear(void);
extern uint64 qi_stage_clock_ns(void);
#ifdef HAVE_VISIBILITY_ATTRIBUTE
extern bool qi_stage_clock_try_ns(uint64 *stamp) __attribute__((visibility("hidden")));
#else
extern bool qi_stage_clock_try_ns(uint64 *stamp);
#endif
extern void qi_stage_note_plan(PlannedStmt *plan, uint64 started, bool frontend);
extern uint64 qi_stage_take_plan(const PlannedStmt *plan, Portal portal);
extern uint64 qi_stage_generation_id(void);
extern void qi_stage_bind_plan(const QueryDesc *desc, uint64 elapsed_ns, uint64 generation,
							   Oid role, Oid session_role);
extern QiStageRun *qi_stage_begin(QueryDesc *desc);
extern void qi_stage_note_started(const QueryDesc *desc);
extern void qi_stage_note_unrouted(const QueryDesc *desc, const char *reason, const char *engine);
extern void qi_stage_proposal(const QiSelectExecution *execution);
extern void qi_stage_candidate(const QiSelectExecution *execution, const QiSelectCandidate *candidate,
							   const QiBenefitWindow *profile);
extern void qi_stage_attempt_begin(const QueryDesc *desc);
extern void qi_stage_attempt_end(const QueryDesc *desc);
extern void qi_stage_cleanup_begin(const QueryDesc *desc);
extern void qi_stage_cleanup_end(const QueryDesc *desc);
extern void qi_stage_fallback_ready(const QueryDesc *desc, const char *reason);
extern void qi_stage_decision_ready(const QueryDesc *desc);
extern void qi_stage_continuation(const QueryDesc *desc);
extern void qi_stage_receipt(const QiSelectExecution *execution, uint64 sequence,
							 const char *invocation, const char *protocol);
extern void qi_stage_failure(const QueryDesc *desc, const char *reason);
extern void qi_stage_routed(QiStageRun *run);
extern void qi_stage_executor_begin(QiStageRun *run);
extern void qi_stage_executor_end(QiStageRun *run, bool completed);
extern void qi_stage_restore_begin(QiStageRun *run);
extern void qi_stage_unwrap(QiStageRun *run);
extern void qi_stage_finish(QiStageRun *run, int sqlstate);
extern void qi_stage_end(QiStageRun *run);

#endif
