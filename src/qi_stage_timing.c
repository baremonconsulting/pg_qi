/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#include "postgres.h"

#include <time.h>

#include "fmgr.h"
#include "miscadmin.h"
#include "portability/instr_time.h"
#include "tcop/tcopprot.h"
#include "utils/guc.h"
#include "utils/memutils.h"
#include "utils/timestamp.h"

#include "pg_qi/qi_stage_timing_internal.h"

#if defined(PG_INSTR_SYSTEM_CLOCK)
#define QI_STAGE_SYSTEM_CLOCK PG_INSTR_SYSTEM_CLOCK
#elif defined(PG_INSTR_CLOCK)
#define QI_STAGE_SYSTEM_CLOCK PG_INSTR_CLOCK
#endif

/* Outstanding samples belong to their planner or executor memory contexts. */
#define QI_STAGE_SAMPLE_LIMIT 64
#define QI_STAGE_RECORD_BYTES 3072

typedef struct QiStagePlan
{
	MemoryContextCallback cleanup;
	const PlannedStmt *plan;
	const char *bind_portal_name;
	uint64		generation;
	Oid			role;
	Oid			session_role;
	uint64		elapsed_ns;
} QiStagePlan;

typedef struct QiStageBound
{
	MemoryContextCallback cleanup;
	const QueryDesc *desc;
	uint64		generation;
	Oid			role;
	Oid			session_role;
	uint64		plan_ns;
	const char *reason;
	const char *engine;
	bool		started;
	struct QiStageBound *next;
} QiStageBound;


bool		qi_stage_measure = false;
QiStageRun *qi_stage_current;

static QiStagePlan *qi_stage_pending;
static QiStageBound *qi_stage_bound;
static unsigned int qi_stage_plan_count;
static unsigned int qi_stage_bound_count;
static uint64 qi_stage_generation = 1;
static uint64 qi_stage_next_run;
static bool qi_stage_hook_enabled;
static bool qi_stage_in_use;
static QiStageRun qi_stage_run;
static char qi_stage_last[450] = "none";
static char qi_stage_budget_last[256] = "none";
static char qi_stage_execution_last[QI_STAGE_RECORD_BYTES] = "none";
static Oid	qi_stage_last_role;
static Oid	qi_stage_last_session_role;
static char *qi_stage_placeholder;
static char *qi_stage_budget_placeholder;
static char *qi_stage_execution_placeholder;
static void **qi_stage_slot;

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


/* The provider ABI has no failure return. Discard its durations on a failed
 * clock read or regression, including any unsigned subtraction in its hook. */
uint64
qi_stage_clock_ns(void)
{
	QiStageRun *run = qi_stage_current;
	uint64		stamp;
	bool		valid = qi_stage_clock_try_ns(&stamp);

	if (run != NULL)
	{
		if (!valid || stamp < run->last_stamp)
			run->clock_valid = false;
		if (valid)
			run->last_stamp = stamp;
	}
	return valid ? stamp : 0;
}

static uint64
qi_stage_offset(QiStageRun *run)
{
	uint64		stamp = qi_stage_clock_ns();

	if (!run->clock_valid || stamp < run->started_ns)
	{
		run->clock_valid = false;
		return QI_STAGE_MISSING;
	}
	return stamp - run->started_ns;
}

static void
qi_stage_add(QiStageRun *run, uint64 *total, uint64 elapsed)
{
	if (elapsed == QI_STAGE_MISSING || elapsed > PG_INT64_MAX - *total)
		run->clock_valid = false;
	else
		*total += elapsed;
}

void
qi_stage_clear(void)
{
	qi_stage_pending = NULL;
	strlcpy(qi_stage_last, "none", sizeof(qi_stage_last));
	strlcpy(qi_stage_budget_last, "none", sizeof(qi_stage_budget_last));
	strlcpy(qi_stage_execution_last, "none", sizeof(qi_stage_execution_last));
	qi_stage_last_role = InvalidOid;
	qi_stage_last_session_role = InvalidOid;
}

void
qi_stage_reset(void)
{
	qi_stage_clear();
	/* Zero permanently disables publication after generation exhaustion. */
	if (qi_stage_generation != 0)
		qi_stage_generation++;
}

static void
qi_stage_observe(QiSelectStage stage, uint64 elapsed_ns)
{
	QiStageRun *run = qi_stage_current;

	if (run != NULL && (unsigned int) stage < QI_SELECT_STAGE_COUNT)
	{
		qi_stage_add(run, &run->provider[stage], elapsed_ns);
		run->provider_seen[stage] = true;
	}
}

