/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: Apache-2.0
 */

#include "postgres.h"

#include <math.h>

#include "access/htup_details.h"
#include "access/xact.h"
#include "catalog/pg_aggregate.h"
#include "catalog/pg_class.h"
#include "catalog/pg_proc.h"
#include "executor/executor.h"
#include "fmgr.h"
#include "miscadmin.h"
#include "nodes/extensible.h"
#include "nodes/nodeFuncs.h"
#include "nodes/value.h"
#include "optimizer/optimizer.h"
#include "pg_qi/qi_decision_v2.h"
#include "pg_qi/qi_loaded_build_id.h"
#include "pg_qi/qi_select_route.h"
#include "portability/instr_time.h"
#include "tcop/pquery.h"
#include "utils/guc.h"
#include "utils/lsyscache.h"
#include "utils/memutils.h"
#include "utils/snapmgr.h"
#include "utils/syscache.h"
#include "utils/timeout.h"
#include "utils/timestamp.h"
#include "utils/typcache.h"

struct QiSelectExecution
{
    QueryDesc *desc;
    Query *query;
    List *planned_providers;
    List *external_parameters;
    QiSelectExecution *next;
    MemoryContextCallback cleanup;
    Oid startup_role;
    Oid startup_session_role;
    int flags;
    bool planning_with_params;
    bool evaluated;
    bool eligible;
    bool safe;
    bool exhausted;
    bool client_started;
    bool reported;
    bool report_run;
    bool top_level_run;
    bool resumable;
    bool rewindable;
    unsigned int proposals;
    /* Site reservations attempted, whether or not a proposal followed. */
    unsigned int attempts;
    /* The engine that runs the native plan: unknown when a custom scan in it belongs to no registered provider. */
    const char *native_engine;
    QiGateState benefit;
    const char *reason;
    QiSelectInvocation invocation;
    uint32 request_context;
    uint64 plan_fingerprint;
    uint64 native_structure;
    bool workload_measured;
    QiBenefitWorkload workload;
    const char *benefit_evidence;

    const QiSelectProvider *provider;
    const QiSelectCalibration *calibration;
    const void *plan_token;
    QiSelectProviderReceipt receipt;
    QiSelectDelivery delivery;
    uint32 contexts;
    Snapshot snapshot;
    CommandId snapshot_command_id;
    void *lease;
    void *cursor;
    MemoryContext proposal_memory;

    TupleTableSlot *slot;
    MemoryContext row_memory;
    PlanState *native_planstate;
    JunkFilter *native_junk_filter;
};

typedef struct QiSelectPlanState
{
    CustomScanState scan;
    CustomScan plan;
    QiSelectExecution *execution;
} QiSelectPlanState;

typedef struct QiSelectProposal
{
    QiSelectExecution *execution;
    const QiSelectRequest *request;
    QiSelectResources grant;
    instr_time started;
    bool voted;
    bool approved;
} QiSelectProposal;

static Node *qi_select_unexpected_carrier(CustomScan *plan);
static QiSelectExecution *qi_select_executions;

/* The version of the receipt's fields and reason codes. */
#define QI_SELECT_RECEIPT_VERSION 1
static int qi_select_receipt_version = QI_SELECT_RECEIPT_VERSION;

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
static unsigned int qi_select_provider_depth;
typedef struct QiSelectCapacityFailure
{
    const QiSelectProvider *provider;
    const QiSelectCalibration *site;
    uint64 plan_fingerprint;
    uint64 runtime_identity;
    uint64 source_rows;
    uint64 source_bytes;
    uint64 memory_bytes;
    uint64 spill_bytes;
    uint64 concurrent_queries;
    TimestampTz retry_at;
} QiSelectCapacityFailure;

static QiSelectCapacityFailure qi_select_capacity_failures[4];
static unsigned int qi_select_next_failure;
static planner_hook_type qi_select_downstream_planner;
static uint64 qi_select_route_sequence;
static char qi_select_route_receipt[1200] = "none";
static char *qi_select_route_placeholder;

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
static char qi_select_postgres_build[QI_BUILD_ID_CAPACITY];
static char qi_select_router_build[QI_BUILD_ID_CAPACITY];

static const CustomScanMethods qi_select_carrier_methods = {
    .CustomName = "PgQiLocalSelect",
    .CreateCustomScanState = qi_select_unexpected_carrier
};

static void
qi_select_route_state(const char *state)
{
    strlcpy(qi_select_route_receipt, state, sizeof(qi_select_route_receipt));
}

static bool
qi_select_calibration_current(const QiSelectCalibration *site)
{
    TimestampTz now = GetCurrentTimestamp();

    return !TIMESTAMP_NOT_FINITE(site->valid_from) && !TIMESTAMP_NOT_FINITE(site->expires_at) &&
        now >= site->valid_from && now < site->expires_at;
}

static bool
qi_select_build_named(const char *build)
{
    return build != NULL && build[0] != '\0' && build[strspn(build, "0")] != '\0';
}

static bool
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
static const char *
qi_select_native_engine(PlanState *planstate)
{
    const QiSelectProvider *providers = *find_rendezvous_variable(QI_SELECT_PROVIDERS_SLOT);

    return qi_select_unrecognised_scan(planstate, &providers) ? "unknown" : "postgresql";
}

/* The engine of a provider whose own planner integration already runs this plan. */
static const char *
qi_select_downstream_engine(PlanState *planstate)
{
    QiSelectEngineScan found = {*find_rendezvous_variable(QI_SELECT_PROVIDERS_SLOT), NULL};

    if (found.providers != NULL)
        (void) qi_select_engine_scan(planstate, &found);
    return found.engine;
}

static bool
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

static bool
qi_select_calibration_matches(const QiSelectCalibration *site, const QiSelectProvider *provider)
{
    return site->postgres_version == PG_VERSION_NUM &&
        site->provider_abi_version == QI_SELECT_PROVIDER_VERSION &&
        site->reserve != NULL && site->observe != NULL && site->release != NULL &&
        site->windows != NULL && site->window_count != 0 &&
        site->postgres_build != NULL && site->pg_qi_build != NULL &&
        site->provider_name != NULL && site->provider_build != NULL &&
        site->engine_build != NULL && site->attestation != NULL &&
        strcmp(site->postgres_build, qi_select_postgres_build) == 0 &&
        strcmp(site->pg_qi_build, qi_select_router_build) == 0 &&
        strcmp(site->provider_name, provider->name) == 0 &&
        strcmp(site->provider_build, provider->build) == 0 &&
        strcmp(site->engine_build, provider->engine_build) == 0 &&
        strcmp(site->attestation, provider->attestation) == 0 &&
        qi_select_calibration_current(site);
}

