/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#include "postgres.h"

#include <time.h>

#include "fmgr.h"
#include "portability/instr_time.h"
#include "tcop/tcopprot.h"
#include "utils/guc.h"
#include "utils/memutils.h"

#include "pg_qi/qi_select_route.h"
#include "pg_qi/qi_stage_timing.h"

#if defined(PG_INSTR_SYSTEM_CLOCK)
#define QI_STAGE_SYSTEM_CLOCK PG_INSTR_SYSTEM_CLOCK
#elif defined(PG_INSTR_CLOCK)
#define QI_STAGE_SYSTEM_CLOCK PG_INSTR_CLOCK
#endif

typedef struct QiStagePlan
{
    MemoryContextCallback cleanup;
    const PlannedStmt *plan;
    const char *bind_portal_name;
    uint64 elapsed_ns;
} QiStagePlan;

typedef struct QiStageBound
{
    MemoryContextCallback cleanup;
    const QueryDesc *desc;
    uint64 plan_ns;
    struct QiStageBound *next;
} QiStageBound;

struct QiStageRun
{
    DestReceiver wrapper;
    QueryDesc *desc;
    DestReceiver *original;
    uint64 run_id;
    uint64 receipt_before;
    uint64 started_ns;
    uint64 plan_ns;
    uint64 qualification_ns;
    uint64 route_ns;
    uint64 first_row_ns;
    uint64 delivery_ns;
    uint64 provider[QI_SELECT_STAGE_COUNT];
    bool wrapped;
    bool routed;
};

bool qi_stage_measure = false;
QiStageRun *qi_stage_current;

static QiStagePlan *qi_stage_pending;
static QiStageBound *qi_stage_bound;
static uint64 qi_stage_next_run;
static char qi_stage_last[450] = "none";
static char qi_stage_budget_last[256] = "none";
static char *qi_stage_placeholder;
static char *qi_stage_budget_placeholder;
static void **qi_stage_slot;

uint64
qi_stage_clock_ns(void)
{
    instr_time now;

    INSTR_TIME_SET_CURRENT(now);
    return (uint64) INSTR_TIME_GET_NANOSEC(now);
}

/*
 * Use PostgreSQL's POSIX system-clock source, even when instrumentation can
 * select TSC (PostgreSQL 19). Check the monotonic read and conversion.
 */
bool
qi_stage_clock_try_ns(uint64 *stamp)
{
#if defined(QI_STAGE_SYSTEM_CLOCK) && defined(CLOCK_MONOTONIC)
	struct timespec now;
	uint64		seconds;
	uint64		nanos;

	*stamp = 0;
	if (QI_STAGE_SYSTEM_CLOCK != CLOCK_MONOTONIC
#ifdef CLOCK_MONOTONIC_RAW
		&& QI_STAGE_SYSTEM_CLOCK != CLOCK_MONOTONIC_RAW
#endif
		)
		return false;
	if (clock_gettime(QI_STAGE_SYSTEM_CLOCK, &now) != 0 || now.tv_sec < 0 ||
		now.tv_nsec < 0 || now.tv_nsec >= 1000000000L)
		return false;
	seconds = (uint64) now.tv_sec;
	nanos = (uint64) now.tv_nsec;
	if (seconds > (PG_INT64_MAX - nanos) / UINT64CONST(1000000000))
		return false;
	*stamp = seconds * UINT64CONST(1000000000) + nanos;
	return *stamp != 0;
#else
	*stamp = 0;
	return false;
#endif
}

void
qi_stage_reset(void)
{
    qi_stage_pending = NULL;
    strlcpy(qi_stage_last, "none", sizeof(qi_stage_last));
    strlcpy(qi_stage_budget_last, "none", sizeof(qi_stage_budget_last));
}

static void
qi_stage_observe(QiSelectStage stage, uint64 elapsed_ns)
{
    if (qi_stage_current != NULL && (unsigned int) stage < QI_SELECT_STAGE_COUNT)
        qi_stage_current->provider[stage] += elapsed_ns;
}

static void
qi_stage_assign(bool value, void *extra)
{
    static const QiSelectStageHooks hooks = {qi_stage_clock_ns, qi_stage_observe};

    *qi_stage_slot = value ? (void *) &hooks : NULL;
    if (!value)
        qi_stage_reset();
}

static const char *
qi_stage_show(void)
{
    return qi_stage_last;
}

static const char *
qi_stage_budget_show(void)
{
    return qi_stage_budget_last;
}

