/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#include "postgres.h"

#include "executor/executor.h"
#include "fmgr.h"
#include "miscadmin.h"
#include "nodes/extensible.h"
#include "nodes/nodeFuncs.h"
#include "nodes/value.h"
#include "pg_qi/qi_pgss_context.h"
#include "pg_qi/qi_select_route_provider_internal.h"
#include "pg_qi/qi_stage_timing.h"
#include "pg_qi/qi_select_route_site_internal.h"
#include "utils/memutils.h"

typedef struct QiSelectPlanState
{
    CustomScanState scan;
    CustomScan plan;
    QiSelectExecution *execution;
} QiSelectPlanState;

static Node *qi_select_unexpected_carrier(CustomScan *plan);
unsigned int qi_select_provider_depth;
static planner_hook_type qi_select_downstream_planner;

/*
 * The native PlannedStmt that an executor runs in place of its carrier plan.
 * It lives in its own context, which is deleted once the executor has ended:
 * a SQL function starts its executor on every call in a context that lasts as
 * long as the calling query, so a copy left there would accumulate.
 */
typedef struct QiSelectNative
{
    const QueryDesc *desc;
    PlannedStmt *carrier;
    PlannedStmt *native;
    MemoryContext context;
    struct QiSelectNative *next;
    MemoryContextCallback cleanup;
} QiSelectNative;

static QiSelectNative *qi_select_natives;

static const CustomScanMethods qi_select_carrier_methods = {
    .CustomName = "PgQiLocalSelect",
    .CreateCustomScanState = qi_select_unexpected_carrier
};

bool
qi_select_provider_current(const QiSelectProvider *provider)
{
    return provider->version == QI_SELECT_PROVIDER_VERSION && provider->size == sizeof(*provider) &&
        provider->postgres_version == PG_VERSION_NUM &&
        qi_select_build_named(provider->name) &&
        qi_select_build_named(provider->engine) &&
        qi_select_build_named(provider->build) &&
        qi_select_build_named(provider->engine_build) &&
        qi_select_build_named(provider->attestation) &&
        provider->adopt != NULL && provider->next != NULL && provider->close != NULL &&
        provider->planner_compatible != NULL &&
        provider->planner_compatible(qi_select_downstream_planner);
}

/*
 * The engine of a provider that declares this custom scan as its own. A
 * provider whose planner pg_qi does not call is not current, and so takes no
 * candidates, but its own planner integration still runs plans in its engine.
 */
static const char *
qi_select_custom_scan_engine(const Plan *plan, const QiSelectProvider *providers)
{
    const char *name;
    const QiSelectProvider *provider;

    if (!IsA(plan, CustomScan))
        return NULL;
    name = ((const CustomScan *) plan)->methods->CustomName;
    for (provider = providers; provider != NULL; provider = provider->next_provider)
    {
        if (provider->size < offsetof(QiSelectProvider, postgres_version))
            break;
        if (provider->version != QI_SELECT_PROVIDER_VERSION || provider->size != sizeof(*provider) ||
            provider->postgres_version != PG_VERSION_NUM || !qi_select_build_named(provider->engine) ||
            provider->engine_scans == NULL)
            continue;
        for (const char *const *scan = provider->engine_scans; *scan != NULL; scan++)
            if (strcmp(*scan, name) == 0)
                return provider->engine;
    }
    return NULL;
}

typedef struct QiSelectEngineScan
{
    const QiSelectProvider *providers;
    const char *engine;
} QiSelectEngineScan;

static bool
qi_select_engine_scan(PlanState *state, void *context)
{
    QiSelectEngineScan *found = context;

    found->engine = qi_select_custom_scan_engine(state->plan, found->providers);
    return found->engine != NULL || planstate_tree_walker(state, qi_select_engine_scan, context);
}

