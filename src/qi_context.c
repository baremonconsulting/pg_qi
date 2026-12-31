/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#include "postgres.h"

#include "access/parallel.h"
#include "commands/prepare.h"
#include "executor/executor.h"
#include "executor/instrument.h"
#include "miscadmin.h"
#include "nodes/params.h"
#include "pg_qi/qi_context.h"
#include "pg_qi/qi_explain_guard.h"
#include "pg_qi/qi_lifecycle.h"
#include "pg_qi/qi_select_route.h"
#include "pg_qi/qi_stage_timing.h"
#include "pg_qi/qi_snapshot.h"
#include "tcop/pquery.h"
#include "tcop/tcopprot.h"
#include "tcop/utility.h"
#include "utils/memutils.h"

static ExecutorStart_hook_type previous_executor_start_hook = NULL;
static ExecutorRun_hook_type previous_executor_run_hook = NULL;
static ExecutorFinish_hook_type previous_executor_finish_hook = NULL;
static ExecutorEnd_hook_type previous_executor_end_hook = NULL;
static ProcessUtility_hook_type previous_process_utility_hook = NULL;
static int qi_executor_call_depth = 0;
static int qi_utility_call_depth = 0;
static NodeTag qi_utility_node_tag = T_Invalid;
static const char *qi_execute_query_string = NULL;
#if !PG_QI_TESTING
static bool qi_client_utility;
static const char *qi_client_utility_query;
static const ErrorContextCallback *qi_client_utility_frame;
static const char *qi_client_execute_query_string;
static const Node *qi_utility_statement;
static Portal qi_utility_output_portal;
static DestReceiver *qi_utility_output_receiver;

/*
 * Whether the portal itself starts or runs this executor for one of its own
 * statements. PortalStart creates the single executor of a SELECT portal,
 * which the portal then owns. PortalRunMulti gives each statement of other
 * portals its own executor, for example a SELECT with a data-modifying CTE
 * or one that a rule adds.
 */
static bool
qi_portal_runs_statement(Portal portal, const QueryDesc *desc, bool starting)
{
    if (portal == NULL || portal->sourceText == NULL || desc->sourceText != portal->sourceText)
        return false;
    if (portal->strategy == PORTAL_ONE_SELECT)
        return starting ? portal->status == PORTAL_DEFINED && portal->queryDesc == NULL &&
            portal->stmts != NIL && linitial(portal->stmts) == desc->plannedstmt :
            portal->queryDesc == desc;
    return portal->status == PORTAL_ACTIVE && portal->queryDesc == NULL &&
        (!starting || list_member_ptr(portal->stmts, desc->plannedstmt));
}

/*
 * Whether the frontend protocol runs this portal directly. A simple Query
 * runs its portal without an error context frame, and the portal shares the
 * message's query string. Bind and Execute run a portal under a single
 * ParamsErrorCallback frame that names it. Functions, SPI and procedural
 * languages push their own frames before they run a statement, including
 * while the client's statement is analysed, planned or bound.
 */
static bool
qi_protocol_runs_portal(Portal portal)
{
    const ErrorContextCallback *frame = error_context_stack;

    if (debug_query_string == NULL || portal->sourceText == NULL)
        return false;
    if (frame == NULL)
        return portal->sourceText == debug_query_string;
    return frame->previous == NULL && frame->callback == ParamsErrorCallback && frame->arg != NULL &&
        ((const ParamsErrorCbData *) frame->arg)->portalName == portal->name &&
        strcmp(portal->sourceText, debug_query_string) == 0;
}

/*
 * Whether the transaction is persisting a holdable cursor that the client
 * started. The client's COMMIT, or the end of its implicit transaction, runs
 * the rest of the cursor into its hold store with no error context frame. A
 * cursor that nested code declared stays nested. A COMMIT inside a procedure
 * holds its pinned portals under the procedure's frames.
 */
static bool
qi_commit_persists_portal(Portal portal, const QueryDesc *desc)
{
    return error_context_stack == NULL && (portal->cursorOptions & CURSOR_OPT_HOLD) != 0 &&
        portal->holdStore != NULL && desc->dest != NULL && desc->dest->mydest == DestTuplestore &&
        qi_select_route_client_started(desc);
}