static void
qi_stage_assign(bool value, void *extra)
{
	static const QiSelectStageHooks hooks = {qi_stage_clock_ns, qi_stage_observe};

	*qi_stage_slot = value ? (void *) &hooks : NULL;
	if (qi_stage_hook_enabled != value)
		qi_stage_reset();
	qi_stage_hook_enabled = value;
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

static const char *
qi_stage_execution_show(void)
{
	if (!superuser() || GetUserId() != qi_stage_last_role ||
		GetSessionUserId() != qi_stage_last_session_role)
		return "none";
	return qi_stage_execution_last;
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
	DefineCustomStringVariable("pg_qi.select_execution_evidence",
							   "Reports correlated evidence for the last measured client SELECT run.",
							   NULL, &qi_stage_execution_placeholder, "none", PGC_INTERNAL,
							   GUC_NOT_IN_SAMPLE | GUC_NO_SHOW_ALL | GUC_SUPERUSER_ONLY,
							   NULL, NULL, qi_stage_execution_show);
}

static void
qi_stage_forget_plan(void *arg)
{
	if (qi_stage_pending == arg)
		qi_stage_pending = NULL;
	qi_stage_plan_count--;
}

void
qi_stage_note_plan(PlannedStmt *plan, uint64 started, bool frontend)
{
	const ErrorContextCallback *frame = error_context_stack;
	MemoryContext memory = GetMemoryChunkContext(plan);
	uint64		finished = qi_stage_clock_ns();
	QiStagePlan *sample;

	if (qi_stage_generation == 0 || qi_stage_plan_count == QI_STAGE_SAMPLE_LIMIT ||
		started == 0 || finished < started)
		return;
	sample = MemoryContextAllocExtended(memory, sizeof(*sample), MCXT_ALLOC_NO_OOM);
	if (sample == NULL)
		return;
	sample->plan = plan;
	sample->bind_portal_name = frontend && frame != NULL && frame->previous == NULL &&
		frame->callback == ParamsErrorCallback && frame->arg != NULL
		? ((const ParamsErrorCbData *) frame->arg)->portalName : NULL;
	sample->generation = qi_stage_generation;
	sample->role = GetUserId();
	sample->session_role = GetSessionUserId();
	sample->elapsed_ns = finished - started;
	sample->cleanup.func = qi_stage_forget_plan;
	sample->cleanup.arg = sample;
	MemoryContextRegisterResetCallback(memory, &sample->cleanup);
	qi_stage_plan_count++;
	qi_stage_pending = sample;
}

uint64
qi_stage_take_plan(const PlannedStmt *plan, Portal portal)
{
	QiStagePlan *sample = qi_stage_pending;

	qi_stage_clear();
	if (sample == NULL || sample->generation != qi_stage_generation ||
		sample->role != GetUserId() || sample->session_role != GetSessionUserId())
		return QI_STAGE_MISSING;
	if (sample->plan == plan)
		return sample->elapsed_ns;
	/* GetCachedPlan copies the plan before the same Bind starts its portal. */
	if (portal != NULL && portal->cplan != NULL && portal->strategy == PORTAL_ONE_SELECT &&
		sample->bind_portal_name != NULL && sample->bind_portal_name == portal->name)
		return sample->elapsed_ns;
	return QI_STAGE_MISSING;
}

static void
qi_stage_forget_bound(void *arg)
{
	QiStageBound **cursor = &qi_stage_bound;

	while (*cursor != NULL && *cursor != arg)
		cursor = &(*cursor)->next;
	if (*cursor != NULL)
		*cursor = (*cursor)->next;
	qi_stage_bound_count--;
}

static QiStageBound *
qi_stage_find_bound(const QueryDesc *desc)
{
	QiStageBound *bound;

	for (bound = qi_stage_bound; bound != NULL; bound = bound->next)
		if (bound->desc == desc && bound->generation == qi_stage_generation &&
			bound->role == GetUserId() && bound->session_role == GetSessionUserId())
			return bound;
	return NULL;
}

uint64
qi_stage_generation_id(void)
{
	return qi_stage_generation;
}

void
qi_stage_bind_plan(const QueryDesc *desc, uint64 elapsed_ns, uint64 generation,
				   Oid role, Oid session_role)
{
	MemoryContext memory;
	QiStageBound *bound;

	if (desc->estate == NULL || qi_stage_generation == 0 || !qi_stage_measure ||
		generation != qi_stage_generation || role != GetUserId() || session_role != GetSessionUserId() ||
		qi_stage_bound_count == QI_STAGE_SAMPLE_LIMIT)
		return;
	memory = desc->estate->es_query_cxt;
	bound = MemoryContextAllocExtended(memory, sizeof(*bound),
									   MCXT_ALLOC_NO_OOM | MCXT_ALLOC_ZERO);
	if (bound == NULL)
		return;
	bound->desc = desc;
	bound->generation = qi_stage_generation;
	bound->role = GetUserId();
	bound->session_role = GetSessionUserId();
	bound->plan_ns = elapsed_ns;
	bound->cleanup.func = qi_stage_forget_bound;
	bound->cleanup.arg = bound;
	MemoryContextRegisterResetCallback(memory, &bound->cleanup);
	bound->next = qi_stage_bound;
	qi_stage_bound = bound;
	qi_stage_bound_count++;
}

/* Only provider-independent, fixed labels may leave the router here. */
const char *
qi_stage_engine(const char *engine)
{
	if (engine == NULL)
		return "na";
	if (strcmp(engine, "postgresql") == 0)
		return "postgresql";
	if (strcmp(engine, "duckdb") == 0)
		return "duckdb";
	if (strcmp(engine, "unknown") == 0)
		return "unknown";
	return "other";
}

void
qi_stage_note_unrouted(const QueryDesc *desc, const char *reason, const char *engine)
{
	QiStageBound *bound = qi_stage_find_bound(desc);

	if (bound != NULL)
	{
		bound->reason = reason;
		bound->engine = qi_stage_engine(engine);
	}
}


/* A nested reader can consume a client-created portal before the client's
 * first measured Run. Its planner sample must not survive that execution. */
void
qi_stage_note_started(const QueryDesc *desc)
{
	QiStageBound *bound;

	for (bound = qi_stage_bound; bound != NULL; bound = bound->next)
		if (bound->desc == desc && bound->generation == qi_stage_generation)
		{
			bound->started = true;
			bound->plan_ns = QI_STAGE_MISSING;
			break;
		}
}

QiStageRun *
qi_stage_begin(QueryDesc *desc)
{
	QiStageRun *run = &qi_stage_run;
	QiStageBound *bound;

	if (qi_stage_in_use)
		return NULL;

	/*
	 * Clear the last publication without consuming another portal's planner
	 * sample.
	 */
	strlcpy(qi_stage_last, "none", sizeof(qi_stage_last));
	strlcpy(qi_stage_budget_last, "none", sizeof(qi_stage_budget_last));
	strlcpy(qi_stage_execution_last, "none", sizeof(qi_stage_execution_last));
	if (qi_stage_generation == 0 || qi_stage_next_run == PG_UINT64_MAX)
		return NULL;
	qi_stage_in_use = true;
	MemSet(run, 0, sizeof(*run));
	run->desc = desc;
	run->role = GetUserId();
	run->session_role = GetSessionUserId();
	run->generation = qi_stage_generation;
	run->run_id = ++qi_stage_next_run;
	run->native_plan_present = desc->plannedstmt != NULL && desc->plannedstmt->planTree != NULL;
	run->query_id = desc->plannedstmt != NULL ? desc->plannedstmt->queryId : 0;
	run->wall_start = GetCurrentTimestamp();
	run->clock_valid = qi_stage_clock_try_ns(&run->started_ns);
	run->last_stamp = run->started_ns;
	run->plan_ns = QI_STAGE_MISSING;
	run->decision_ns = QI_STAGE_MISSING;
	run->route_ns = QI_STAGE_MISSING;
	run->qualification_ns = QI_STAGE_MISSING;
	run->executor_start_ns = QI_STAGE_MISSING;
	run->executor_end_ns = QI_STAGE_MISSING;
	run->restore_start_ns = QI_STAGE_MISSING;
	run->first_row_ns = QI_STAGE_MISSING;
	run->adopt_start_ns = QI_STAGE_MISSING;
	run->adopt_end_ns = QI_STAGE_MISSING;
	run->cleanup_start_ns = QI_STAGE_MISSING;
	run->cleanup_end_ns = QI_STAGE_MISSING;
	run->failed_attempt_ns = QI_STAGE_MISSING;
	run->decision.state = "missing";
	run->decision.engine = "na";
	run->decision.reason = "na";
	run->decision.delivery = "na";
	run->decision.eligible = "na";
	run->decision.safe = "na";
	run->decision.beneficial = "na";
	run->decision.scans = QI_STAGE_MISSING;
	run->decision.proposals = QI_STAGE_MISSING;
	run->decision.receipt_plan = 0;
	run->decision.invocation = "na";
	run->decision.protocol = "na";
	run->decision.stack_observed = false;
	run->decision.valid_from = QI_STAGE_MISSING;
	run->decision.expires_at = QI_STAGE_MISSING;
	run->decision.monitor = QI_STAGE_MISSING;
	qi_stage_clear_candidate(&run->decision);
	bound = qi_stage_find_bound(desc);
	if (bound != NULL)
	{
		run->plan_ns = bound->plan_ns;
		bound->plan_ns = QI_STAGE_MISSING;
		if (bound->started)
			run->decision.state = "continuation";
		else if (bound->reason != NULL)
		{
			run->decision.state = "unobserved";
			run->decision.reason = bound->reason;
			run->decision.engine = bound->engine;
		}
		bound->started = true;
	}
	return run;
}

QiStageRun *
qi_stage_match(const QueryDesc *desc)
{
	QiStageRun *run = qi_stage_current;

	return run != NULL && run->desc == desc && run->generation == qi_stage_generation ? run : NULL;
}


void
qi_stage_attempt_begin(const QueryDesc *desc)
{
	QiStageRun *run = qi_stage_match(desc);

	if (run != NULL)
	{
		if (run->adopt_calls != 0 && run->adopt_end_ns == QI_STAGE_MISSING)
			run->adopt_incomplete = true;
		run->adopt_calls++;
		run->adopt_start_ns = qi_stage_offset(run);
		run->adopt_end_ns = QI_STAGE_MISSING;
	}
}

void
qi_stage_attempt_end(const QueryDesc *desc)
{
	QiStageRun *run = qi_stage_match(desc);

	if (run != NULL && run->adopt_start_ns != QI_STAGE_MISSING)
	{
		run->adopt_end_ns = qi_stage_offset(run);
		if (run->adopt_end_ns != QI_STAGE_MISSING)
			qi_stage_add(run, &run->adopt_total_ns, run->adopt_end_ns - run->adopt_start_ns);
	}
}

void
qi_stage_cleanup_begin(const QueryDesc *desc)
{
	QiStageRun *run = qi_stage_match(desc);

	if (run != NULL)
	{
		if (run->cleanup_calls != 0 && run->cleanup_end_ns == QI_STAGE_MISSING)
			run->cleanup_incomplete = true;
		run->cleanup_calls++;
		run->cleanup_start_ns = qi_stage_offset(run);
		run->cleanup_end_ns = QI_STAGE_MISSING;
	}
}

void
qi_stage_cleanup_end(const QueryDesc *desc)
{
	QiStageRun *run = qi_stage_match(desc);

	if (run != NULL && run->cleanup_start_ns != QI_STAGE_MISSING)
	{
		run->cleanup_end_ns = qi_stage_offset(run);
		if (run->cleanup_end_ns != QI_STAGE_MISSING)
			qi_stage_add(run, &run->cleanup_total_ns, run->cleanup_end_ns - run->cleanup_start_ns);
	}
}

void
qi_stage_fallback_ready(const QueryDesc *desc, const char *reason)
{
	QiStageRun *run = qi_stage_match(desc);

	if (run != NULL)
	{
		run->fallback_reason = reason;
		if (run->adopt_start_ns != QI_STAGE_MISSING && run->adopt_end_ns != QI_STAGE_MISSING)
			run->failed_attempt_ns = run->adopt_end_ns - run->adopt_start_ns;
	}
}

void
qi_stage_continuation(const QueryDesc *desc)
{
	QiStageRun *run = qi_stage_match(desc);

	if (run != NULL)
		run->decision.state = "continuation";
}

void
qi_stage_decision_ready(const QueryDesc *desc)
{
	QiStageRun *run = qi_stage_match(desc);

	if (run != NULL)
	{
		/* This path is reached only after a new routing choice. */
		run->decision.state = "missing";
		run->decision_ns = qi_stage_offset(run);
	}
}


static bool
qi_stage_deliver(TupleTableSlot *slot, DestReceiver *self)
{
	QiStageRun *run = (QiStageRun *) self;
	uint64		started = qi_stage_offset(run);
	bool		row = run->original->receiveSlot(slot, run->original);
	uint64		finished = qi_stage_offset(run);

	if (started != QI_STAGE_MISSING && finished != QI_STAGE_MISSING)
	{
		run->delivery_seen = true;
		qi_stage_add(run, &run->delivery_ns, finished - started);
		if (row && run->first_row_ns == QI_STAGE_MISSING)
			run->first_row_ns = finished;
	}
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
	DestReceiver *dest = run->desc->dest;

	run->route_ns = qi_stage_offset(run);
	if (run->route_ns != QI_STAGE_MISSING)
		run->qualification_ns = run->route_ns - Min(run->route_ns, run->provider[QI_SELECT_STAGE_PROVIDER]);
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
qi_stage_executor_begin(QiStageRun *run)
{
	if (run != NULL)
	{
		run->executor_started = true;
		run->executor_start_ns = qi_stage_offset(run);
	}
}

void
qi_stage_executor_end(QiStageRun *run, bool completed)
{
	if (run != NULL && run->executor_started)
	{
		run->executor_end_ns = qi_stage_offset(run);
		run->executor_completed = completed;
	}
}

void
qi_stage_restore_begin(QiStageRun *run)
{
	if (run != NULL)
		run->restore_start_ns = qi_stage_offset(run);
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

const char *
qi_stage_value(uint64 value, char buffer[32])
{
	if (value == QI_STAGE_MISSING)
		return "na";
	snprintf(buffer, 32, UINT64_FORMAT, value);
	return buffer;
}

/* V1 uses na for zero-duration samples as well as missing samples. */
static const char *
qi_stage_legacy_value(uint64 value, char buffer[32])
{
	return qi_stage_value(value != 0 ? value : QI_STAGE_MISSING, buffer);
}

/* Legacy readouts retain their version and use zero for an absent receipt. */
static void
qi_stage_legacy(QiStageRun *run, int sqlstate, uint64 elapsed)
{
	char		values[7][32];
	uint64		receipt = sqlstate == 0 ? run->legacy_receipt_sequence : 0;

	if (!run->clock_valid)
		return;
	snprintf(qi_stage_last, sizeof(qi_stage_last),
			 "version=1;run=" UINT64_FORMAT ";receipt_sequence=" UINT64_FORMAT
			 ";sqlstate=%s;planner_ns=%s;qualification_ns=%s;transport_ns=%s"
			 ";provider_ns=%s;materialise_ns=%s;delivery_ns=%s;first_row_ns=%s;run_ns=" UINT64_FORMAT,
			 run->run_id, receipt, sqlstate == 0 ? "00000" : unpack_sql_state(sqlstate),
			 qi_stage_legacy_value(run->plan_ns, values[0]),
			 qi_stage_legacy_value(run->qualification_ns, values[1]),
			 qi_stage_legacy_value(run->provider_seen[QI_SELECT_STAGE_TRANSPORT] ?
								   run->provider[QI_SELECT_STAGE_TRANSPORT] : QI_STAGE_MISSING, values[2]),
			 qi_stage_legacy_value(run->provider_seen[QI_SELECT_STAGE_PROVIDER] ?
								   run->provider[QI_SELECT_STAGE_PROVIDER] : QI_STAGE_MISSING, values[3]),
			 qi_stage_legacy_value(run->provider_seen[QI_SELECT_STAGE_MATERIALISE] ?
								   run->provider[QI_SELECT_STAGE_MATERIALISE] : QI_STAGE_MISSING, values[4]),
			 qi_stage_legacy_value(run->delivery_seen ? run->delivery_ns : QI_STAGE_MISSING, values[5]),
			 qi_stage_legacy_value(run->first_row_ns, values[6]), elapsed);
	if (run->route_ns != QI_STAGE_MISSING && run->route_ns <= elapsed)
		snprintf(qi_stage_budget_last, sizeof(qi_stage_budget_last),
				 "version=1;run=" UINT64_FORMAT ";receipt_sequence=" UINT64_FORMAT
				 ";sqlstate=%s;route_ns=" UINT64_FORMAT ";after_route_ns=" UINT64_FORMAT,
				 run->run_id, receipt, sqlstate == 0 ? "00000" : unpack_sql_state(sqlstate),
				 run->route_ns, elapsed - run->route_ns);
}


void
qi_stage_finish(QiStageRun *run, int sqlstate)
{
	uint64		elapsed;

	if (run == NULL || run->finished)
		return;
	run->finished = true;
	if (!qi_stage_measure || run->generation != qi_stage_generation ||
		run->role != GetUserId() || run->session_role != GetSessionUserId())
		return;
	elapsed = qi_stage_offset(run);
	qi_stage_legacy(run, sqlstate, elapsed);
	if (qi_stage_render(run, sqlstate, elapsed, qi_stage_execution_last, sizeof(qi_stage_execution_last)))
	{
		qi_stage_last_role = run->role;
		qi_stage_last_session_role = run->session_role;
	}
	else
		strlcpy(qi_stage_execution_last, "none", sizeof(qi_stage_execution_last));
}

void
qi_stage_end(QiStageRun *run)
{
	if (run != NULL)
	{
		qi_stage_unwrap(run);
		qi_stage_in_use = false;
	}
}