/* The same search over a plan that has no executor state yet. */
static const char *
qi_select_plan_engine(const Plan *plan, const QiSelectProvider *providers)
{
    const List *children = NIL;
    const char *engine;
    ListCell *cell;

    if (plan == NULL)
        return NULL;
    if ((engine = qi_select_custom_scan_engine(plan, providers)) != NULL)
        return engine;
    switch (nodeTag(plan))
    {
        case T_Append:
            children = ((const Append *) plan)->appendplans;
            break;
        case T_MergeAppend:
            children = ((const MergeAppend *) plan)->mergeplans;
            break;
        case T_BitmapAnd:
            children = ((const BitmapAnd *) plan)->bitmapplans;
            break;
        case T_BitmapOr:
            children = ((const BitmapOr *) plan)->bitmapplans;
            break;
        case T_SubqueryScan:
            return qi_select_plan_engine(((const SubqueryScan *) plan)->subplan, providers);
        case T_CustomScan:
            children = ((const CustomScan *) plan)->custom_plans;
            break;
        default:
            break;
    }
    foreach(cell, children)
        if ((engine = qi_select_plan_engine(lfirst(cell), providers)) != NULL)
            return engine;
    if ((engine = qi_select_plan_engine(plan->lefttree, providers)) != NULL)
        return engine;
    return qi_select_plan_engine(plan->righttree, providers);
}

const char *
qi_select_route_planned_engine(const PlannedStmt *planned)
{
    const QiSelectProvider *providers = *find_rendezvous_variable(QI_SELECT_PROVIDERS_SLOT);
    const char *engine;
    ListCell *cell;

    if (providers == NULL || planned == NULL)
        return NULL;
    if ((engine = qi_select_plan_engine(planned->planTree, providers)) != NULL)
        return engine;
    foreach(cell, planned->subplans)
        if ((engine = qi_select_plan_engine(lfirst(cell), providers)) != NULL)
            return engine;
    return NULL;
}

static bool
qi_select_unrecognised_scan(PlanState *state, void *context)
{
    const QiSelectProvider *const *providers = context;

    if (IsA(state->plan, CustomScan) &&
        ((const CustomScan *) state->plan)->methods != &qi_select_carrier_methods &&
        qi_select_custom_scan_engine(state->plan, *providers) == NULL)
        return true;
    return planstate_tree_walker(state, qi_select_unrecognised_scan, context);
}

/*
 * The engine of a plan that no provider runs for pg_qi. A custom scan that no
 * registration of this interface version declares, such as that of a provider
 * without a registration, can run the plan in an engine pg_qi cannot name.
 */
const char *
qi_select_native_engine(PlanState *planstate)
{
    const QiSelectProvider *providers = *find_rendezvous_variable(QI_SELECT_PROVIDERS_SLOT);

    return qi_select_unrecognised_scan(planstate, &providers) ? "unknown" : "postgresql";
}

/* The engine of a provider whose own planner integration already runs this plan. */
const char *
qi_select_downstream_engine(PlanState *planstate)
{
    QiSelectEngineScan found = {*find_rendezvous_variable(QI_SELECT_PROVIDERS_SLOT), NULL};

    if (found.providers != NULL)
        (void) qi_select_engine_scan(planstate, &found);
    return found.engine;
}

bool
qi_select_accepts_native_plan(bool *any_current)
{
    const QiSelectProvider *provider = *find_rendezvous_variable(QI_SELECT_PROVIDERS_SLOT);

    *any_current = false;
    for (; provider != NULL; provider = provider->next_provider)
    {
        if (provider->size < offsetof(QiSelectProvider, postgres_version))
            break;
        if (qi_select_provider_current(provider))
        {
            *any_current = true;
            if (provider->attests_native_plan)
                return true;
        }
    }
    return false;
}