static bool
qi_select_executor_is_client(const QueryDesc *desc, bool starting)
{
    Portal portal = ActivePortal;

    if (MyBackendType != B_BACKEND || IsParallelWorker() || qi_executor_call_depth != 0 ||
        desc == NULL || desc->sourceText == NULL ||
        (desc->dest != NULL && desc->dest->mydest == DestSPI))
        return false;
    if (qi_utility_call_depth == 0)
        return qi_portal_runs_statement(portal, desc, starting) &&
            (qi_protocol_runs_portal(portal) || (!starting && qi_commit_persists_portal(portal, desc)));

    /*
     * The protocol ran the client's utility directly. Executors that evaluate
     * its arguments run under the frames of their functions, so the client's
     * own executors see exactly the frame that was active when it started.
     */
    if (!qi_client_utility || error_context_stack != qi_client_utility_frame || portal == NULL)
        return false;
    switch (qi_utility_node_tag)
    {
        case T_DeclareCursorStmt:
            return starting && portal != qi_utility_output_portal && portal->cplan == NULL &&
                qi_portal_runs_statement(portal, desc, true) &&
                GetPortalByName(((const DeclareCursorStmt *) qi_utility_statement)->portalname) == portal;
        case T_FetchStmt:
            return !starting && qi_portal_runs_statement(portal, desc, false) &&
                GetPortalByName(((const FetchStmt *) qi_utility_statement)->portalname) == portal;
        case T_ExecuteStmt:
            return portal != qi_utility_output_portal && !portal->visible && portal->cplan != NULL &&
                qi_portal_runs_statement(portal, desc, starting) && qi_client_execute_query_string != NULL &&
                strcmp(desc->sourceText, qi_client_execute_query_string) == 0;
        case T_ExplainStmt:
            return portal == qi_utility_output_portal &&
                (desc->sourceText == qi_client_utility_query ||
                 (qi_client_execute_query_string != NULL && desc->sourceText == qi_client_execute_query_string));
        case T_CopyStmt:
            return portal == qi_utility_output_portal && desc->sourceText == qi_client_utility_query &&
                desc->dest != NULL && desc->dest->mydest == DestCopyOut;
        default:
            return false;
    }
}
#endif

/* Query-level instrumentation, which pg_stat_statements and auto_explain read. */
#if PG_VERSION_NUM >= 190000
#define QI_QUERY_INSTRUMENTATION(desc) ((desc)->query_instr)
#define QI_QUERY_INSTRUMENTATION_START(instrumentation) InstrStart(instrumentation)
#define QI_QUERY_INSTRUMENTATION_STOP(instrumentation) InstrStop(instrumentation)
#else
#define QI_QUERY_INSTRUMENTATION(desc) ((desc)->totaltime)
#define QI_QUERY_INSTRUMENTATION_START(instrumentation) InstrStartNode(instrumentation)
#define QI_QUERY_INSTRUMENTATION_STOP(instrumentation) InstrStopNode(instrumentation, 0)
#endif

#if PG_VERSION_NUM >= 180000
#define QI_EXECUTOR_RUN_PROTO(name) \
    static void name(QueryDesc *query_desc, ScanDirection direction, \
                     uint64 count)
#define QI_EXECUTOR_RUN_CALL(function) \
    function(query_desc, direction, count)
#else
#define QI_EXECUTOR_RUN_PROTO(name) \
    static void name(QueryDesc *query_desc, ScanDirection direction, \
                     uint64 count, bool execute_once)
#define QI_EXECUTOR_RUN_CALL(function) \
    function(query_desc, direction, count, execute_once)
#endif

#if !PG_QI_TESTING
/*
 * ReThrowError copies the message strings into ErrorContext but keeps the
 * file, function, domain and message format pointers that CopyErrorData put
 * in the caller's context. An outer handler can free that context before the
 * error is reported, as SPI_finish does with its procedure context, so those
 * strings move to ErrorContext as well.
 */
static void
qi_rethrow_error(ErrorData *error)
{
    if (error->filename != NULL)
        error->filename = MemoryContextStrdup(ErrorContext, error->filename);
    if (error->funcname != NULL)
        error->funcname = MemoryContextStrdup(ErrorContext, error->funcname);
    if (error->domain != NULL)
        error->domain = MemoryContextStrdup(ErrorContext, error->domain);
    if (error->context_domain != NULL)
        error->context_domain = MemoryContextStrdup(ErrorContext, error->context_domain);
    if (error->message_id != NULL)
        error->message_id = MemoryContextStrdup(ErrorContext, error->message_id);
    ReThrowError(error);
}
#endif

