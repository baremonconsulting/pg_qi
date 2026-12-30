/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#ifndef PG_QI_STAGE_TIMING_H
#define PG_QI_STAGE_TIMING_H

#include "postgres.h"

#include "executor/executor.h"
#include "utils/portal.h"

typedef struct QiStageRun QiStageRun;

extern bool qi_stage_measure;
extern QiStageRun *qi_stage_current;

extern void qi_stage_init(void);
extern void qi_stage_reset(void);
extern uint64 qi_stage_clock_ns(void);
#ifdef HAVE_VISIBILITY_ATTRIBUTE
extern bool qi_stage_clock_try_ns(uint64 *stamp) __attribute__((visibility("hidden")));
#else
extern bool qi_stage_clock_try_ns(uint64 *stamp);
#endif
extern void qi_stage_note_plan(PlannedStmt *plan, uint64 started, bool frontend);
extern uint64 qi_stage_take_plan(const PlannedStmt *plan, Portal portal);
extern void qi_stage_bind_plan(const QueryDesc *desc, uint64 elapsed_ns);
extern QiStageRun *qi_stage_begin(QueryDesc *desc);
extern void qi_stage_routed(QiStageRun *run);
extern void qi_stage_unwrap(QiStageRun *run);
extern void qi_stage_finish(QiStageRun *run, int sqlstate);

#endif