List *
qi_select_route_capture(Query *parse, bool planning_with_params, bool nested)
{
    const QiSelectProvider *provider;
    List *providers = NIL;
    List *captured;
    bool carrier_supported = !nested;
    QiSelectMonitorProfile monitor = qi_pgss_profile();

    if (monitor == QI_MONITOR_UNSUPPORTED || qi_select_provider_depth != 0 ||
        parse == NULL || parse->commandType != CMD_SELECT || parse->hasModifyingCTE ||
        parse->rowMarks != NIL)
        return NIL;
    if (qi_pgss_verified(monitor) && parse->queryId == 0)
        return NIL;
    /* PL/pgSQL evaluates such a nested query as a simple expression and needs its Result root. */
    if (nested && parse->rtable == NIL)
        return NIL;

    provider = *find_rendezvous_variable(QI_SELECT_PROVIDERS_SLOT);
    for (; provider != NULL; provider = provider->next_provider)
    {
        if (provider->size < offsetof(QiSelectProvider, postgres_version))
            break;
        if (qi_select_provider_current(provider) && qi_pgss_provider_matches(provider))
        {
            if (nested && provider->nested_carrier != NULL && provider->nested_carrier(parse))
                carrier_supported = true;
            providers = lappend(providers,
                                list_make4(makeString(pstrdup(provider->name)),
                                           makeString(pstrdup(provider->build)),
                                           makeString(pstrdup(provider->engine_build)),
                                           makeString(pstrdup(provider->attestation))));
        }
    }
    if (!carrier_supported || providers == NIL)
        return NIL;
    captured = list_make3(copyObject(parse), providers, makeBoolean(planning_with_params));
    if (qi_pgss_verified(monitor))
        captured = lappend(captured, makeInteger(monitor));
    return captured;
}

void
qi_select_route_attach(List *captured, PlannedStmt *native)
{
    CustomScan *carrier;
    Plan *plan;

    if (captured == NIL || native == NULL || native->commandType != CMD_SELECT ||
        native->planTree == NULL)
        return;
    if (!qi_pgss_plan_matches(qi_pgss_carrier_profile(captured),
                              linitial_node(Query, captured), native))
        return;
    /*
     * A plan outside every calibrated window could only end in profile_unknown,
     * after its executor had paid for the carrier, the inspection and a site
     * reservation. It keeps no carrier, and its receipt says uncalibrated.
     */
    if (!qi_select_calibrated_native(native->planTree))
        return;

    /*
     * Only carry the analyzed query across cached planning and Bind. The
     * original tree is restored before PostgreSQL initialises the executor.
     * Portal code can inspect the original result descriptor and scrollability
     * before ExecutorStart.
     */
    plan = native->planTree;
    carrier = makeNode(CustomScan);
    carrier->methods = &qi_select_carrier_methods;
    carrier->scan.plan.plan_node_id = plan->plan_node_id;
    carrier->scan.plan.targetlist = plan->targetlist;
    carrier->scan.plan.startup_cost = plan->startup_cost;
    carrier->scan.plan.total_cost = plan->total_cost;
    carrier->scan.plan.plan_rows = plan->plan_rows;
    carrier->scan.plan.plan_width = plan->plan_width;
    if (ExecSupportsBackwardScan(plan))
        carrier->flags |= CUSTOMPATH_SUPPORT_BACKWARD_SCAN;
    carrier->custom_plans = list_make1(plan);
    carrier->custom_private = captured;
    native->planTree = &carrier->scan.plan;
}

static void
qi_select_forget_native(void *arg)
{
    QiSelectNative **entry;

    for (entry = &qi_select_natives; *entry != NULL; entry = &(*entry)->next)
        if (*entry == arg)
        {
            *entry = (*entry)->next;
            break;
        }
}

static QiSelectNative *
qi_select_find_native(const QueryDesc *desc)
{
    for (QiSelectNative *native = qi_select_natives; native != NULL; native = native->next)
        if (native->desc == desc && native->native == desc->plannedstmt)
            return native;
    return NULL;
}