static void
qi_executor_start(QueryDesc *query_desc, int eflags)
{
    bool sql_execute = qi_utility_call_depth == 1 &&
        qi_utility_node_tag == T_ExecuteStmt &&
        query_desc != NULL &&
        query_desc->sourceText != NULL &&
        qi_execute_query_string != NULL &&
        strcmp(query_desc->sourceText, qi_execute_query_string) == 0;
    bool context_proven = qi_utility_call_depth == 0 || sql_execute;
    bool outermost = qi_executor_call_depth == 0;

#if !PG_QI_TESTING
    MemoryContext error_memory = CurrentMemoryContext;
    bool client = qi_select_executor_is_client(query_desc, true);
    bool measure = qi_stage_measure && client && query_desc->operation == CMD_SELECT;
    uint64 plan_ns = measure ? qi_stage_take_plan(query_desc->plannedstmt, ActivePortal) : QI_STAGE_MISSING;
    uint64 generation = measure ? qi_stage_generation_id() : 0;
    Oid stage_role = measure ? GetUserId() : InvalidOid;
    Oid stage_session_role = measure ? GetSessionUserId() : InvalidOid;
    List *qualified_query = qi_select_route_start(query_desc);
#endif
    qi_executor_call_depth++;
    PG_TRY();
    {
        qi_lifecycle_executor_start(query_desc, outermost,
                                    context_proven, sql_execute, eflags);
        if (previous_executor_start_hook != NULL)
            previous_executor_start_hook(query_desc, eflags);
        else
            standard_ExecutorStart(query_desc, eflags);
        qi_explain_guard_executor_started(query_desc);
#if !PG_QI_TESTING
        if (measure && !(eflags & EXEC_FLAG_EXPLAIN_ONLY))
            qi_stage_bind_plan(query_desc, plan_ns, generation, stage_role, stage_session_role);
        qi_select_route_started(query_desc, qualified_query, client, eflags);
#endif
    }
    PG_CATCH();
    {
        qi_executor_call_depth--;
#if !PG_QI_TESTING
        qi_select_route_release_native(query_desc);
        if (qi_select_route_enabled() && query_desc != NULL && query_desc->operation == CMD_SELECT)
        {
            ErrorData *error;

            MemoryContextSwitchTo(error_memory);
            error = CopyErrorData();
            FlushErrorState();
            PG_TRY(_start_audit);
            {
                qi_select_route_start_failed(query_desc, client, error->sqlerrcode);
            }
            PG_CATCH(_start_audit);
            {
                MemoryContextSwitchTo(error_memory);
                FlushErrorState();
            }
            PG_END_TRY(_start_audit);
            qi_rethrow_error(error);
        }
#endif
        PG_RE_THROW();
    }
    PG_END_TRY();
    qi_executor_call_depth--;
}

#if !PG_QI_TESTING
#if PG_VERSION_NUM >= 180000
static void
qi_executor_run_internal(QueryDesc *query_desc, ScanDirection direction, uint64 count,
                         bool client, QiStageRun *stage)
#else
static void
qi_executor_run_internal(QueryDesc *query_desc, ScanDirection direction, uint64 count,
                         bool execute_once, bool client, QiStageRun *stage)