void
qi_stage_init(void)
{
    qi_stage_slot = find_rendezvous_variable(QI_SELECT_STAGE_RENDEZVOUS);
    DefineCustomBoolVariable("pg_qi.measure_select_stages",
                             "Measures the stages of a client SELECT in this backend.",
                             NULL, &qi_stage_measure, false, PGC_SUSET, 0,
                             NULL, qi_stage_assign, NULL);
    DefineCustomStringVariable("pg_qi.select_stage_timings",
                               "Reports the last measured SELECT execution in this backend.",
                               NULL, &qi_stage_placeholder, "none", PGC_INTERNAL,
                               GUC_NOT_IN_SAMPLE | GUC_NO_SHOW_ALL | GUC_SUPERUSER_ONLY,
                               NULL, NULL, qi_stage_show);
    DefineCustomStringVariable("pg_qi.select_budget_timings",
                               "Reports the measured routing and subsequent execution durations.",
                               NULL, &qi_stage_budget_placeholder, "none", PGC_INTERNAL,
                               GUC_NOT_IN_SAMPLE | GUC_NO_SHOW_ALL | GUC_SUPERUSER_ONLY,
                               NULL, NULL, qi_stage_budget_show);
}

static void
qi_stage_forget_plan(void *arg)
{
    if (qi_stage_pending == arg)
        qi_stage_pending = NULL;
}

void
qi_stage_note_plan(PlannedStmt *plan, uint64 started, bool frontend)
{
    const ErrorContextCallback *frame = error_context_stack;
    MemoryContext memory = GetMemoryChunkContext(plan);
    QiStagePlan *sample = MemoryContextAlloc(memory, sizeof(*sample));

    sample->plan = plan;
    sample->bind_portal_name = frontend && frame != NULL && frame->previous == NULL &&
        frame->callback == ParamsErrorCallback && frame->arg != NULL
        ? ((const ParamsErrorCbData *) frame->arg)->portalName : NULL;
    sample->elapsed_ns = qi_stage_clock_ns() - started;
    sample->cleanup.func = qi_stage_forget_plan;
    sample->cleanup.arg = sample;
    MemoryContextRegisterResetCallback(memory, &sample->cleanup);
    qi_stage_pending = sample;
}

uint64
qi_stage_take_plan(const PlannedStmt *plan, Portal portal)
{
    QiStagePlan *sample = qi_stage_pending;

    qi_stage_pending = NULL;
    if (sample == NULL)
        return 0;
    if (sample->plan == plan)
        return sample->elapsed_ns;
    /* GetCachedPlan copies the plan before the same Bind starts its portal. */
    if (portal != NULL && portal->cplan != NULL && portal->strategy == PORTAL_ONE_SELECT &&
        sample->bind_portal_name != NULL && sample->bind_portal_name == portal->name)
        return sample->elapsed_ns;
    return 0;
}

static void
qi_stage_forget_bound(void *arg)
{
    QiStageBound **cursor = &qi_stage_bound;

    while (*cursor != NULL && *cursor != arg)
        cursor = &(*cursor)->next;
    if (*cursor != NULL)
        *cursor = (*cursor)->next;
}

void
qi_stage_bind_plan(const QueryDesc *desc, uint64 elapsed_ns)
{
    MemoryContext memory = desc->estate->es_query_cxt;
    QiStageBound *bound = MemoryContextAlloc(memory, sizeof(*bound));

    bound->desc = desc;
    bound->plan_ns = elapsed_ns;
    bound->cleanup.func = qi_stage_forget_bound;
    bound->cleanup.arg = bound;
    MemoryContextRegisterResetCallback(memory, &bound->cleanup);
    bound->next = qi_stage_bound;
    qi_stage_bound = bound;
}

QiStageRun *
qi_stage_begin(QueryDesc *desc)
{
    QiStageRun *run = MemoryContextAllocZero(TopMemoryContext, sizeof(*run));
    QiStageBound *bound;

    run->desc = desc;
    run->run_id = ++qi_stage_next_run;
    run->receipt_before = qi_select_route_receipt_sequence();
    run->started_ns = qi_stage_clock_ns();
    for (bound = qi_stage_bound; bound != NULL; bound = bound->next)
        if (bound->desc == desc)
        {
            run->plan_ns = bound->plan_ns;
            bound->plan_ns = 0;
            break;
        }
    return run;
}