List *
qi_select_route_start(QueryDesc *desc)
{
    CustomScan *carrier;
    MemoryContext context;
    QiSelectNative *native;

    if (desc == NULL || desc->plannedstmt == NULL || desc->plannedstmt->planTree == NULL ||
        !IsA(desc->plannedstmt->planTree, CustomScan))
        return NULL;
    carrier = (CustomScan *) desc->plannedstmt->planTree;
    if (carrier->methods != &qi_select_carrier_methods)
        return NULL;

    context = AllocSetContextCreate(CurrentMemoryContext, "pg_qi native plan", ALLOCSET_SMALL_SIZES);
    native = MemoryContextAllocZero(context, sizeof(*native));
    native->native = MemoryContextAlloc(context, sizeof(PlannedStmt));
    *native->native = *desc->plannedstmt;
    native->native->planTree = (Plan *) linitial(carrier->custom_plans);
    native->desc = desc;
    native->carrier = desc->plannedstmt;
    native->context = context;
    native->cleanup.func = qi_select_forget_native;
    native->cleanup.arg = native;
    MemoryContextRegisterResetCallback(context, &native->cleanup);
    native->next = qi_select_natives;
    qi_select_natives = native;
    desc->plannedstmt = native->native;
    return carrier->custom_private;
}

/* Once the executor has ended or failed to start, its QueryDesc gets the carrier plan back. */
void
qi_select_route_release_native(QueryDesc *desc)
{
    QiSelectNative *native = qi_select_find_native(desc);

    if (native == NULL)
        return;
    desc->plannedstmt = native->carrier;
    /* The reset callback unlinks the entry. */
    MemoryContextDelete(native->context);
}

void
qi_select_release(QiSelectExecution *execution)
{
    void *cursor = execution->cursor;
    void *lease = execution->lease;
    bool measure = qi_stage_current != NULL &&
        (cursor != NULL || lease != NULL || execution->proposal_memory != NULL);

    if (measure)
        qi_stage_cleanup_begin(execution->desc);
    execution->cursor = NULL;
    execution->lease = NULL;
    qi_select_provider_depth++;
    PG_TRY();
    {
        if (cursor != NULL)
            execution->provider->close(cursor);
    }
    PG_FINALLY();
    {
        /* A failed close still returns the capacity lease and the proposal memory. */
        PG_TRY(_lease);
        {
            if (lease != NULL)
                execution->calibration->release(lease);
        }
        PG_FINALLY(_lease);
        {
            qi_select_provider_depth--;
            if (execution->proposal_memory != NULL)
            {
                MemoryContext memory = execution->proposal_memory;

                execution->proposal_memory = NULL;
                MemoryContextDelete(memory);
            }
        }
        PG_END_TRY(_lease);
    }
    PG_END_TRY();
    if (measure)
        qi_stage_cleanup_end(execution->desc);
}

bool
qi_select_planner_attested(const QiSelectExecution *execution, const QiSelectProvider *provider)
{
    ListCell *cell;

    if (execution->query == NULL)
        return provider->attests_native_plan;
    foreach(cell, execution->planned_providers)
    {
        const List *identity = lfirst_node(List, cell);

        if (strcmp(strVal(linitial(identity)), provider->name) == 0 &&
            strcmp(strVal(lsecond(identity)), provider->build) == 0 &&
            strcmp(strVal(lthird(identity)), provider->engine_build) == 0 &&
            strcmp(strVal(lfourth(identity)), provider->attestation) == 0)
            return true;
    }
    return false;
}

static TupleTableSlot *
qi_select_next_row(PlanState *state)
{
    QiSelectExecution *execution = ((QiSelectPlanState *) state)->execution;
    MemoryContext previous;
    bool row = false;

    Assert(execution != NULL && execution->desc->planstate == state);
    CHECK_FOR_INTERRUPTS();
    ExecClearTuple(execution->slot);
    MemoryContextReset(execution->row_memory);
    if (execution->exhausted)
        return execution->slot;

    previous = MemoryContextSwitchTo(execution->row_memory);
    qi_select_provider_depth++;
    PG_TRY();
    {
        row = execution->provider->next(execution->cursor, execution->slot,
                                        state->state->es_direction);
        if (execution->provider->scan_count != NULL)
            execution->receipt.initialized_scans = execution->provider->scan_count(execution->cursor);
    }
    PG_FINALLY();
    {
        qi_select_provider_depth--;
        MemoryContextSwitchTo(previous);
    }
    PG_END_TRY();

    if (row)
        return ExecStoreVirtualTuple(execution->slot);
    if (!execution->rewindable)
    {
        execution->exhausted = true;
        qi_select_release(execution);
    }
    return execution->slot;
}

