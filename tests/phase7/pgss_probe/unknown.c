/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 *
 * A transparent, unregistered query hook used only in the compatibility lab.
 */
#include "postgres.h"

#include "executor/executor.h"
#include "fmgr.h"
#include "optimizer/planner.h"

PG_MODULE_MAGIC;
void		_PG_init(void);

static planner_hook_type previous_planner;
static ExecutorRun_hook_type previous_run;

static PlannedStmt *
unknown_planner(Query *parse, const char *query_string, int cursor_options, ParamListInfo params)
{
	if (previous_planner != NULL)
		return previous_planner(parse, query_string, cursor_options, params);
	return standard_planner(parse, query_string, cursor_options, params);
}

static void
unknown_run(QueryDesc *desc, ScanDirection direction, uint64 count)
{
	if (previous_run != NULL)
		previous_run(desc, direction, count);
	else
		standard_ExecutorRun(desc, direction, count);
}

void
_PG_init(void)
{
	previous_planner = planner_hook;
	planner_hook = unknown_planner;
	previous_run = ExecutorRun_hook;
	ExecutorRun_hook = unknown_run;
}