#endif
#else
QI_EXECUTOR_RUN_PROTO(qi_executor_run)
#endif
{
#if !PG_QI_TESTING
    QiSelectExecution *previous = qi_select_route_active();
    MemoryContext error_memory = CurrentMemoryContext;
    volatile bool engine_run = false;
#endif

    qi_executor_call_depth++;
    PG_TRY();
    {
        qi_lifecycle_executor_run(query_desc);
#if !PG_QI_TESTING
        /* Provider proposals and materialisation count as part of the run. */
        if (QI_QUERY_INSTRUMENTATION(query_desc) != NULL)
            QI_QUERY_INSTRUMENTATION_START(QI_QUERY_INSTRUMENTATION(query_desc));
        qi_select_route_run(query_desc, direction, count, client,
                            qi_utility_node_tag,
                            query_desc->dest == qi_utility_output_receiver ? qi_utility_output_portal : NULL);
        if (QI_QUERY_INSTRUMENTATION(query_desc) != NULL)
            QI_QUERY_INSTRUMENTATION_STOP(QI_QUERY_INSTRUMENTATION(query_desc));
        engine_run = qi_select_route_engine_enter(query_desc);
        if (stage != NULL)
        {
            qi_stage_routed(stage);
            qi_stage_executor_begin(stage);
        }
#endif
        if (previous_executor_run_hook != NULL)
            QI_EXECUTOR_RUN_CALL(previous_executor_run_hook);
        else
            QI_EXECUTOR_RUN_CALL(standard_ExecutorRun);
#if !PG_QI_TESTING
        if (stage != NULL)
            qi_stage_executor_end(stage, true);
        qi_stage_unwrap(stage);
        if (engine_run)
        {
            engine_run = false;
            qi_select_route_engine_leave();
        }
#endif
    }
    PG_CATCH();
    {
#if !PG_QI_TESTING
        ErrorData *error;
#endif

        qi_executor_call_depth--;
#if !PG_QI_TESTING
        if (stage != NULL)
            qi_stage_executor_end(stage, false);
        qi_stage_unwrap(stage);
        if (engine_run)
            qi_select_route_engine_leave();
#endif
#if !PG_QI_TESTING
        /* Provider cleanup can handle another PostgreSQL error. */
        MemoryContextSwitchTo(error_memory);
        error = CopyErrorData();
        FlushErrorState();
        if (stage != NULL)
            qi_stage_restore_begin(stage);
        PG_TRY(_provider_cleanup);
        {
            qi_select_route_restore(query_desc, previous, client, error->sqlerrcode);
        }
        PG_CATCH(_provider_cleanup);
        {
            MemoryContextSwitchTo(error_memory);
            FlushErrorState();
        }
        PG_END_TRY(_provider_cleanup);
        if (stage != NULL)
            qi_stage_finish(stage, error->sqlerrcode);
        qi_rethrow_error(error);
#else
        PG_RE_THROW();
#endif
    }
    PG_END_TRY();
    qi_executor_call_depth--;
#if !PG_QI_TESTING
    if (stage != NULL)
        qi_stage_restore_begin(stage);
    qi_select_route_restore(query_desc, previous, client, 0);
    if (stage != NULL)
        qi_stage_finish(stage, 0);
#endif
}

#if !PG_QI_TESTING
#if PG_VERSION_NUM >= 180000
#define QI_EXECUTOR_RUN_INTERNAL() qi_executor_run_internal(query_desc, direction, count, client, stage)
#else
#define QI_EXECUTOR_RUN_INTERNAL() qi_executor_run_internal(query_desc, direction, count, execute_once, client, stage)
#endif

QI_EXECUTOR_RUN_PROTO(qi_executor_run)
{
    bool client = qi_select_executor_is_client(query_desc, false);
    QiStageRun *prior_stage = qi_stage_current;
    QiStageRun *stage = NULL;

    if (qi_stage_measure && query_desc->operation == CMD_SELECT &&
        !ScanDirectionIsNoMovement(direction))
    {
        if (client)
            stage = qi_stage_begin(query_desc);
        if (stage == NULL)
            qi_stage_note_started(query_desc);
    }
    if (prior_stage == NULL && stage == NULL)
    {
        QI_EXECUTOR_RUN_INTERNAL();
        return;
    }
    qi_stage_current = stage;
    PG_TRY();
    {
        QI_EXECUTOR_RUN_INTERNAL();
    }
    PG_CATCH();
    {
        /* A restore/logging error also invalidates a successful receipt. */
        qi_stage_finish(stage, geterrcode());
        qi_stage_end(stage);
        qi_stage_current = prior_stage;
        PG_RE_THROW();
    }
    PG_END_TRY();
    qi_stage_end(stage);
    qi_stage_current = prior_stage;
}
#undef QI_EXECUTOR_RUN_INTERNAL
#endif

static void
qi_executor_finish(QueryDesc *query_desc)
{
    qi_executor_call_depth++;
    PG_TRY();
    {
        if (previous_executor_finish_hook != NULL)
            previous_executor_finish_hook(query_desc);
        else
            standard_ExecutorFinish(query_desc);
    }
    PG_FINALLY();
    {
        qi_executor_call_depth--;
    }
    PG_END_TRY();
}

