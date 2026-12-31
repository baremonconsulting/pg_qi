/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#include "postgres.h"

#include "access/xact.h"
#include "catalog/pg_class.h"
#include "executor/executor.h"
#include "miscadmin.h"
#include "nodes/value.h"
#include "pg_qi/qi_pgss_context.h"
#include "pg_qi/qi_select_route_decision_internal.h"
#include "pg_qi/qi_select_route_feedback_internal.h"
#include "pg_qi/qi_select_route_provider_internal.h"
#include "pg_qi/qi_select_route_receipt_internal.h"
#include "pg_qi/qi_select_route_site_internal.h"
#include "pg_qi/qi_stage_timing.h"
#include "tcop/pquery.h"
#include "utils/lsyscache.h"
#include "utils/memutils.h"
#include "utils/snapmgr.h"

static QiSelectExecution *qi_select_executions;

/*
 * Executors that pg_qi does not route: those whose plan runs in a provider's
 * own engine, and those the client started without an observed decision. The
 * count is of the engine runs that are active.
 */
typedef struct QiSelectUnrouted
{
    const QueryDesc *desc;
    bool engine;
    bool client_started;
    struct QiSelectUnrouted *next;
    MemoryContextCallback cleanup;
} QiSelectUnrouted;

static QiSelectUnrouted *qi_select_unrouted;
static int qi_select_engine_runs;
static QiSelectExecution *qi_select_running;

static void
qi_select_forget_unrouted(void *arg)
{
    QiSelectUnrouted **entry;

    for (entry = &qi_select_unrouted; *entry != NULL; entry = &(*entry)->next)
        if (*entry == arg)
        {
            *entry = (*entry)->next;
            break;
        }
}

static void
qi_select_note_unrouted(QueryDesc *desc, bool engine, bool client_started)
{
    QiSelectUnrouted *unrouted = MemoryContextAllocZero(desc->estate->es_query_cxt, sizeof(*unrouted));

    unrouted->desc = desc;
    unrouted->engine = engine;
    unrouted->client_started = client_started;
    unrouted->cleanup.func = qi_select_forget_unrouted;
    unrouted->cleanup.arg = unrouted;
    MemoryContextRegisterResetCallback(desc->estate->es_query_cxt, &unrouted->cleanup);
    unrouted->next = qi_select_unrouted;
    qi_select_unrouted = unrouted;
}

/* Whether the client started this executor although no decision was observed for it. */
static bool
qi_select_unrouted_client_started(const QueryDesc *desc)
{
    for (const QiSelectUnrouted *unrouted = qi_select_unrouted; unrouted != NULL; unrouted = unrouted->next)
        if (unrouted->desc == desc)
            return unrouted->client_started;
    return false;
}

bool
qi_select_route_engine_enter(const QueryDesc *desc)
{
    for (const QiSelectUnrouted *unrouted = qi_select_unrouted; unrouted != NULL; unrouted = unrouted->next)
        if (unrouted->desc == desc && unrouted->engine)
        {
            qi_select_engine_runs++;
            return true;
        }
    return false;
}

void
qi_select_route_engine_leave(void)
{
    Assert(qi_select_engine_runs > 0);
    qi_select_engine_runs--;
}

bool
qi_select_route_inside_engine(void)
{
    return qi_select_engine_runs > 0;
}

static void
qi_select_forget(void *argument)
{
    QiSelectExecution *execution = argument;
    QiSelectExecution **entry;

    if (qi_select_running == execution)
        qi_select_running = NULL;
    for (entry = &qi_select_executions; *entry != NULL; entry = &(*entry)->next)
    {
        if (*entry == execution)
        {
            *entry = execution->next;
            break;
        }
    }
    qi_select_release(execution);
}