static bool
qi_stage_deliver(TupleTableSlot *slot, DestReceiver *self)
{
    QiStageRun *run = (QiStageRun *) self;
    uint64 started = qi_stage_clock_ns();
    bool row = run->original->receiveSlot(slot, run->original);
    uint64 finished = qi_stage_clock_ns();

    run->delivery_ns += finished - started;
    if (row && run->first_row_ns == 0)
        run->first_row_ns = finished - run->started_ns;
    return row;
}

static void
qi_stage_delivery_startup(DestReceiver *self, int operation, TupleDesc typeinfo)
{
    DestReceiver *original = ((QiStageRun *) self)->original;

    original->rStartup(original, operation, typeinfo);
}

static void
qi_stage_delivery_shutdown(DestReceiver *self)
{
    DestReceiver *original = ((QiStageRun *) self)->original;

    original->rShutdown(original);
}

static void
qi_stage_delivery_destroy(DestReceiver *self)
{
    DestReceiver *original = ((QiStageRun *) self)->original;

    original->rDestroy(original);
}

void
qi_stage_routed(QiStageRun *run)
{
    uint64 elapsed = qi_stage_clock_ns() - run->started_ns;
    uint64 executed = run->provider[QI_SELECT_STAGE_PROVIDER];
    DestReceiver *dest = run->desc->dest;

    run->routed = true;
    run->route_ns = elapsed;
    run->qualification_ns = elapsed - Min(elapsed, executed);
    if (dest == NULL || (dest->mydest != DestRemote && dest->mydest != DestRemoteExecute))
        return;
    run->original = dest;
    run->wrapper.receiveSlot = qi_stage_deliver;
    run->wrapper.rStartup = qi_stage_delivery_startup;
    run->wrapper.rShutdown = qi_stage_delivery_shutdown;
    run->wrapper.rDestroy = qi_stage_delivery_destroy;
    run->wrapper.mydest = dest->mydest;
    run->desc->dest = &run->wrapper;
    run->wrapped = true;
}

void
qi_stage_unwrap(QiStageRun *run)
{
    if (run != NULL && run->wrapped)
    {
        run->desc->dest = run->original;
        run->wrapped = false;
    }
}

static const char *
qi_stage_value(uint64 value, char buffer[32])
{
    if (value == 0)
        return "na";
    snprintf(buffer, 32, UINT64_FORMAT, value);
    return buffer;
}

void
qi_stage_finish(QiStageRun *run, int sqlstate)
{
    char values[7][32];
    uint64 receipt = qi_select_route_receipt_sequence();
    uint64 elapsed = qi_stage_clock_ns() - run->started_ns;

    if (receipt == run->receipt_before)
        receipt = 0;
    snprintf(qi_stage_last, sizeof(qi_stage_last),
             "version=1;run=" UINT64_FORMAT ";receipt_sequence=" UINT64_FORMAT
             ";sqlstate=%s;planner_ns=%s;qualification_ns=%s;transport_ns=%s"
             ";provider_ns=%s;materialise_ns=%s;delivery_ns=%s;first_row_ns=%s;run_ns=" UINT64_FORMAT,
             run->run_id, receipt, sqlstate == 0 ? "00000" : unpack_sql_state(sqlstate),
             qi_stage_value(run->plan_ns, values[0]),
             qi_stage_value(run->routed ? run->qualification_ns : 0, values[1]),
             qi_stage_value(run->provider[QI_SELECT_STAGE_TRANSPORT], values[2]),
             qi_stage_value(run->provider[QI_SELECT_STAGE_PROVIDER], values[3]),
             qi_stage_value(run->provider[QI_SELECT_STAGE_MATERIALISE], values[4]),
             qi_stage_value(run->delivery_ns, values[5]),
             qi_stage_value(run->first_row_ns, values[6]), elapsed);
    if (run->routed && run->route_ns <= elapsed)
        snprintf(qi_stage_budget_last, sizeof(qi_stage_budget_last),
                 "version=1;run=" UINT64_FORMAT ";receipt_sequence=" UINT64_FORMAT
                 ";sqlstate=%s;route_ns=" UINT64_FORMAT ";after_route_ns=" UINT64_FORMAT,
                 run->run_id, receipt, sqlstate == 0 ? "00000" : unpack_sql_state(sqlstate),
                 run->route_ns, elapsed - run->route_ns);
    else
        strlcpy(qi_stage_budget_last, "none", sizeof(qi_stage_budget_last));
    pfree(run);
}