List *
qi_select_route_capture(Query *parse, bool planning_with_params, bool nested)
{
    const QiSelectProvider *provider;
    List *providers = NIL;
    bool carrier_supported = !nested;

    if (qi_select_provider_depth != 0 || parse == NULL || parse->commandType != CMD_SELECT || parse->hasModifyingCTE ||
        parse->rowMarks != NIL)
        return NIL;
    /* PL/pgSQL evaluates such a nested query as a simple expression and needs its Result root. */
    if (nested && parse->rtable == NIL)
        return NIL;

    provider = *find_rendezvous_variable(QI_SELECT_PROVIDERS_SLOT);
    for (; provider != NULL; provider = provider->next_provider)
    {
        if (provider->size < offsetof(QiSelectProvider, postgres_version))
            break;
        if (qi_select_provider_current(provider))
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
    return list_make3(copyObject(parse), providers, makeBoolean(planning_with_params));
}

/*
 * Whether a window of a registered calibration could hold a plan with this
 * native cost and row estimate. These are the only workload axes known when
 * the plan is made; the router and the site check the others at execution.
 * With no calibration registered, execution records the refusal itself.
 */
static bool qi_select_estimate_ceil(double value, uint64 *estimate);

static bool
qi_select_calibrated_native(const Plan *plan)
{
    const QiSelectCalibration *site = *find_rendezvous_variable(QI_SELECT_CALIBRATIONS_SLOT);
    uint64 startup;
    uint64 total;
    uint64 rows;
    bool registered = false;

    if (plan == NULL || !qi_select_estimate_ceil(plan->startup_cost * 1000, &startup) ||
        !qi_select_estimate_ceil(plan->total_cost * 1000, &total) ||
        !qi_select_estimate_ceil(plan->plan_rows, &rows))
        return true;
    for (; site != NULL; site = site->next_calibration)
    {
        if (site->size < offsetof(QiSelectCalibration, postgres_version))
            break;
        if (site->version != QI_SELECT_CALIBRATION_VERSION || site->size != sizeof(*site))
            continue;
        registered = true;
        for (unsigned int i = 0; site->windows != NULL && i < site->window_count; i++)
        {
            const QiBenefitWindow *window = &site->windows[i];

            if (window->version == QI_BENEFIT_WORKLOAD_VERSION && window->evidence_id != NULL &&
                *window->evidence_id != '\0' && window->training_samples != 0 &&
                startup >= window->lower[QI_BENEFIT_NATIVE_STARTUP_MILLICOST] &&
                startup <= window->upper[QI_BENEFIT_NATIVE_STARTUP_MILLICOST] &&
                total >= window->lower[QI_BENEFIT_NATIVE_TOTAL_MILLICOST] &&
                total <= window->upper[QI_BENEFIT_NATIVE_TOTAL_MILLICOST] &&
                rows >= window->lower[QI_BENEFIT_NATIVE_ROWS] && rows <= window->upper[QI_BENEFIT_NATIVE_ROWS])
                return true;
        }
    }
    return !registered;
}

void
qi_select_route_attach(List *captured, PlannedStmt *native)
{
    CustomScan *carrier;
    Plan *plan;

    if (captured == NIL || native == NULL || native->commandType != CMD_SELECT ||
        native->planTree == NULL)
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

static void
qi_select_release(QiSelectExecution *execution)
{
    void *cursor = execution->cursor;
    void *lease = execution->lease;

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
    /*
     * A plan without a carrier runs natively unless a current provider attests
     * native plans. An uncalibrated plan has no carrier, and no provider that
     * attests native plans is asked for it either.
     */
    if (desc->estate == NULL || desc->planstate == NULL ||
        (downstream = qi_select_downstream_engine(desc->planstate)) != NULL ||
        (captured == NIL && (!qi_select_accepts_native_plan(&any_current) ||
                             (desc->plannedstmt != NULL &&
                              !qi_select_calibrated_native(desc->plannedstmt->planTree)))))
    {
        const char *reason = !any_current ? "provider" :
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

/* Recording the client's receipt cannot fail. */
static void
qi_select_note_failure(bool outermost, int sqlstate, const char *stage, const char *reason,
                       const char *provider)
{
    if (outermost)
    {
        char receipt[256];

        snprintf(receipt, sizeof(receipt), "failed;stage=%s;sqlstate=%s;reason=%s;provider=%s",
                 stage, unpack_sql_state(sqlstate), reason, provider);
        qi_select_route_state(receipt);
    }
}

/* The trace is a log call, which a hook can make fail. */
static void
qi_select_trace_failure(bool outermost, int sqlstate, const char *stage, const char *reason,
                        const char *provider, bool committed)
{
    elog(DEBUG1, "pg_qi %sSELECT failed stage=%s sqlstate=%s provider=%s committed=%s reason=%s",
         outermost ? "" : "nested ", stage, unpack_sql_state(sqlstate), provider,
         committed ? "on" : "off", reason);
}

static void
qi_select_record_failure(bool outermost, int sqlstate, const char *stage, const char *reason,
                         const char *provider, bool committed)
{
    qi_select_note_failure(outermost, sqlstate, stage, reason, provider);
    qi_select_trace_failure(outermost, sqlstate, stage, reason, provider, committed);
}

void
qi_select_route_start_failed(QueryDesc *desc, bool outermost, int sqlstate)
{
    if (qi_select_provider_depth == 0 && !qi_select_route_inside_engine() && desc != NULL &&
        desc->operation == CMD_SELECT && qi_select_route_enabled())
        qi_select_record_failure(outermost, sqlstate, "start", "executor", "none", false);
}

static bool
qi_select_same_snapshot(const QiSelectRequest *request)
{
    return request->snapshot != NULL && ActiveSnapshotSet() &&
        request->snapshot == GetActiveSnapshot() && IsMVCCSnapshot(request->snapshot) &&
        request->snapshot_command_id == request->snapshot->curcid &&
        request->command_id == GetCurrentCommandId(false) &&
        request->role == GetUserId() && request->session_role == GetSessionUserId() &&
        request->database == MyDatabaseId && request->isolation_level == XactIsoLevel;
}

static bool
qi_select_within_grant(const QiSelectResources *use, const QiSelectResources *grant)
{
    return use->memory_bytes > 0 &&
        use->memory_bytes <= grant->memory_bytes &&
        use->spill_bytes <= grant->spill_bytes &&
        use->result_bytes <= grant->result_bytes &&
        use->workers <= grant->workers;
}

static bool
qi_select_descriptor_matches(const QiSelectCandidate *candidate, TupleDesc descriptor)
{
    int column;

    if (candidate->column_count != descriptor->natts ||
        (candidate->column_count != 0 && candidate->columns == NULL))
        return false;
    for (column = 0; column < descriptor->natts; column++)
    {
        const QiSelectColumn *expected = &candidate->columns[column];
        const FormData_pg_attribute *attribute = TupleDescAttr(descriptor, column);

        if (expected->type != attribute->atttypid || expected->typmod != attribute->atttypmod ||
            expected->collation != attribute->attcollation)
            return false;
    }
    return true;
}

static uint32
qi_select_required_context(const QiSelectRequest *request)
{
    uint32 context = request->context;

    if (context & (QI_SELECT_SCROLL | QI_SELECT_HOLD))
        context |= QI_SELECT_PARTIAL;
    /* A named portal can be read by both FETCH and Execute. */
    if (request->formats_can_change && (context & QI_SELECT_PARTIAL))
        context |= QI_SELECT_TEXT | QI_SELECT_BINARY;
    /*
     * An executor that can run again can do so in another context: a portal
     * that the client or nested code reads through FETCH or Execute, or an
     * executor outside a portal, such as the query of a value-per-call SQL
     * function that each later FETCH of an outer cursor resumes, after BEGIN,
     * SET TRANSACTION READ ONLY, SAVEPOINT or SET ROLE. PostgreSQL cannot take
     * over once rows have been sent, so the provider must be able to resume
     * in each of them. These are the executions that the vote marks resumable.
     */
    if ((context & QI_SELECT_PARTIAL) || !(context & QI_SELECT_PORTAL))
        context |= QI_SELECT_TOP_LEVEL | QI_SELECT_NESTED | QI_SELECT_UTILITY | QI_SELECT_TRANSACTION |
            QI_SELECT_READ_ONLY | QI_SELECT_SUBTRANSACTION | QI_SELECT_ROLE_CHANGED;
    return context;
}

static bool
qi_select_plan_matches(const QiSelectCandidate *candidate)
{
    const QiSelectPlanEvidence *evidence = candidate->plan_evidence;
    unsigned int i;

    if (evidence == NULL || evidence->version != QI_SELECT_PLAN_EVIDENCE_VERSION ||
        evidence->plan_token != candidate->plan_token || evidence->structure == 0 || evidence->execution_class == 0 ||
        !qi_select_build_named(evidence->provider_build) || !qi_select_build_named(evidence->attestation) ||
        strcmp(evidence->provider_build, candidate->provider->build) != 0 ||
        strcmp(evidence->attestation, candidate->provider->attestation) != 0 ||
        evidence->node_count == 0 || evidence->node_count != candidate->measurements.operators ||
        evidence->nodes == NULL || evidence->nodes[0].subtree_end != evidence->node_count ||
        evidence->source_count != candidate->planned_scans ||
        (evidence->source_count != 0 && evidence->sources == NULL))
        return false;

    for (i = 0; i < evidence->node_count; i++)
    {
        const QiSelectPlanNode *node = &evidence->nodes[i];
        unsigned int child = i + 1;
        unsigned int j;

        if (node->capability == 0 || node->subtree_end <= i || node->subtree_end > evidence->node_count ||
            (i == 0 ? node->parent != QI_SELECT_PLAN_NO_PARENT : node->parent >= i))
            return false;
        for (j = 0; j < node->child_count; j++)
        {
            unsigned int after;

            if (child >= node->subtree_end || evidence->nodes[child].parent != i)
                return false;
            after = evidence->nodes[child].subtree_end;
            if (after <= child || after > node->subtree_end)
                return false;
            child = after;
        }
        if (child != node->subtree_end)
            return false;
    }
    for (i = 0; i < evidence->source_count; i++)
    {
        const QiSelectSourceEvidence *source = &evidence->sources[i];

        if (source->source_token == NULL || source->node >= evidence->node_count ||
            (i != 0 && source->node < evidence->sources[i - 1].node) ||
            (OidIsValid(source->postgres_relation) ?
             source->snapshot != candidate->request->snapshot : source->transport_count != 0))
            return false;
    }
    return true;
}

static bool
qi_select_bound_parameter_matches(const QiSelectRequest *request, const QiSelectTransportRecord *record)
{
    const ParamListInfoData *parameters = request->executor->params;
    const ParamExternData *parameter;

    if (record->external_parameter == 0)
        return true;
    if (parameters == NULL || parameters->numParams <= 0 ||
        record->external_parameter > (unsigned int) parameters->numParams)
        return false;
    /* A provider that supports lazy evaluation attests its resolved datum. */
    if (parameters->paramFetch != NULL)
        return true;
    parameter = &parameters->params[record->external_parameter - 1];
    return parameter->ptype == record->postgres.type && parameter->isnull == record->value_is_null;
}

static bool
qi_select_transport_covers_parameters(const QiSelectTransportManifest *manifest, const List *parameters)
{
    ListCell *cell;

    foreach(cell, parameters)
    {
        const Param *parameter = lfirst_node(Param, cell);
        unsigned int i;

        for (i = 0; i < manifest->value_count; i++)
        {
            const QiSelectTransportRecord *record = &manifest->records[i];

            if (record->external_parameter == (unsigned int) parameter->paramid &&
                record->postgres.type == parameter->paramtype &&
                record->postgres.typmod == parameter->paramtypmod &&
                record->postgres.collation == parameter->paramcollid)
                break;
        }
        if (i == manifest->value_count)
            return false;
    }
    return true;
}

static bool
qi_select_transport_matches(const QiSelectCandidate *candidate, const List *parameters)
{
    const QiSelectTransportManifest *manifest = candidate->transport;
    const QiSelectPlanEvidence *plan = candidate->plan_evidence;
    unsigned int source_begin;
    unsigned int result_begin;
    unsigned int i;
    uint32 contexts = qi_select_required_context(candidate->request);

    if (manifest == NULL || manifest->version != QI_SELECT_TRANSPORT_VERSION ||
        manifest->plan_token != candidate->plan_token ||
        !qi_select_build_named(manifest->provider_build) ||
        !qi_select_build_named(manifest->attestation) ||
        strcmp(manifest->provider_build, candidate->provider->build) != 0 ||
        strcmp(manifest->attestation, candidate->provider->attestation) != 0 ||
        (manifest->record_count > 0 && manifest->records == NULL) ||
        manifest->value_count > manifest->record_count ||
        manifest->source_count > manifest->record_count - manifest->value_count)
        return false;

    source_begin = manifest->value_count;
    result_begin = source_begin + manifest->source_count;
    if (manifest->record_count - result_begin != candidate->column_count)
        return false;
    i = source_begin;
    for (unsigned int scan = 0; scan < plan->source_count; scan++)
    {
        unsigned int count = plan->sources[scan].transport_count;

        if (count > result_begin - i)
            return false;
        while (count-- > 0)
            if (manifest->records[i++].scan != scan)
                return false;
    }
    if (i != result_begin)
        return false;

    for (i = 0; i < manifest->record_count; i++)
    {
        const QiSelectTransportRecord *record = &manifest->records[i];
        uint32 required = QI_SELECT_TRANSPORT_REQUIRED;

        if (i < source_begin)
        {
            if (record->direction != QI_SELECT_TRANSPORT_VALUE ||
                record->scan != 0 || record->position != i ||
                !qi_select_bound_parameter_matches(candidate->request, record))
                return false;
            required |= QI_SELECT_TRANSPORT_DATUM;
        }
        else if (i < result_begin)
        {
            if (record->direction != QI_SELECT_TRANSPORT_SOURCE ||
                record->scan >= candidate->planned_scans)
                return false;
            if (i > source_begin)
            {
                const QiSelectTransportRecord *previous = record - 1;

                if (record->scan < previous->scan ||
                    (record->scan == previous->scan && record->position <= previous->position))
                    return false;
            }
        }
        else
        {
            const QiSelectColumn *column = &candidate->columns[i - result_begin];

            if (record->direction != QI_SELECT_TRANSPORT_RESULT ||
                record->scan != 0 || record->position != i - result_begin ||
                record->postgres.type != column->type ||
                record->postgres.typmod != column->typmod ||
                record->postgres.collation != column->collation)
                return false;
            required |= QI_SELECT_TRANSPORT_DATUM;
            if (contexts & QI_SELECT_TEXT)
                required |= QI_SELECT_TRANSPORT_TEXT_CODEC;
            if (contexts & QI_SELECT_BINARY)
                required |= QI_SELECT_TRANSPORT_BINARY_CODEC;
        }
        if ((record->direction != QI_SELECT_TRANSPORT_VALUE && record->external_parameter != 0) ||
            (record->facts & required) != required || !OidIsValid(record->postgres.type) ||
            !OidIsValid(record->mapped_type) || record->engine_type == 0)
            return false;
    }
    return qi_select_transport_covers_parameters(manifest, parameters);
}

static bool
qi_select_operation_modules_match(const QiSelectCandidate *candidate, const QiSelectCalibration *site)
{
    unsigned int i;

    if (candidate->operation_count == 0)
        return true;
    if (candidate->operations == NULL || site->operation_modules == NULL)
        return false;
    for (i = 0; i < candidate->operation_count; i++)
    {
        const QiSelectOperationRecord *record = &candidate->operations[i];
        unsigned int j;

        if ((record->kind != QI_SELECT_OPERATOR && record->kind != QI_SELECT_FUNCTION) ||
            !OidIsValid(record->original) || !OidIsValid(record->canonical) ||
            !qi_select_build_named(record->module.build) ||
            !qi_select_build_named(record->module.attestation))
            return false;
        for (j = 0; j < site->operation_module_count; j++)
        {
            const QiSelectOperationIdentity *module = &site->operation_modules[j];

            if (module->build != NULL && module->attestation != NULL &&
                strcmp(module->build, record->module.build) == 0 &&
                strcmp(module->attestation, record->module.attestation) == 0)
                break;
        }
        if (j == site->operation_module_count)
            return false;
    }
    return true;
}

static bool
qi_select_estimate_ceil(double value, uint64 *estimate)
{
    value = ceil(value);
    if (!isfinite(value) || value < 0 || value >= 0x1p64)
        return false;
    *estimate = (uint64) value;
    return true;
}

static uint64
qi_select_structure_word(uint64 hash, uint64 value)
{
    return (hash ^ value) * UINT64CONST(1099511628211);
}

/*
 * Skips one serialised value: a token or a balanced node or list. outToken
 * escapes spaces, parentheses and braces wherever they occur in a token, and
 * a String node is a token in quotes that are not escaped inside it, so only
 * backslashes need tracking.
 */
static const char *
qi_select_skip_serialized_value(const char *value)
{
    const char *current = value;
    int depth = 0;

    for (; *current != '\0'; current++)
    {
        if (*current == '\\' && current[1] != '\0')
            current++;
        else if (*current == '{' || *current == '(')
            depth++;
        else if (*current == '}' || *current == ')')
        {
            if (depth == 0)
                return current;
            if (--depth == 0)
                return current + 1;
        }
        else if (*current == ' ' && depth == 0)
            return current;
    }
    return current;
}

/*
 * Skips a field that describes which objects a statement uses or what the
 * planner estimated, rather than the shape of its work: source positions,
 * planner estimates such as costs, rows, group counts, cache entries and
 * planned workers, names and aliases, and the identities of relations,
 * indexes, constraints and roles. A relation's row type is skipped in a
 * variable or row constructor only; other fields that carry it keep it, which
 * only stops sharing. Constants are skipped too. Measured costs and
 * cardinality enter the workload as numeric axes.
 */
static const char *
qi_select_skip_serialized_field(const char *input)
{
    static const char *const metadata[] = {
        "location", "stmt_location", "stmt_len", "queryId",
        "startup_cost", "total_cost", "plan_rows", "plan_width", "disabled_nodes",
        "numGroups", "transitionSpace", "est_entries", "est_calls", "est_unique_keys", "est_hit_ratio",
        "rows_total", "per_call_cost", "num_workers",
    };
    static const char *const identities[] = {
        "alias", "eref", "join_using_alias", "resname", "ctename", "refname", "name", "winname", "plan_name",
        "enrname", "colnames", "aliascolnames", "ctecolnames", "funccolnames", "cursor_name",
        "relid", "resorigtbl", "resorigcol", "relationOids", "invalItems", "indexid", "relid_map",
        "constraintDeps", "skewTable", "checkAsUser", "userid", "parent_reloid", "fs_server",
    };
    /* Fields that can hold a relation's row type, which is that relation's identity. */
    static const char *const row_types[] = {"vartype", "row_typeid"};
    const char *name = input + 2;
    const char *name_end = strchr(name, ' ');
    const char *end;

    if (strncmp(input, " :constvalue ", sizeof(" :constvalue ") - 1) == 0)
    {
        const char *value = input + sizeof(" :constvalue ") - 1;

        if (value[0] == '<' && value[1] == '>' && value[2] == '}')
            return value + 2;
        end = value + strspn(value, "0123456789");
        if (end != value && end[0] == ' ' && end[1] == '[')
        {
            end = strchr(end + 2, ']');
            if (end != NULL && end[1] == '}')
                return end + 1;
        }
    }
    if (name_end == NULL)
        return input;
    /* Generated node writers qualify inherited fields as scan.plan.plan_rows. */
    for (const char *part = name; part < name_end; part++)
        if (*part == '.')
            name = part + 1;
    for (unsigned int i = 0; i < lengthof(identities); i++)
    {
        size_t length = strlen(identities[i]);

        if (name_end - name == length && strncmp(name, identities[i], length) == 0)
            return qi_select_skip_serialized_value(name_end + 1);
    }
    for (unsigned int i = 0; i < lengthof(metadata); i++)
    {
        size_t length = strlen(metadata[i]);

        if (name_end - name == length && strncmp(name, metadata[i], length) == 0)
        {
            const char *value = name_end + 1;

            end = value + strspn(value, "0123456789.+-eE");
            if (end != value && (*end == ' ' || *end == '}'))
                return end;
        }
    }
    for (unsigned int i = 0; i < lengthof(row_types); i++)
    {
        size_t length = strlen(row_types[i]);

        if (name_end - name == length && strncmp(name, row_types[i], length) == 0)
        {
            const char *value = name_end + 1;
            char *parsed;
            unsigned long type = strtoul(value, &parsed, 10);

            if (parsed != value && (*parsed == ' ' || *parsed == '}') && type <= PG_UINT32_MAX &&
                OidIsValid(get_typ_typrelid((Oid) type)))
                return parsed;
        }
    }
    return input;
}

static uint64
qi_select_serialized_structure(uint64 hash, const void *node)
{
    char *serialized = nodeToString(node);
    const char *current = serialized;

    while (*current != '\0')
    {
        if (current[0] == ' ' && current[1] == ':')
        {
            const char *next = qi_select_skip_serialized_field(current);

            if (next != current)
            {
                current = next;
                continue;
            }
        }
        /* outToken escapes whitespace in identifiers and other strings. */
        if (*current == '\\' && current[1] != '\0')
            hash = qi_select_structure_word(hash, (unsigned char) *current++);
        hash = qi_select_structure_word(hash, (unsigned char) *current++);
    }
    pfree(serialized);
    return qi_select_structure_word(hash, 0);
}

static uint64
qi_select_provider_structure(const QiSelectCandidate *candidate)
{
    const QiSelectPlanEvidence *evidence = candidate->plan_evidence;
    const QiSelectTransportManifest *transport = candidate->transport;
    uint64 hash = evidence->structure;
    unsigned int i;

    for (i = 0; i < evidence->node_count; i++)
    {
        hash = qi_select_structure_word(hash, evidence->nodes[i].capability);
        hash = qi_select_structure_word(hash, evidence->nodes[i].child_count);
    }
    /* Sources enter by position, so the same shape over another relation matches. */
    for (i = 0; i < evidence->source_count; i++)
        hash = qi_select_structure_word(hash, evidence->sources[i].node);
    hash = qi_select_structure_word(hash, candidate->operation_count);
    for (i = 0; i < candidate->operation_count; i++)
    {
        hash = qi_select_structure_word(hash, candidate->operations[i].kind);
        hash = qi_select_structure_word(hash, candidate->operations[i].original);
        hash = qi_select_structure_word(hash, candidate->operations[i].canonical);
    }
    for (i = 0; i < transport->record_count; i++)
    {
        const QiSelectTransportRecord *record = &transport->records[i];

        hash = qi_select_structure_word(hash, record->direction);
        hash = qi_select_structure_word(hash, record->scan);
        hash = qi_select_structure_word(hash, record->position);
        hash = qi_select_structure_word(hash, record->postgres.type);
        hash = qi_select_structure_word(hash, (uint32) record->postgres.typmod);
        hash = qi_select_structure_word(hash, record->postgres.collation);
        hash = qi_select_structure_word(hash, record->value_is_null);
        hash = qi_select_structure_word(hash, record->engine_type);
    }
    return hash;
}

static bool
qi_select_measure_workload(QiSelectProposal *proposal, const QiSelectCandidate *candidate)
{
    QiSelectExecution *execution = proposal->execution;
    const QiSelectRequest *request = proposal->request;
    const Plan *native = request->executor->plannedstmt->planTree;
    const QiSelectPlanMeasurements *physical = &candidate->measurements;
    QiBenefitWorkload *workload = &execution->workload;
    QiSelectRuntimeMeasurements runtime = {0};
    uint64 *axis = workload->axis;
    uint64 result_rows;
    uint64 width;
    instr_time elapsed;

    if (physical->operators == 0 || native->plan_width < 0 ||
        !qi_select_estimate_ceil(native->startup_cost * 1000, &axis[QI_BENEFIT_NATIVE_STARTUP_MILLICOST]) ||
        !qi_select_estimate_ceil(native->total_cost * 1000, &axis[QI_BENEFIT_NATIVE_TOTAL_MILLICOST]) ||
        !qi_select_estimate_ceil(native->plan_rows, &axis[QI_BENEFIT_NATIVE_ROWS]) ||
        axis[QI_BENEFIT_NATIVE_STARTUP_MILLICOST] > axis[QI_BENEFIT_NATIVE_TOTAL_MILLICOST])
        return false;
    result_rows = Max(axis[QI_BENEFIT_NATIVE_ROWS], physical->output_rows);
    width = Max(native->plan_width, 1);
    if (result_rows > PG_UINT64_MAX / width)
        return false;
    if (execution->native_structure == 0)
    {
        uint64 hash = qi_select_serialized_structure(UINT64CONST(14695981039346656037), request->query);

        execution->native_structure = qi_select_serialized_structure(hash, request->executor->plannedstmt);
    }
    axis[QI_BENEFIT_PROVIDER_ROWS] = physical->output_rows;
    axis[QI_BENEFIT_SOURCE_ROWS] = physical->source_rows;
    axis[QI_BENEFIT_SOURCE_BYTES] = physical->source_bytes;
    axis[QI_BENEFIT_RESULT_BYTES] = result_rows * width;
    axis[QI_BENEFIT_PROVIDER_OPERATORS] = physical->operators;
    axis[QI_BENEFIT_MEMORY_BYTES] = candidate->resources.memory_bytes;
    axis[QI_BENEFIT_SPILL_BYTES] = candidate->resources.spill_bytes;
    axis[QI_BENEFIT_PROVIDER_WORKERS] = candidate->resources.workers;
    axis[QI_BENEFIT_FETCH_ROWS] = request->fetch_count;
    axis[QI_BENEFIT_DELIVERY] = candidate->delivery;
    axis[QI_BENEFIT_INVOCATION] = request->invocation;
    axis[QI_BENEFIT_NATIVE_STRUCTURE] = execution->native_structure;
    axis[QI_BENEFIT_PROVIDER_STRUCTURE] = qi_select_provider_structure(candidate);
    axis[QI_BENEFIT_OUTPUT_FORMATS] = request->context & (QI_SELECT_TEXT | QI_SELECT_BINARY);
    axis[QI_BENEFIT_PROVIDER_EXECUTION_CLASS] = candidate->plan_evidence->execution_class;
    if (!execution->calibration->observe(execution->lease, candidate, workload, &runtime))
        return false;
    INSTR_TIME_SET_CURRENT(elapsed);
    INSTR_TIME_SUBTRACT(elapsed, proposal->started);
    axis[QI_BENEFIT_PROPOSAL_NS] = INSTR_TIME_GET_NANOSEC(elapsed);
    axis[QI_BENEFIT_CACHE_RESIDENT_PPM] = runtime.cache_resident_ppm;
    axis[QI_BENEFIT_CONCURRENT_QUERIES] = runtime.concurrent_queries;
    axis[QI_BENEFIT_RUNTIME_IDENTITY] = runtime.runtime_identity;
    workload->stats_confident = runtime.stats_confident;
    workload->limits_verified = true;
    execution->workload_measured = true;
    return true;
}

static const char *
qi_select_site_refusal_name(QiSelectSiteRefusal refusal)
{
    switch (refusal)
    {
        case QI_SELECT_SITE_CAPACITY:
            return "capacity";
        case QI_SELECT_SITE_SCOPE:
            return "site_scope";
        case QI_SELECT_SITE_STORAGE:
            return "site_storage";
    }
    return "site_refusal";
}

static bool
qi_select_materialization_has_time(const QiBenefitWindow *profile)
{
    TimestampTz deadline = get_timeout_active(STATEMENT_TIMEOUT) ?
        get_timeout_finish_time(STATEMENT_TIMEOUT) : DT_NOEND;
    TimestampTz now;
    uint64 available_ns;
    const QiBenefitLatencyBounds *bounds = &profile->intervals.completion;

#if PG_VERSION_NUM >= 170000
    if (get_timeout_active(TRANSACTION_TIMEOUT))
        deadline = Min(deadline, get_timeout_finish_time(TRANSACTION_TIMEOUT));
#endif
    if (TIMESTAMP_IS_NOEND(deadline))
        return true;
    now = GetCurrentTimestamp();
    if (deadline <= now)
        return false;

    /* Hold time for a provider attempt and the native run on refusal. */
    available_ns = (uint64) (deadline - now) * 1000;
    return bounds->duckdb_high_ns <= available_ns &&
        bounds->postgres_high_ns <= available_ns - bounds->duckdb_high_ns;
}

static bool
qi_select_recent_capacity_failure(const QiSelectExecution *execution, const QiSelectCandidate *candidate)
{
    const uint64 *axis = execution->workload.axis;
    const TimestampTz now = GetCurrentTimestamp();

    for (unsigned int i = 0; i < lengthof(qi_select_capacity_failures); i++)
    {
        const QiSelectCapacityFailure *failure = &qi_select_capacity_failures[i];

        if (failure->retry_at > now && failure->provider == execution->provider &&
            failure->site == execution->calibration && failure->plan_fingerprint == candidate->plan_fingerprint &&
            failure->runtime_identity == axis[QI_BENEFIT_RUNTIME_IDENTITY] &&
            failure->source_rows == axis[QI_BENEFIT_SOURCE_ROWS] && failure->source_bytes == axis[QI_BENEFIT_SOURCE_BYTES] &&
            failure->memory_bytes == axis[QI_BENEFIT_MEMORY_BYTES] && failure->spill_bytes == axis[QI_BENEFIT_SPILL_BYTES] &&
            failure->concurrent_queries == axis[QI_BENEFIT_CONCURRENT_QUERIES])
            return true;
    }
    return false;
}

static void
qi_select_note_capacity_failure(const QiSelectExecution *execution)
{
    const uint64 *axis = execution->workload.axis;
    QiSelectCapacityFailure *failure = &qi_select_capacity_failures[qi_select_next_failure];

    qi_select_next_failure = (qi_select_next_failure + 1) % lengthof(qi_select_capacity_failures);
    *failure = (QiSelectCapacityFailure) {
        .provider = execution->provider,
        .site = execution->calibration,
        .plan_fingerprint = execution->plan_fingerprint,
        .runtime_identity = axis[QI_BENEFIT_RUNTIME_IDENTITY],
        .source_rows = axis[QI_BENEFIT_SOURCE_ROWS],
        .source_bytes = axis[QI_BENEFIT_SOURCE_BYTES],
        .memory_bytes = axis[QI_BENEFIT_MEMORY_BYTES],
        .spill_bytes = axis[QI_BENEFIT_SPILL_BYTES],
        .concurrent_queries = axis[QI_BENEFIT_CONCURRENT_QUERIES],
    };
    /* Let transient capacity failures age out even in an otherwise unchanged session. */
    failure->retry_at = TimestampTzPlusMilliseconds(GetCurrentTimestamp(), 30000);
}

static bool
qi_select_route_vote(const QiSelectCandidate *candidate, void *argument)
{
    QiSelectProposal *proposal = argument;
    QiSelectExecution *execution = proposal->execution;
    const QiSelectRequest *request = proposal->request;
    const QiBenefitWindow *profile;
    QiBenefitResult cost;
    QiV2Decision decision;
    uint32 required_context = qi_select_required_context(request);

    execution->reason = "provider_contract";
    if (proposal->voted)
    {
        proposal->approved = false;
        return false;
    }
    proposal->voted = true;
    if (candidate == NULL || candidate->provider != execution->provider ||
        candidate->request != request || candidate->plan_token == NULL ||
        candidate->plan_fingerprint == 0 ||
        (candidate->delivery != QI_SELECT_MATERIALIZED && candidate->delivery != QI_SELECT_STREAMING))
        return false;

    execution->reason = "calibration";
    if (!qi_select_calibration_current(execution->calibration))
        return false;
    execution->reason = "attestation";
    if (!qi_select_operation_modules_match(candidate, execution->calibration))
        return false;
    execution->reason = "capability";
    if ((candidate->proofs & QI_SELECT_REQUIRED_PROOFS) != QI_SELECT_REQUIRED_PROOFS ||
        (candidate->contexts & required_context) != required_context ||
        ((candidate->delivery == QI_SELECT_STREAMING ||
          (request->context & (QI_SELECT_SCROLL | QI_SELECT_HOLD))) &&
         execution->provider->begin_run == NULL) ||
        ((candidate->contexts & QI_SELECT_SCROLL) && execution->provider->rewind == NULL) ||
        !qi_select_same_snapshot(request))
        return false;
    if (candidate->delivery == QI_SELECT_STREAMING &&
        !(request->context & QI_SELECT_PORTAL) && !(candidate->contexts & QI_SELECT_PARTIAL))
        return false;
    execution->eligible = true;

    execution->reason = "descriptor";
    if (!qi_select_descriptor_matches(candidate, execution->slot->tts_tupleDescriptor))
        return false;

    execution->reason = "plan_evidence";
    if (!qi_select_plan_matches(candidate))
        return false;

    execution->reason = "transport";
    if (!qi_select_transport_matches(candidate, execution->external_parameters))
        return false;

    execution->reason = "resource";
    if (!qi_select_within_grant(&candidate->resources, &proposal->grant))
        return false;
    execution->safe = true;

    execution->reason = "benefit";
    if (!qi_select_measure_workload(proposal, candidate))
        return false;
    if (candidate->delivery == QI_SELECT_MATERIALIZED && qi_select_recent_capacity_failure(execution, candidate))
    {
        execution->reason = "resource_recent";
        return false;
    }
    cost = qi_benefit_model_evaluate_windows(execution->calibration->windows,
                                             execution->calibration->window_count,
                                             &execution->workload, &profile);
    execution->benefit_evidence = profile != NULL ? profile->evidence_id : NULL;
    execution->benefit = cost.state == QI_BENEFIT_PASS ? QI_GATE_PASS :
        cost.state == QI_BENEFIT_VETO ? QI_GATE_VETO : QI_GATE_UNKNOWN;
    if (execution->benefit != QI_GATE_PASS)
        execution->reason = qi_benefit_reason_name(cost.reason);
    else if (candidate->delivery == QI_SELECT_MATERIALIZED && !qi_select_materialization_has_time(profile))
    {
        execution->reason = "deadline";
        execution->benefit = QI_GATE_VETO;
    }

    decision = qi_v2_evaluate(QI_GATE_PASS, QI_GATE_PASS,
                              execution->benefit, QI_V2_ACTIVATION_OPEN,
                              QI_DECISION_V2_RULE_VERSION, QI_DECISION_V2_MODEL_VERSION,
                              QI_DECISION_V2_CERTIFICATE_VERSION);
    if (!qi_select_calibration_current(execution->calibration) || !qi_select_same_snapshot(request))
    {
        execution->reason = "calibration";
        execution->benefit = QI_GATE_UNKNOWN;
        return false;
    }
    proposal->approved = decision.recommendation == QI_V2_WOULD_DELEGATE;
    if (proposal->approved)
    {
        /* An error while the provider runs the approved candidate is recorded after this decision. */
        execution->reason = "selected";
        execution->plan_token = candidate->plan_token;
        execution->plan_fingerprint = candidate->plan_fingerprint;
        execution->delivery = candidate->delivery;
        execution->contexts = candidate->contexts;
        execution->rewindable = (request->context & QI_SELECT_SCROLL) != 0;
        execution->resumable = (required_context & QI_SELECT_PARTIAL) != 0 ||
            !(request->context & QI_SELECT_PORTAL);
    }
    return proposal->approved;
}

/* An approved materialization that the provider discarded before it exposed any row. */
static bool
qi_select_completion_refusal(QiSelectRefusal refusal)
{
    return refusal == QI_SELECT_REFUSAL_RESOURCE_COMPLETION || refusal == QI_SELECT_REFUSAL_SOURCE_COMPLETION;
}

static const char *
qi_select_refusal_name(QiSelectRefusal refusal)
{
    switch (refusal)
    {
        case QI_SELECT_REFUSAL_CONTEXT: return "context";
        case QI_SELECT_REFUSAL_BINDING: return "binding";
        case QI_SELECT_REFUSAL_TRANSPORT: return "transport";
        case QI_SELECT_REFUSAL_SEMANTICS: return "semantics";
        case QI_SELECT_REFUSAL_PLAN: return "plan";
        case QI_SELECT_REFUSAL_RESOURCE: return "resource";
        case QI_SELECT_REFUSAL_RESOURCE_COMPLETION: return "resource_completion";
        case QI_SELECT_REFUSAL_SOURCE_COMPLETION: return "source_data";
        case QI_SELECT_REFUSAL_NONE: return "provider";
    }
    return "provider_contract";
}

static void
qi_select_audit_proposal(const QiSelectExecution *execution)
{
    const QiSelectProvider *provider = execution->provider;

    elog(DEBUG1, "pg_qi SELECT proposal provider=%s build=%s attestation=%s eligible=%s safe=%s benefit=%d reason=%s",
         provider->name, provider->build, provider->attestation,
         execution->eligible ? "pass" : "unknown", execution->safe ? "pass" : "unknown",
         (int) execution->benefit, execution->reason);
}

static void
qi_select_propose(QiSelectExecution *execution, const QiSelectRequest *request,
                  const QiSelectProvider *provider, const QiSelectCalibration *site)
{
    QiSelectProposal proposal = {.execution = execution, .request = request};
    QiSelectSiteRefusal refusal = QI_SELECT_SITE_CAPACITY;
    bool completion_refusal;

    execution->provider = provider;
    execution->plan_token = NULL;
    execution->plan_fingerprint = 0;
    execution->workload_measured = false;
    execution->workload = (QiBenefitWorkload) {0};
    execution->benefit_evidence = NULL;
    execution->eligible = false;
    execution->safe = false;
    execution->benefit = QI_GATE_NOT_EVALUATED;
    execution->receipt = (QiSelectProviderReceipt) {0};
    execution->calibration = site;

    execution->attempts++;
    execution->reason = "capacity";
    INSTR_TIME_SET_CURRENT(proposal.started);
    execution->lease = execution->calibration->reserve(request, &proposal.grant, &refusal);
    if (execution->lease == NULL)
    {
        execution->reason = qi_select_site_refusal_name(refusal);
        qi_select_audit_proposal(execution);
        return;
    }

    execution->reason = "provider";
    execution->proposals++;
    execution->cursor = provider->adopt(request, &proposal.grant, qi_select_route_vote,
                                        &proposal, &execution->receipt);
    completion_refusal = qi_select_completion_refusal(execution->receipt.refusal);
    if (!qi_select_same_snapshot(request) || execution->receipt.committed != (execution->cursor != NULL) ||
        (execution->receipt.committed && (!proposal.approved ||
         execution->receipt.plan_token != execution->plan_token)) ||
        (completion_refusal && (execution->receipt.committed || !proposal.approved ||
         execution->delivery != QI_SELECT_MATERIALIZED ||
         execution->receipt.plan_token != execution->plan_token)) ||
        (!completion_refusal && !execution->receipt.committed && execution->receipt.initialized_scans != 0))
        elog(ERROR, "SELECT provider %s did not honor the decision", provider->name);

    if (execution->cursor != NULL)
        execution->reason = "selected";
    else
    {
        if (!proposal.voted || proposal.approved)
            execution->reason = qi_select_refusal_name(execution->receipt.refusal);
        if (execution->receipt.refusal == QI_SELECT_REFUSAL_RESOURCE_COMPLETION)
            qi_select_note_capacity_failure(execution);
        qi_select_release(execution);
    }
    qi_select_audit_proposal(execution);
}

static void
qi_select_calibrated_proposals(QiSelectExecution *execution, const QiSelectRequest *request,
                               const QiSelectProvider *provider, MemoryContext proposal_memory)
{
    const QiSelectCalibration *site = *find_rendezvous_variable(QI_SELECT_CALIBRATIONS_SLOT);

    /* A later provider without a calibration keeps an earlier attempt's reason and provider. */
    if (execution->attempts == 0)
        execution->reason = "calibration";
    if (!qi_select_build_named(qi_select_router_build) ||
        !qi_select_build_named(qi_select_postgres_build))
        return;
    for (; site != NULL; site = site->next_calibration)
    {
        if (site->size < offsetof(QiSelectCalibration, postgres_version))
            break;
        if (site->version != QI_SELECT_CALIBRATION_VERSION || site->size != sizeof(*site))
            continue;
        if (!qi_select_calibration_matches(site, provider))
            continue;
        qi_select_propose(execution, request, provider, site);
        if (execution->cursor != NULL || qi_select_completion_refusal(execution->receipt.refusal))
            return;
        MemoryContextReset(proposal_memory);
        /* A definitive veto applies to this provider's current candidate. */
        if (execution->benefit == QI_GATE_VETO || strcmp(execution->reason, "resource") == 0 ||
            strcmp(execution->reason, "resource_recent") == 0)
            return;
    }
}

static bool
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

static bool
qi_select_record_parameters(Node *node, void *context)
{
    List **parameters = context;

    if (node == NULL)
        return false;
    if (IsA(node, Param))
    {
        Param *parameter = (Param *) node;

        if (parameter->paramkind == PARAM_EXTERN)
            *parameters = lappend(*parameters, parameter);
        return false;
    }
    if (IsA(node, Query))
        return query_tree_walker((Query *) node, qi_select_record_parameters, context, 0);
    return expression_tree_walker(node, qi_select_record_parameters, context);
}

static bool
qi_select_function_volatile(Oid function)
{
    return OidIsValid(function) && func_volatile(function) == PROVOLATILE_VOLATILE;
}

static bool
qi_select_operator_volatile(Oid operator)
{
    Oid function;

    if (!OidIsValid(operator))
        return false;
    function = get_opcode(operator);
    return !OidIsValid(function) || func_volatile(function) == PROVOLATILE_VOLATILE;
}

static bool
qi_select_operators_volatile(const Oid *operators, int count)
{
    for (int i = 0; i < count; i++)
        if (qi_select_operator_volatile(operators[i]))
            return true;
    return false;
}

/* An aggregate's own pg_proc entry is never volatile; its support functions can be. */
static bool
qi_select_aggregate_volatile(Oid aggregate)
{
    HeapTuple tuple = SearchSysCache1(AGGFNOID, ObjectIdGetDatum(aggregate));
    Form_pg_aggregate form;
    bool volatile_support;

    if (!HeapTupleIsValid(tuple))
        return true;
    form = (Form_pg_aggregate) GETSTRUCT(tuple);
    volatile_support = qi_select_function_volatile(form->aggtransfn) ||
        qi_select_function_volatile(form->aggfinalfn) || qi_select_function_volatile(form->aggcombinefn) ||
        qi_select_function_volatile(form->aggserialfn) || qi_select_function_volatile(form->aggdeserialfn) ||
        qi_select_function_volatile(form->aggmtransfn) || qi_select_function_volatile(form->aggminvtransfn) ||
        qi_select_function_volatile(form->aggmfinalfn) || qi_select_operator_volatile(form->aggsortop);
    ReleaseSysCache(tuple);
    return volatile_support;
}

static bool
qi_select_domain_volatile(Oid domain)
{
#if PG_VERSION_NUM >= 190000
    bool has_volatile = false;

    return DomainHasConstraints(domain, &has_volatile) && has_volatile;
#else
    DomainConstraintRef *constraints;
    ListCell *cell;

    if (!DomainHasConstraints(domain))
        return false;
    /* The reference registers a reset callback in this context, so it must live there. */
    constraints = palloc(sizeof(*constraints));
    InitDomainConstraintRef(domain, constraints, CurrentMemoryContext, false);
    foreach(cell, constraints->constraints)
    {
        const DomainConstraintState *constraint = lfirst(cell);

        if (constraint->constrainttype == DOM_CONSTRAINT_CHECK &&
            contain_volatile_functions((Node *) constraint->check_expr))
            return true;
    }
    return false;
#endif
}

static bool
qi_select_clauses_volatile(const List *clauses)
{
    const ListCell *cell;

    foreach(cell, clauses)
    {
        const SortGroupClause *clause = lfirst_node(SortGroupClause, cell);

        if (qi_select_operator_volatile(clause->eqop) || qi_select_operator_volatile(clause->sortop))
            return true;
    }
    return false;
}

/* Volatility that contain_volatile_functions does not see. */
static bool
qi_select_hidden_volatility(Node *node, void *context)
{
    if (node == NULL)
        return false;
    if (IsA(node, Aggref) && qi_select_aggregate_volatile(((Aggref *) node)->aggfnoid))
        return true;
    if (IsA(node, WindowFunc) && ((WindowFunc *) node)->winagg &&
        qi_select_aggregate_volatile(((WindowFunc *) node)->winfnoid))
        return true;
    if (IsA(node, SortGroupClause))
        return qi_select_clauses_volatile(list_make1(node));
    if (IsA(node, CoerceToDomain) && qi_select_domain_volatile(((CoerceToDomain *) node)->resulttype))
        return true;
    if (IsA(node, Query))
    {
        const Query *query = (const Query *) node;
        ListCell *cell;

        if (qi_select_clauses_volatile(query->sortClause) || qi_select_clauses_volatile(query->groupClause) ||
            qi_select_clauses_volatile(query->distinctClause))
            return true;
        foreach(cell, query->windowClause)
        {
            const WindowClause *window = lfirst_node(WindowClause, cell);

            if (qi_select_clauses_volatile(window->partitionClause) ||
                qi_select_clauses_volatile(window->orderClause))
                return true;
        }
        return query_tree_walker((Query *) node, qi_select_hidden_volatility, context, 0);
    }
    return expression_tree_walker(node, qi_select_hidden_volatility, context);
}

static bool
qi_select_inspect_expression(Node *node, List **parameters)
{
    if (contain_volatile_functions(node) || qi_select_hidden_volatility(node, NULL))
        return true;
    if (parameters != NULL)
        qi_select_record_parameters(node, parameters);
    return false;
}

static bool
qi_select_plan_payload_volatile(const Plan *plan, List **parameters)
{
    /* Plan stores some executor expressions and operators outside targetlist and qual. */
#define QI_VOLATILE(node, field) qi_select_inspect_expression((Node *) ((const node *) plan)->field, parameters)
#define QI_OPERATORS(node, field, count) \
    qi_select_operators_volatile(((const node *) plan)->field, ((const node *) plan)->count)
    switch (nodeTag(plan))
    {
        case T_Sort:
        case T_IncrementalSort:
            return QI_OPERATORS(Sort, sortOperators, numCols);
        case T_Group:
            return QI_OPERATORS(Group, grpOperators, numCols);
        case T_Agg:
            return QI_OPERATORS(Agg, grpOperators, numCols);
        case T_Unique:
            return QI_OPERATORS(Unique, uniqOperators, numCols);
#if PG_VERSION_NUM >= 180000
        case T_SetOp:
            return QI_OPERATORS(SetOp, cmpOperators, numCols);
#else
        case T_SetOp:
            return QI_OPERATORS(SetOp, dupOperators, numCols);
#endif
        case T_RecursiveUnion:
            return QI_OPERATORS(RecursiveUnion, dupOperators, numCols);
        case T_MergeAppend:
            return QI_OPERATORS(MergeAppend, sortOperators, numCols);
        case T_GatherMerge:
            return QI_OPERATORS(GatherMerge, sortOperators, numCols);
        case T_Result:
            return QI_VOLATILE(Result, resconstantqual);
        case T_SampleScan:
            return QI_VOLATILE(SampleScan, tablesample);
        case T_IndexScan:
            return QI_VOLATILE(IndexScan, indexqual) || QI_VOLATILE(IndexScan, indexorderby);
        case T_IndexOnlyScan:
            return QI_VOLATILE(IndexOnlyScan, indexqual) || QI_VOLATILE(IndexOnlyScan, recheckqual) ||
                QI_VOLATILE(IndexOnlyScan, indexorderby);
        case T_BitmapIndexScan:
            return QI_VOLATILE(BitmapIndexScan, indexqual);
        case T_BitmapHeapScan:
            return QI_VOLATILE(BitmapHeapScan, bitmapqualorig);
        case T_TidScan:
            return QI_VOLATILE(TidScan, tidquals);
        case T_TidRangeScan:
            return QI_VOLATILE(TidRangeScan, tidrangequals);
        case T_FunctionScan:
            return QI_VOLATILE(FunctionScan, functions);
        case T_TableFuncScan:
            return QI_VOLATILE(TableFuncScan, tablefunc);
        case T_ValuesScan:
            return QI_VOLATILE(ValuesScan, values_lists);
        case T_ForeignScan:
            return QI_VOLATILE(ForeignScan, fdw_exprs) || QI_VOLATILE(ForeignScan, fdw_recheck_quals);
        case T_CustomScan:
            return QI_VOLATILE(CustomScan, custom_exprs);
        case T_NestLoop:
            return QI_VOLATILE(Join, joinqual);
        case T_MergeJoin:
            return QI_VOLATILE(Join, joinqual) || QI_VOLATILE(MergeJoin, mergeclauses);
        case T_HashJoin:
            return QI_VOLATILE(Join, joinqual) || QI_VOLATILE(HashJoin, hashclauses) ||
                QI_VOLATILE(HashJoin, hashkeys);
        case T_Memoize:
            return QI_VOLATILE(Memoize, param_exprs) || QI_OPERATORS(Memoize, hashOperators, numKeys);
        case T_WindowAgg:
            return QI_VOLATILE(WindowAgg, startOffset) || QI_VOLATILE(WindowAgg, endOffset) ||
                QI_VOLATILE(WindowAgg, runCondition) || QI_OPERATORS(WindowAgg, partOperators, partNumCols) ||
                QI_OPERATORS(WindowAgg, ordOperators, ordNumCols);
        case T_Limit:
            return QI_VOLATILE(Limit, limitOffset) || QI_VOLATILE(Limit, limitCount) ||
                QI_OPERATORS(Limit, uniqOperators, uniqNumCols);
        default:
            return false;
    }
#undef QI_OPERATORS
#undef QI_VOLATILE
}

static bool
qi_select_plan_expr_volatile(PlanState *state, void *context)
{
    List **parameters = context;

    return qi_select_inspect_expression((Node *) state->plan->targetlist, parameters) ||
        qi_select_inspect_expression((Node *) state->plan->qual, parameters) ||
        qi_select_inspect_expression((Node *) state->plan->initPlan, parameters) ||
        qi_select_plan_payload_volatile(state->plan, parameters) ||
        planstate_tree_walker(state, qi_select_plan_expr_volatile, context);
}

static void
qi_select_choose(QiSelectExecution *execution, const QiSelectRequest *request)
{
    const QiSelectProvider *provider;
    MemoryContext query_memory = execution->desc->estate->es_query_cxt;
    MemoryContext proposal_memory;
    MemoryContext previous;

    execution->reason = "context";
    execution->benefit = QI_GATE_NOT_EVALUATED;
    /*
     * WHERE CURRENT OF needs the current relation and tuple of a scan node.
     * The installed provider state exposes neither, whatever a provider
     * declares, so an execution that it can reach stays native.
     */
    if (IsParallelWorker() || IsInParallelMode() || !qi_select_route_enabled() ||
        (request->context & QI_SELECT_POSITIONED) ||
        execution->startup_role != request->role ||
        execution->startup_session_role != request->session_role ||
        execution->desc->instrument_options != 0 ||
        (execution->flags & EXEC_FLAG_EXPLAIN_ONLY) != 0 ||
        execution->desc->plannedstmt->hasModifyingCTE ||
        execution->desc->plannedstmt->rowMarks != NIL || !qi_select_same_snapshot(request))
        return;

    execution->reason = "volatile";
    previous = MemoryContextSwitchTo(query_memory);
    if (qi_select_inspect_expression((Node *) execution->query, &execution->external_parameters) ||
        qi_select_plan_expr_volatile(execution->desc->planstate,
                                     execution->query == NULL ? &execution->external_parameters : NULL))
    {
        MemoryContextSwitchTo(previous);
        return;
    }

    execution->reason = "provider";
    execution->slot = ExecInitExtraTupleSlot(execution->desc->estate,
                                            execution->desc->tupDesc,
                                            &TTSOpsVirtual);
    execution->row_memory = AllocSetContextCreate(query_memory, "SELECT provider row",
                                                   ALLOCSET_DEFAULT_SIZES);
    proposal_memory = AllocSetContextCreate(TopMemoryContext, "SELECT provider proposal",
                                             ALLOCSET_DEFAULT_SIZES);
    MemoryContextSwitchTo(proposal_memory);
    qi_select_provider_depth++;
    PG_TRY();
    {
        provider = *find_rendezvous_variable(QI_SELECT_PROVIDERS_SLOT);
        for (; provider != NULL; provider = provider->next_provider)
        {
            if (provider->size < offsetof(QiSelectProvider, postgres_version))
                break;
            if (!qi_select_provider_current(provider) || !qi_select_planner_attested(execution, provider))
                continue;
            qi_select_calibrated_proposals(execution, request, provider, proposal_memory);
            if (execution->cursor != NULL || qi_select_completion_refusal(execution->receipt.refusal))
                break;
        }
    }
    PG_FINALLY();
    {
        qi_select_provider_depth--;
        MemoryContextSwitchTo(previous);
        execution->proposal_memory = proposal_memory;
        if (execution->cursor == NULL)
            qi_select_release(execution);
    }
    PG_END_TRY();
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

static void
qi_select_report(const QiSelectExecution *execution)
{
    const char *engine = execution->receipt.committed ? execution->provider->engine : execution->native_engine;
    const char *provider = execution->provider == NULL ? "none" : execution->provider->name;
    const char *protocol = (execution->request_context & QI_SELECT_BINARY) ?
        ((execution->request_context & QI_SELECT_TEXT) ? "mixed" : "binary") : "text";
    const char *invocation = "other";
    const char *profile = execution->benefit_evidence;
    size_t length;

    switch (execution->invocation)
    {
        case QI_SELECT_INVOKE_SIMPLE: invocation = "simple"; break;
        case QI_SELECT_INVOKE_CUSTOM_BIND: invocation = "custom_bind"; break;
        case QI_SELECT_INVOKE_GENERIC_BIND: invocation = "generic_bind"; break;
        case QI_SELECT_INVOKE_CURSOR: invocation = "cursor"; break;
        case QI_SELECT_INVOKE_SQL_EXECUTE: invocation = "sql_execute"; break;
        case QI_SELECT_INVOKE_SPI: invocation = "spi"; break;
        case QI_SELECT_INVOKE_OTHER: break;
    }

    snprintf(qi_select_route_receipt, sizeof(qi_select_route_receipt),
             "sequence=" UINT64_FORMAT ";engine=%s;eligible=%s;safe=%s;beneficial=%s"
             ";provider_scans=%u;reason=%s;delivery=%s;proposals=%u"
             ";invocation=%s;protocol=%s;provider=%s;plan=" UINT64_FORMAT ";profile=%s",
             ++qi_select_route_sequence, engine,
             execution->eligible ? "pass" : "unknown",
             execution->safe ? "pass" : "unknown",
             execution->benefit == QI_GATE_PASS ? "pass" :
             execution->benefit == QI_GATE_VETO ? "veto" :
             execution->benefit == QI_GATE_UNKNOWN ? "unknown" : "not_evaluated",
             execution->receipt.initialized_scans, execution->reason,
             !execution->receipt.committed ? "native" :
             execution->delivery == QI_SELECT_STREAMING ? "streaming" : "materialized",
             execution->proposals, invocation, protocol, provider, execution->plan_fingerprint,
             profile != NULL && strcspn(profile, ";\r\n") == strlen(profile) ? profile : "none");
    if (!execution->workload_measured)
        return;
    strlcat(qi_select_route_receipt, ";workload=", sizeof(qi_select_route_receipt));
    length = strlen(qi_select_route_receipt);
    for (unsigned int i = 0; i < QI_BENEFIT_AXIS_COUNT &&
         length < sizeof(qi_select_route_receipt) - 1; i++)
    {
        snprintf(qi_select_route_receipt + length, sizeof(qi_select_route_receipt) - length,
                 "%s" UINT64_FORMAT, i > 0 ? "," : "", (uint64) execution->workload.axis[i]);
        length = strlen(qi_select_route_receipt);
    }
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
    if (execution->rewindable && execution->cursor != NULL)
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

static void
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

static void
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

QiSelectExecution *
qi_select_route_active(void)
{
    return qi_select_running;
}

uint64
qi_select_route_receipt_sequence(void)
{
    return qi_select_route_sequence;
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
        request.context = (request.context & ~QI_SELECT_POSITIONED) |
            (execution->request_context & QI_SELECT_POSITIONED);
    execution->top_level_run = (request.context & QI_SELECT_TOP_LEVEL) != 0;
    if (!execution->evaluated)
    {
        execution->evaluated = true;
        execution->invocation = request.invocation;
        execution->request_context = request.context;
        qi_select_choose(execution, &request);
        if (!execution->top_level_run)
            elog(DEBUG1, "pg_qi nested SELECT engine=%s reason=%s proposals=%u scans=%u",
                 execution->receipt.committed ? execution->provider->engine : execution->native_engine,
                 execution->reason, execution->proposals, execution->receipt.initialized_scans);
        if (execution->receipt.committed)
        {
            if (desc->plannedstmt->parallelModeNeeded)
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
    if ((execution->contexts & request.context) != request.context ||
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

        execution->exhausted = true;
        execution->report_run = false;
        /* As on success, the client's receipt also covers a nested run of an executor the client started. */
        qi_select_note_failure(execution->top_level_run || execution->client_started, failure_sqlstate, "run",
                               reason, provider);
        /* The trace can fail, so the provider cursor and the lease are released before it. */
        qi_select_release(execution);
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
    {
        qi_select_report(execution);
        execution->reported = true;
        elog(DEBUG1, "pg_qi SELECT %s", qi_select_route_receipt);
    }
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

static Node *
qi_select_unexpected_carrier(CustomScan *plan)
{
    (void) plan;
    elog(ERROR, "SELECT carrier reached the executor without its original plan");
    return NULL;
}

/*
 * Only a superuser reads the receipt. The utilities that change the session's
 * roles reset it; a role change without one of them, such as SET LOCAL ROLE
 * reverting at transaction end, an aborted SET ROLE or set_config('role'),
 * does not. The role that a SECURITY DEFINER function or a function's SET
 * clause takes on for its duration does not matter, wherever that function
 * runs.
 */
static const char *
qi_select_route_show(void)
{
    if (!superuser())
        return "denied";
    return qi_select_route_receipt;
}

void
qi_select_route_reset(void)
{
    MemSet(qi_select_capacity_failures, 0, sizeof(qi_select_capacity_failures));
    qi_select_next_failure = 0;
    strlcpy(qi_select_route_receipt, "none", sizeof(qi_select_route_receipt));
}

void
qi_select_route_init(planner_hook_type downstream)
{
    qi_select_downstream_planner = downstream;
    qi_loaded_build_id((const void *) standard_planner, qi_select_postgres_build);
    qi_loaded_build_id((const void *) qi_select_route_init, qi_select_router_build);
    RegisterCustomScanMethods(&qi_select_carrier_methods);
    DefineCustomStringVariable("pg_qi.qualified_evidence",
                               "Reports evidence for the last execution-time local SELECT decision.",
                               NULL, &qi_select_route_placeholder, "", PGC_INTERNAL,
                               GUC_NO_SHOW_ALL | GUC_NOT_IN_SAMPLE, NULL, NULL,
                               qi_select_route_show);
    DefineCustomIntVariable("pg_qi.qualified_evidence_version",
                            "Reports the version of the fields and reason codes in pg_qi.qualified_evidence.",
                            NULL, &qi_select_receipt_version, QI_SELECT_RECEIPT_VERSION,
                            QI_SELECT_RECEIPT_VERSION, QI_SELECT_RECEIPT_VERSION, PGC_INTERNAL,
                            GUC_NOT_IN_SAMPLE, NULL, NULL, NULL);
}