static void
qi_executor_end(QueryDesc *query_desc)
{
    qi_executor_call_depth++;
    PG_TRY();
    {
#if !PG_QI_TESTING
        qi_select_route_end(query_desc);
#endif
        if (previous_executor_end_hook != NULL)
            previous_executor_end_hook(query_desc);
        else
            standard_ExecutorEnd(query_desc);
#if !PG_QI_TESTING
        qi_select_route_release_native(query_desc);
#endif
    }
    PG_FINALLY();
    {
        qi_executor_call_depth--;
        qi_lifecycle_executor_end(query_desc);
    }
    PG_END_TRY();
}

static void
qi_process_utility(PlannedStmt *pstmt, const char *query_string,
                   bool read_only_tree, ProcessUtilityContext context,
                   ParamListInfo params, QueryEnvironment *query_env,
                   DestReceiver *dest, QueryCompletion *qc)
{
    NodeTag saved_utility_node_tag = qi_utility_node_tag;
    const char *saved_execute_query_string = qi_execute_query_string;
    bool reset_receipts = qi_snapshot_utility_resets(pstmt->utilityStmt);
    Node *executed = pstmt->utilityStmt;
#if !PG_QI_TESTING
    Portal saved_output_portal = qi_utility_output_portal;
    DestReceiver *saved_output_receiver = qi_utility_output_receiver;
    bool saved_client_utility = qi_client_utility;
    const char *saved_client_utility_query = qi_client_utility_query;
    const ErrorContextCallback *saved_client_utility_frame = qi_client_utility_frame;
    const char *saved_client_execute_query_string = qi_client_execute_query_string;
    const Node *saved_utility_statement = qi_utility_statement;
#endif

    if (executed != NULL && IsA(executed, ExplainStmt))
    {
        executed = ((ExplainStmt *) executed)->query;
        if (executed != NULL && IsA(executed, Query))
            executed = ((Query *) executed)->utilityStmt;
    }
#if !PG_QI_TESTING
    /* Either protocol runs a client utility through its own portal. */
    qi_client_utility = qi_utility_call_depth == 0 && qi_executor_call_depth == 0 &&
        context == PROCESS_UTILITY_TOPLEVEL && MyBackendType == B_BACKEND && !IsParallelWorker() &&
        ActivePortal != NULL && query_string != NULL && query_string == ActivePortal->sourceText &&
        qi_protocol_runs_portal(ActivePortal);
    qi_client_utility_query = qi_client_utility ? query_string : NULL;
    qi_client_utility_frame = error_context_stack;
    qi_client_execute_query_string = NULL;
    if (qi_client_utility && executed != NULL && IsA(executed, ExecuteStmt))
    {
        PreparedStatement *prepared = FetchPreparedStatement(((ExecuteStmt *) executed)->name, false);

        if (prepared != NULL && prepared->plansource != NULL)
            qi_client_execute_query_string = prepared->plansource->query_string;
    }
    qi_utility_statement = pstmt->utilityStmt;
    qi_utility_output_portal = ActivePortal;
    qi_utility_output_receiver = dest;
#endif

    qi_utility_node_tag = pstmt->utilityStmt == NULL
        ? T_Invalid : nodeTag(pstmt->utilityStmt);
    qi_execute_query_string = NULL;
    if (context == PROCESS_UTILITY_TOPLEVEL &&
        query_string == debug_query_string && executed != NULL && IsA(executed, ExecuteStmt))
    {
        ExecuteStmt *execute = (ExecuteStmt *) executed;
        PreparedStatement *prepared =
            FetchPreparedStatement(execute->name, false);

        if (prepared != NULL && prepared->plansource != NULL)
            qi_execute_query_string = prepared->plansource->query_string;
    }
    qi_utility_call_depth++;
    PG_TRY();
    {
        if (previous_process_utility_hook != NULL)
            previous_process_utility_hook(pstmt, query_string, read_only_tree,
                                          context, params, query_env, dest, qc);
        else
            standard_ProcessUtility(pstmt, query_string, read_only_tree,
                                    context, params, query_env, dest, qc);
    }
    PG_FINALLY();
    {
        qi_utility_call_depth--;
        qi_utility_node_tag = saved_utility_node_tag;
        qi_execute_query_string = saved_execute_query_string;
#if !PG_QI_TESTING
        qi_client_utility = saved_client_utility;
        qi_client_utility_query = saved_client_utility_query;
        qi_client_utility_frame = saved_client_utility_frame;
        qi_client_execute_query_string = saved_client_execute_query_string;
        qi_utility_statement = saved_utility_statement;
        qi_utility_output_portal = saved_output_portal;
        qi_utility_output_receiver = saved_output_receiver;
#endif
    }
    PG_END_TRY();

    qi_snapshot_handle_utility(reset_receipts);
#if !PG_QI_TESTING
    if (reset_receipts)
    {
        qi_select_route_reset();
        if (qi_stage_measure)
            qi_stage_reset();
    }
#endif
}