void
qi_select_route_started(QueryDesc *desc, List *captured, bool outermost, int flags)
{
    MemoryContext memory;
    QiSelectExecution *execution;
    const char *downstream = NULL;
    bool any_current = false;
    QiSelectMonitorProfile monitor;
    bool monitor_matches;

    /* A provider's own engine starts its internal PostgreSQL scans; they are no user's decision. */
    if (qi_select_provider_depth != 0 || qi_select_route_inside_engine() || desc == NULL ||
        desc->operation != CMD_SELECT || !qi_select_route_enabled())
        return;
    if (flags & EXEC_FLAG_EXPLAIN_ONLY)
    {
        /* EXPLAIN without ANALYZE never runs the executor, so no decision follows. */
        const char *engine = desc->planstate == NULL ? "postgresql" :
            (downstream = qi_select_downstream_engine(desc->planstate)) != NULL ? downstream :
            qi_select_native_engine(desc->planstate);
        char state[160];

        if (outermost)
        {
            snprintf(state, sizeof(state), "not_observed;reason=explain;engine=%s", engine);
            qi_select_route_state(state);
        }
        elog(DEBUG1, "pg_qi %sSELECT engine=%s reason=explain proposals=0 scans=0",
             outermost ? "" : "nested ", engine);
        return;
    }
    monitor = qi_pgss_carrier_profile(captured);
    monitor_matches = qi_pgss_plan_matches(monitor, captured == NIL ? NULL : linitial_node(Query, captured),
                                          desc->plannedstmt);
    if (!monitor_matches)
        (void) qi_select_accepts_native_plan(&any_current);
    /*
     * A plan without a carrier runs natively unless a current provider attests
     * native plans. An uncalibrated plan has no carrier, and no provider that
     * attests native plans is asked for it either.
     */
    if (desc->estate == NULL || desc->planstate == NULL ||
        (downstream = qi_select_downstream_engine(desc->planstate)) != NULL || !monitor_matches ||
        (captured == NIL && (!qi_select_accepts_native_plan(&any_current) ||
                             (desc->plannedstmt != NULL &&
                              !qi_select_calibrated_native(desc->plannedstmt->planTree)))))
    {
        const char *reason = !any_current ? "provider" :
            !monitor_matches && (captured != NIL || qi_pgss_profile() == QI_MONITOR_UNSUPPORTED) ? "capture" :
            captured == NIL && desc->plannedstmt != NULL &&
            !qi_select_calibrated_native(desc->plannedstmt->planTree) ? "uncalibrated" : "capture";
        const char *engine = downstream != NULL ? downstream :
            desc->planstate != NULL ? qi_select_native_engine(desc->planstate) : "postgresql";
        bool engine_plan = false;
        char state[160];

        if (desc->estate == NULL || desc->planstate == NULL)
            reason = "executor";
        else if (desc->plannedstmt->rowMarks != NIL || desc->plannedstmt->hasModifyingCTE)
            reason = "side_effects";
        else if (downstream != NULL)
        {
            reason = "downstream";
            engine_plan = true;
        }
        /* A failure in a later run of the client's executor, even one that nested code drives, is the client's. */
        if (desc->estate != NULL && (engine_plan || outermost))
            qi_select_note_unrouted(desc, engine_plan, outermost);
        if (outermost)
        {
            if (qi_stage_measure)
                qi_stage_note_unrouted(desc, reason, engine);
            snprintf(state, sizeof(state), "not_observed;reason=%s;engine=%s", reason, engine);
            qi_select_route_state(state);
        }
        elog(DEBUG1, "pg_qi %sSELECT engine=%s reason=%s proposals=0 scans=0",
             outermost ? "" : "nested ", engine, reason);
        return;
    }

    memory = desc->estate->es_query_cxt;
    execution = MemoryContextAllocZero(memory, sizeof(*execution));
    execution->desc = desc;
    execution->monitor_profile = monitor;
    if (captured != NIL)
    {
        execution->query = linitial_node(Query, captured);
        execution->planned_providers = lsecond_node(List, captured);
        execution->planning_with_params = boolVal(lthird(captured));
    }
    execution->startup_role = GetUserId();
    execution->startup_session_role = GetSessionUserId();
    execution->flags = flags;
    execution->native_engine = qi_select_native_engine(desc->planstate);
    execution->client_started = outermost;
    execution->cleanup.func = qi_select_forget;
    execution->cleanup.arg = execution;
    MemoryContextRegisterResetCallback(memory, &execution->cleanup);
    execution->next = qi_select_executions;
    qi_select_executions = execution;
    if (outermost)
        qi_select_route_state("pending");
}

