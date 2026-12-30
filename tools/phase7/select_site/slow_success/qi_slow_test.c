/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#include "postgres.h"

#include "executor/executor.h"
#include "fmgr.h"
#include "miscadmin.h"
#include "nodes/extensible.h"
#include "portability/instr_time.h"
#include "utils/guc.h"

PG_MODULE_MAGIC;

void		_PG_init(void);

static ExecutorRun_hook_type previous_run;
static int	routed_delay_ms;
static int	native_delay_ms;

static void
delay_run(int milliseconds)
{
	instr_time	started;
	instr_time	elapsed;
	uint64		target = (uint64) milliseconds * 1000;
	uint64		spent;

	INSTR_TIME_SET_CURRENT(started);
	for (;;)
	{
		CHECK_FOR_INTERRUPTS();
		INSTR_TIME_SET_CURRENT(elapsed);
		INSTR_TIME_SUBTRACT(elapsed, started);
		spent = INSTR_TIME_GET_MICROSEC(elapsed);
		if (spent >= target)
			break;
		pg_usleep((long) Min(target - spent, UINT64CONST(20000)));
	}
}

static void
#if PG_VERSION_NUM >= 180000
slow_run(QueryDesc *desc, ScanDirection direction, uint64 count)
#else
slow_run(QueryDesc *desc, ScanDirection direction, uint64 count, bool once)
#endif
{
	const DestReceiver *dest = desc->dest;

	/* pg_qi has already selected and installed the materialized root. */
	if (desc->operation == CMD_SELECT && dest != NULL &&
		(dest->mydest == DestRemote || dest->mydest == DestRemoteExecute) &&
		count == 0 && ScanDirectionIsForward(direction))
	{
		bool		routed = desc->planstate != NULL && IsA(desc->planstate, CustomScanState) &&
			strcmp(((CustomScanState *) desc->planstate)->methods->CustomName, "pg_qi SELECT") == 0;
		int			milliseconds = routed ? routed_delay_ms : native_delay_ms;

		if (milliseconds > 0)
			delay_run(milliseconds);
	}
#if PG_VERSION_NUM >= 180000
	if (previous_run != NULL)
		previous_run(desc, direction, count);
	else
		standard_ExecutorRun(desc, direction, count);
#else
	if (previous_run != NULL)
		previous_run(desc, direction, count, once);
	else
		standard_ExecutorRun(desc, direction, count, once);
#endif
}

void
_PG_init(void)
{
	DefineCustomIntVariable("qi_slow_test.routed_delay_ms", NULL, NULL, &routed_delay_ms,
							0, 0, 15000, PGC_SUSET, 0, NULL, NULL, NULL);
	DefineCustomIntVariable("qi_slow_test.native_delay_ms", NULL, NULL, &native_delay_ms,
							0, 0, 15000, PGC_SUSET, 0, NULL, NULL, NULL);
	previous_run = ExecutorRun_hook;
	ExecutorRun_hook = slow_run;
}