void
qi_context_init_hooks(void)
{
    qi_lifecycle_init();
    previous_executor_start_hook = ExecutorStart_hook;
    previous_executor_run_hook = ExecutorRun_hook;
    previous_executor_finish_hook = ExecutorFinish_hook;
    previous_executor_end_hook = ExecutorEnd_hook;
    previous_process_utility_hook = ProcessUtility_hook;

    ExecutorStart_hook = qi_executor_start;
    ExecutorRun_hook = qi_executor_run;
    ExecutorFinish_hook = qi_executor_finish;
    ExecutorEnd_hook = qi_executor_end;
    ProcessUtility_hook = qi_process_utility;
}

void
qi_context_fini_hooks(void)
{
    if (ExecutorStart_hook == qi_executor_start)
        ExecutorStart_hook = previous_executor_start_hook;
    if (ExecutorRun_hook == qi_executor_run)
        ExecutorRun_hook = previous_executor_run_hook;
    if (ExecutorFinish_hook == qi_executor_finish)
        ExecutorFinish_hook = previous_executor_finish_hook;
    if (ExecutorEnd_hook == qi_executor_end)
        ExecutorEnd_hook = previous_executor_end_hook;
    if (ProcessUtility_hook == qi_process_utility)
        ProcessUtility_hook = previous_process_utility_hook;
    qi_lifecycle_fini();
}

bool
qi_context_inside_executor(void)
{
    return qi_executor_call_depth > 0;
}

bool
qi_context_client_plan(int planner_depth, const char *query_string)
{
    bool sql_execute = qi_utility_call_depth == 1 &&
        qi_utility_node_tag == T_ExecuteStmt &&
        query_string == qi_execute_query_string;

    return MyBackendType == B_BACKEND &&
        !IsParallelWorker() &&
        query_string != NULL &&
        (query_string == debug_query_string || sql_execute) &&
        planner_depth == 1 &&
        qi_executor_call_depth == 0 &&
        (qi_utility_call_depth == 0 || sql_execute);
}

bool
qi_context_proven_for_routing(bool planner_hook_outermost, int planner_depth,
                              const char *query_string)
{
    return qi_context_client_plan(planner_depth, query_string) &&
        planner_hook_outermost &&
        ExecutorStart_hook == qi_executor_start &&
        ExecutorRun_hook == qi_executor_run &&
        ExecutorFinish_hook == qi_executor_finish &&
        ExecutorEnd_hook == qi_executor_end &&
        ProcessUtility_hook == qi_process_utility;
}

bool
qi_context_carrier_allowed(const char *query_string)
{
#if !PG_QI_TESTING
    if (query_string == NULL || qi_executor_call_depth != 0 || MyBackendType != B_BACKEND ||
        IsParallelWorker())
        return false;
    /* Simple Query and Bind plan the client's statement under its own text. */
    if (qi_utility_call_depth == 0)
        return query_string == debug_query_string;
    if (qi_utility_call_depth != 1 || !qi_client_utility)
        return false;
    if (qi_utility_node_tag == T_ExecuteStmt ||
        (qi_utility_node_tag == T_ExplainStmt && qi_client_execute_query_string != NULL))
        return query_string == qi_client_execute_query_string;
    return qi_utility_node_tag == T_DeclareCursorStmt && query_string == qi_client_utility_query;
#else
    if (query_string == NULL || qi_executor_call_depth != 0)
        return false;
    if (qi_utility_call_depth == 1 &&
        (qi_utility_node_tag == T_ExecuteStmt ||
         (qi_utility_node_tag == T_ExplainStmt && qi_execute_query_string != NULL)))
        return query_string == qi_execute_query_string;
    return query_string == debug_query_string &&
        (qi_utility_call_depth == 0 ||
         (qi_utility_call_depth == 1 && qi_utility_node_tag == T_DeclareCursorStmt));
#endif
}

bool
qi_context_nested_carrier_allowed(const char *query_string)
{
    return MyBackendType == B_BACKEND && !IsParallelWorker() &&
        query_string != NULL && (qi_executor_call_depth != 0 || qi_utility_call_depth != 0);
}