void
qi_select_route_start_failed(QueryDesc *desc, bool outermost, int sqlstate)
{
    if (qi_select_provider_depth == 0 && !qi_select_route_inside_engine() && desc != NULL &&
        desc->operation == CMD_SELECT && qi_select_route_enabled())
        qi_select_record_failure(outermost, sqlstate, "start", "executor", "none", false);
}

/*
 * Whether WHERE CURRENT OF can later target this executor's rows. A
 * read-only transaction can still update temporary tables. Rolling back to a
 * savepoint can make a transaction that started read-write writable again, so
 * a first run inside a subtransaction counts as possibly positioned.
 */
static bool
qi_select_positioned_possible(const QueryDesc *desc)
{
    ListCell *cell;

    if (!XactReadOnly || IsSubTransaction())
        return true;
    foreach(cell, desc->plannedstmt->rtable)
    {
        const RangeTblEntry *entry = lfirst_node(RangeTblEntry, cell);

        if (entry->rtekind == RTE_RELATION && get_rel_persistence(entry->relid) == RELPERSISTENCE_TEMP)
            return true;
    }
    return false;
}

static QiSelectRequest
qi_select_request(QiSelectExecution *execution, ScanDirection direction, uint64 count,
                  bool outermost, NodeTag utility, Portal output_portal)
{
    QueryDesc *desc = execution->desc;
    QiSelectRequest request = {
        .query = execution->query,
        .executor = desc,
        .snapshot = desc->snapshot,
        .database = MyDatabaseId,
        .role = GetUserId(),
        .session_role = GetSessionUserId(),
        .command_id = GetCurrentCommandId(false),
        .snapshot_command_id = desc->snapshot != NULL ? desc->snapshot->curcid : InvalidCommandId,
        .fetch_count = count,
        .direction = direction,
        .isolation_level = XactIsoLevel,
        .executor_flags = execution->flags,
    };

    request.context = outermost ? QI_SELECT_TOP_LEVEL : QI_SELECT_NESTED;
    if (utility != T_Invalid)
        request.context |= QI_SELECT_UTILITY;
    if (XactReadOnly)
        request.context |= QI_SELECT_READ_ONLY;
    if (IsTransactionBlock())
        request.context |= QI_SELECT_TRANSACTION;
    if (IsSubTransaction())
        request.context |= QI_SELECT_SUBTRANSACTION;
    if (request.role != execution->startup_role || request.session_role != execution->startup_session_role)
        request.context |= QI_SELECT_ROLE_CHANGED;
    if (count != 0)
        request.context |= QI_SELECT_PARTIAL;
    if (ScanDirectionIsBackward(direction) ||
        (execution->flags & (EXEC_FLAG_BACKWARD | EXEC_FLAG_REWIND)))
        request.context |= QI_SELECT_SCROLL;

    if (ActivePortal != NULL && ActivePortal->queryDesc == desc)
    {
        request.context |= QI_SELECT_PORTAL;
        request.formats = ActivePortal->formats;
        request.portal_position = ActivePortal->portalPos;
        /*
         * The client's utility names only the client's own portal. A portal
         * that nested code reads, such as a PL/pgSQL loop's SPI cursor, is
         * labelled by its reader.
         */
        if (!outermost)
            request.invocation = desc->dest != NULL && desc->dest->mydest == DestSPI ?
                QI_SELECT_INVOKE_SPI : QI_SELECT_INVOKE_OTHER;
        else if (utility == T_FetchStmt)
            request.invocation = QI_SELECT_INVOKE_CURSOR;
        else if (ActivePortal->cplan != NULL)
            request.invocation = utility == T_ExecuteStmt ? QI_SELECT_INVOKE_SQL_EXECUTE :
                execution->planning_with_params ? QI_SELECT_INVOKE_CUSTOM_BIND : QI_SELECT_INVOKE_GENERIC_BIND;
        else
            request.invocation = ActivePortal->visible ? QI_SELECT_INVOKE_CURSOR : QI_SELECT_INVOKE_SIMPLE;
        if (ActivePortal->cursorOptions & CURSOR_OPT_HOLD)
            request.context |= QI_SELECT_HOLD;
        request.formats_can_change = ActivePortal->visible && ActivePortal->name[0] != '\0';
        /* A complete, non-scrollable Execute leaves no current row. */
        if (ActivePortal->visible && qi_select_positioned_possible(desc) &&
            (request.invocation == QI_SELECT_INVOKE_CURSOR ||
             (request.context & (QI_SELECT_PARTIAL | QI_SELECT_SCROLL | QI_SELECT_HOLD))))
            request.context |= QI_SELECT_POSITIONED;
    }
    else if ((request.context & QI_SELECT_NESTED) && desc->dest != NULL && desc->dest->mydest == DestSPI)
        request.invocation = QI_SELECT_INVOKE_SPI;
    if (output_portal != NULL && output_portal->tupDesc != NULL &&
        output_portal->tupDesc->natts == desc->tupDesc->natts)
        request.formats = output_portal->formats;
    if (request.formats != NULL)
    {
        int column;

        for (column = 0; column < desc->tupDesc->natts; column++)
            request.context |= request.formats[column] == 0 ? QI_SELECT_TEXT : QI_SELECT_BINARY;
    }
    else
    {
        /*
         * A portal without result formats sends text, including a BINARY
         * cursor that Execute reads directly. FETCH reaches the binary
         * format through its own portal's formats.
         */
        request.context |= QI_SELECT_TEXT;
    }
    return request;
}