static void
qi_select_rewind(CustomScanState *state)
{
    QiSelectExecution *execution = ((QiSelectPlanState *) state)->execution;
    bool rewound = false;

    CHECK_FOR_INTERRUPTS();
    if (execution->rewindable && execution->cursor != NULL && qi_pgss_execution_matches(execution))
    {
        qi_select_provider_depth++;
        PG_TRY();
        {
            rewound = execution->provider->rewind(execution->cursor);
        }
        PG_FINALLY();
        {
            qi_select_provider_depth--;
        }
        PG_END_TRY();
    }
    if (!rewound)
        ereport(ERROR, (errcode(ERRCODE_INVALID_CURSOR_STATE),
                        errmsg("SELECT provider cannot rewind this portal")));
}

static void
qi_select_end_state(CustomScanState *state)
{
    QiSelectExecution *execution = ((QiSelectPlanState *) state)->execution;

    ExecEndNode(execution->native_planstate);
}

static const CustomExecMethods qi_select_exec_methods = {
    .CustomName = "pg_qi SELECT",
    .EndCustomScan = qi_select_end_state,
    .ReScanCustomScan = qi_select_rewind,
};

void
qi_select_resume(QiSelectExecution *execution, const QiSelectRequest *request)
{
    bool ready = true;

    if (execution->provider->begin_run != NULL)
    {
        qi_select_provider_depth++;
        PG_TRY();
        {
            ready = execution->provider->begin_run(execution->cursor, request);
        }
        PG_FINALLY();
        {
            qi_select_provider_depth--;
        }
        PG_END_TRY();
    }
    if (!ready)
        ereport(ERROR, (errcode(ERRCODE_INVALID_CURSOR_STATE),
                        errmsg("SELECT provider cannot resume this portal")));
}

void
qi_select_install_state(QiSelectExecution *execution)
{
    QueryDesc *desc = execution->desc;
    MemoryContext previous = MemoryContextSwitchTo(desc->estate->es_query_cxt);
    QiSelectPlanState *state = palloc0(sizeof(*state));
    PlanState *root = &state->scan.ss.ps;

    /* ExecutorRewind must reach the selected provider between runs. */
    NodeSetTag(&state->scan, T_CustomScanState);
    NodeSetTag(&state->plan, T_CustomScan);
    state->plan.methods = &qi_select_carrier_methods;
    state->scan.methods = &qi_select_exec_methods;
    state->scan.custom_ps = list_make1(desc->planstate);
    state->scan.ss.ss_ScanTupleSlot = execution->slot;
    state->execution = execution;
    root->plan = &state->plan.scan.plan;
    root->state = desc->estate;
    root->ps_ResultTupleDesc = desc->tupDesc;
    root->ps_ResultTupleSlot = execution->slot;
    ExecSetExecProcNode(root, qi_select_next_row);
    execution->native_planstate = desc->planstate;
    execution->native_junk_filter = desc->estate->es_junkFilter;
    desc->planstate = root;
    /* The provider already emitted exactly the visible result descriptor. */
    desc->estate->es_junkFilter = NULL;
    MemoryContextSwitchTo(previous);
}

static Node *
qi_select_unexpected_carrier(CustomScan *plan)
{
    (void) plan;
    elog(ERROR, "SELECT carrier reached the executor without its original plan");
    return NULL;
}

void
qi_select_serial_native(QueryDesc *desc)
{
    QiSelectNative *native = qi_select_find_native(desc);
    PlannedStmt *serial_plan =
        MemoryContextAlloc(desc->estate->es_query_cxt, sizeof(*serial_plan));

    *serial_plan = *desc->plannedstmt;
    serial_plan->parallelModeNeeded = false;
    desc->plannedstmt = serial_plan;
    if (native != NULL)
        native->native = serial_plan;
}

void
qi_select_provider_init(planner_hook_type downstream)
{
    qi_select_downstream_planner = downstream;
    qi_select_site_init();
    RegisterCustomScanMethods(&qi_select_carrier_methods);
}