QiSelectExecution *
qi_select_route_active(void)
{
    return qi_select_running;
}

bool
qi_select_route_client_started(const QueryDesc *desc)
{
    const QiSelectExecution *execution;

    for (execution = qi_select_executions; execution != NULL; execution = execution->next)
        if (execution->desc == desc)
            return execution->client_started;
    return false;
}

void
qi_select_route_run(QueryDesc *desc, ScanDirection direction, uint64 count,
                    bool outermost, NodeTag utility, Portal output_portal)
{
    QiSelectExecution *execution;
    QiSelectRequest request;

    if (qi_select_provider_depth != 0)
        return;
    qi_select_running = NULL;
    for (execution = qi_select_executions; execution != NULL; execution = execution->next)
        if (execution->desc == desc)
            break;
    if (execution == NULL || ScanDirectionIsNoMovement(direction))
        return;

    qi_select_running = execution;
    request = qi_select_request(execution, direction, count, outermost, utility, output_portal);
    /*
     * The first run settles whether WHERE CURRENT OF can reach the portal for
     * the rest of its life, conservatively in subtransactions. A later
     * savepoint does not change that answer.
     */
    if (execution->evaluated)
    {
        if (qi_stage_current != NULL)
            qi_stage_continuation(desc);
        request.context = (request.context & ~QI_SELECT_POSITIONED) |
            (execution->request_context & QI_SELECT_POSITIONED);
    }
    execution->top_level_run = (request.context & QI_SELECT_TOP_LEVEL) != 0;
    if (!execution->evaluated)
    {
        execution->evaluated = true;
        execution->invocation = request.invocation;
        execution->request_context = request.context;
        qi_select_choose(execution, &request);
        if (qi_stage_current != NULL)
            qi_stage_decision_ready(desc);
        if (!execution->top_level_run)
            elog(DEBUG1, "pg_qi nested SELECT engine=%s reason=%s proposals=%u scans=%u",
                 execution->receipt.committed ? execution->provider->engine : execution->native_engine,
                 execution->reason, execution->proposals, execution->receipt.initialized_scans);
        if (execution->receipt.committed)
        {
            if (desc->plannedstmt->parallelModeNeeded)
                qi_select_serial_native(desc);
            execution->snapshot = request.snapshot;
            execution->snapshot_command_id = request.snapshot_command_id;
            qi_select_install_state(execution);
        }
    }
    /*
     * The client's receipt reports the decision once: at the first run of an
     * executor that the client started, or the first run that the client
     * drives itself.
     */
    execution->report_run = !execution->reported &&
        (execution->top_level_run || execution->client_started);
    if (!execution->receipt.committed || execution->exhausted)
        return;
    if (!qi_pgss_execution_matches(execution) || (execution->contexts & request.context) != request.context ||
        execution->snapshot != request.snapshot ||
        execution->snapshot_command_id != request.snapshot_command_id || !qi_select_same_snapshot(&request))
        ereport(ERROR, (errcode(ERRCODE_INVALID_CURSOR_STATE),
                        errmsg("SELECT provider cannot resume this portal")));
    qi_select_resume(execution, &request);
}

void
qi_select_route_restore(QueryDesc *desc, QiSelectExecution *previous, bool outermost, int failure_sqlstate)
{
    QiSelectExecution *execution = qi_select_running;

    qi_select_running = previous;
    if (execution == NULL || execution->desc != desc)
    {
        /* The PostgreSQL scans that a provider's engine starts are not traced, as when they start. */
        if (failure_sqlstate != 0 && qi_select_provider_depth == 0 && !qi_select_route_inside_engine() &&
            desc != NULL && desc->operation == CMD_SELECT && qi_select_route_enabled())
        {
            if (qi_stage_current != NULL)
                qi_stage_failure(desc, "native_executor");
            qi_select_note_failure(outermost || qi_select_unrouted_client_started(desc), failure_sqlstate, "run",
                                   "native_executor", "none");
            qi_select_trace_failure(outermost, failure_sqlstate, "run", "native_executor", "none", false);
        }
        return;
    }
    if (failure_sqlstate != 0)
    {
        const char *reason = execution->reason != NULL ? execution->reason : "executor";
        const char *provider = execution->provider == NULL ? "none" : execution->provider->name;
        bool committed = execution->receipt.committed;

        if (qi_stage_current != NULL)
            qi_stage_failure(desc, reason);
        execution->exhausted = true;
        execution->report_run = false;
        /* As on success, the client's receipt also covers a nested run of an executor the client started. */
        qi_select_note_failure(execution->top_level_run || execution->client_started, failure_sqlstate, "run",
                               reason, provider);
        /* The trace can fail, so the provider cursor and the lease are released before it. */
        PG_TRY();
        {
            qi_select_release(execution);
        }
        PG_FINALLY();
        {
            qi_select_feedback_finish(execution, false);
        }
        PG_END_TRY();
        qi_select_trace_failure(execution->top_level_run, failure_sqlstate, "run", reason, provider, committed);
        return;
    }
    /* A stream without suspension proof lasts for this run only. */
    if (execution->delivery == QI_SELECT_STREAMING && !execution->resumable)
    {
        execution->exhausted = true;
        qi_select_release(execution);
    }
    if (execution->report_run)
        qi_select_report_run(execution);
    qi_select_feedback_finish(execution, execution->report_run &&
                              execution->receipt.committed && execution->exhausted);
    execution->report_run = false;
}

void
qi_select_route_end(QueryDesc *desc)
{
    QiSelectExecution *execution;

    for (execution = qi_select_executions; execution != NULL; execution = execution->next)
        if (execution->desc == desc)
        {
            if (execution->native_planstate != NULL)
            {
                desc->planstate = execution->native_planstate;
                desc->estate->es_junkFilter = execution->native_junk_filter;
            }
            qi_select_release(execution);
            break;
        }
}

void
qi_select_route_reset(void)
{
    qi_select_capacity_reset();
    qi_select_feedback_reset();
    qi_select_route_state("none");
}

void
qi_select_route_init(planner_hook_type downstream)
{
    qi_select_provider_init(downstream);
    qi_select_receipt_init();
}
