/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 *
 * Isolated feasibility test. Carry the rewritten Query across CachedPlan's
 * deep copy and preserve the ordinary plan through the executor boundary.
 */

#include "postgres.h"

#include "executor/executor.h"
#include "fmgr.h"
#include "miscadmin.h"
#include "nodes/extensible.h"
#include "nodes/makefuncs.h"
#include "nodes/nodeFuncs.h"
#include "pg_qi/planner_compat.h"
#include "tcop/pquery.h"
#include "utils/guc.h"
#include "utils/snapmgr.h"
#if PG_QI_LAB_PREVIEW
#include <signal.h>

#include "access/table.h"
#include "catalog/catalog.h"
#include "tcop/utility.h"
#include "catalog/objectaccess.h"
#include "catalog/pg_am_d.h"
#include "catalog/pg_class.h"
#include "catalog/pg_type_d.h"
#include "pgduckdb/pgduckdb_local_read.h"
#include "utils/datum.h"
#include "utils/lsyscache.h"
#include "utils/memutils.h"
#include "utils/rel.h"
#endif

PG_MODULE_MAGIC;

void _PG_init(void);

static qi_planner_fn_type previous_planner = NULL;
static ExecutorStart_hook_type previous_start = NULL;
static bool lab_enabled = false;
static char *last_start_placeholder = NULL;
static char last_start[256] = "none";
static unsigned int starts = 0;
#if PG_QI_LAB_PREVIEW
static bool preview_enabled = false;
static bool inspect_enabled = false;
static volatile bool preview_running = false;
static unsigned int preview_nested = 0;
static char *preview_receipt_placeholder = NULL;
static char preview_receipt[256] = "none";
static bool adopt_enabled = false;
static bool decline_adoption = false;
static bool mismatch_slot = false;
static bool mismatch_provider = false;
static bool cancel_on_scan = false;
static bool error_on_scan = false;
static volatile bool adoption_running = false;
static bool adoption_vote_accepted = false;
static int utility_depth = 0;
static ProcessUtility_hook_type previous_utility = NULL;
static unsigned int adoption_nested = 0;
static char *adoption_receipt_placeholder = NULL;
static char adoption_receipt[256] = "none";
static uint64 adoption_sequence = 0;

static Node *create_carrier_state(CustomScan *carrier);
#endif

#if !PG_QI_LAB_PREVIEW
static Node *
create_carrier_state(CustomScan *carrier)
{
    (void) carrier;
    elog(ERROR, "carrier reached node initialisation without an executor envelope");
    pg_unreachable();
}
#endif

static const CustomScanMethods carrier_methods = {
    .CustomName = "PgQiSelectCarrierLab",
    .CreateCustomScanState = create_carrier_state
};

typedef struct CarrierParameters
{
    ParamListInfo params;
    unsigned int uses;
    bool typed;
} CarrierParameters;

static bool
walk_parameters(Node *node, void *context)
{
    CarrierParameters *parameters = context;

    if (node == NULL)
        return false;
    if (IsA(node, Query))
        return query_tree_walker((Query *) node, walk_parameters, context, 0);
    if (IsA(node, Param))
    {
        const Param *param = (Param *) node;

        if (param->paramkind == PARAM_EXTERN)
        {
            parameters->uses++;
            if (param->paramid <= 0 || parameters->params == NULL ||
                param->paramid > parameters->params->numParams ||
                parameters->params->params[param->paramid - 1].ptype != param->paramtype)
                parameters->typed = false;
        }
        return false;
    }
    return expression_tree_walker(node, walk_parameters, context);
}

#if PG_QI_LAB_PREVIEW
typedef struct CarrierPreviewBindings
{
    ParamListInfo params;
    List *slots;
} CarrierPreviewBindings;

static const PgDuckdbLocalReadProbe *
local_read_provider(void)
{
    static const PgDuckdbLocalReadProbe incompatible = {.version = 0};
    const PgDuckdbLocalReadProbe *api = mismatch_provider ? &incompatible :
        *find_rendezvous_variable(PGDUCKDB_LOCAL_READ_PROBE_SLOT);
    const PgDuckdbLocalReadTypeCatalog *catalog;

    if (api == NULL || api->version != PGDUCKDB_LOCAL_READ_PROBE_VERSION ||
        api->interface_size != sizeof(*api) ||
        api->receipt_size != sizeof(PgDuckdbLocalReadProbeResult))
        return NULL;
    catalog = api->types;
    if (catalog == NULL || catalog != *find_rendezvous_variable(PGDUCKDB_LOCAL_TYPES_SLOT) ||
        catalog->version != PGDUCKDB_LOCAL_TYPES_VERSION || catalog->size != sizeof(*catalog) ||
        catalog->postgres_version != PG_VERSION_NUM ||
        catalog->transport_revision != PGDUCKDB_LOCAL_READ_TRANSPORT_REVISION ||
        catalog->provider_version == NULL || catalog->engine_source_id == NULL ||
        catalog->supports_transport == NULL)
        return NULL;
    return api;
}

static Node *
preview_bind_slots(Node *node, void *context)
{
    CarrierPreviewBindings *bindings = context;
    Const *value;
    Param *slot;

    if (node == NULL)
        return NULL;
    if (IsA(node, Query))
        return (Node *) query_tree_mutator((Query *) node, preview_bind_slots,
                                          context, 0);
    if (IsA(node, Const))
        value = (Const *) copyObject(node);
    else if (IsA(node, Param) && ((Param *) node)->paramkind == PARAM_EXTERN)
    {
        const Param *param = (Param *) node;
        const ParamExternData *input;
        int16 length;
        bool by_value;
        Datum datum;

        if (bindings->params == NULL || param->paramid <= 0 ||
            param->paramid > bindings->params->numParams)
            elog(ERROR, "missing typed parameter in carrier preview fixture");
        input = &bindings->params->params[param->paramid - 1];
        if (input->ptype != param->paramtype)
            elog(ERROR, "parameter types differ in carrier preview fixture");
        get_typlenbyval(param->paramtype, &length, &by_value);
        datum = input->isnull ? (Datum) 0 : datumCopy(input->value, by_value, length);
        value = makeConst(param->paramtype, param->paramtypmod, param->paramcollid,
                          length, datum, input->isnull, by_value);
    }
    else
        return expression_tree_mutator(node, preview_bind_slots, context);

    bindings->slots = lappend(bindings->slots, value);
    slot = makeNode(Param);
    slot->paramkind = PARAM_EXTERN;
    slot->paramid = list_length(bindings->slots);
    slot->paramtype = value->consttype;
    slot->paramtypmod = value->consttypmod;
    slot->paramcollid = value->constcollid;
    slot->location = -1;
    return (Node *) slot;
}

static void
run_preview(Query *typed, const PlannedStmt *native, ParamListInfo params)
{
    const PgDuckdbLocalReadProbe *api = local_read_provider();
    CarrierPreviewBindings bindings = {.params = params};
    PgDuckdbLocalReadProbeResult result;
    Query *parameterised;

    if (api == NULL)
        elog(ERROR, "local read probe interface is unavailable");
    if (ExecutorCheckPerms_hook != NULL ||
        !ExecCheckPermissions(native->rtable, native->permInfos, false))
        return;

    parameterised = (Query *) preview_bind_slots((Node *) typed, &bindings);
    preview_nested = 0;
    preview_running = true;
    PG_TRY();
    {
        if (inspect_enabled)
            api->inspect(parameterised, bindings.slots, &result);
        else
            api->preview(parameterised, bindings.slots, &result);
    }
    PG_FINALLY();
    {
        preview_running = false;
    }
    PG_END_TRY();
    snprintf(preview_receipt, sizeof(preview_receipt),
             "status=%d;slots=%d;cols=%u;type=%u;typmod=%d;no_shared_xact=%s;"
             "nested=%u;physical_plan=%s;always_rebind=%s;stopped=%s;"
             "pg_scans=%u;pushed=%s",
             result.status, list_length(bindings.slots), result.columns,
             result.columns == 1 ? result.types[0] : InvalidOid,
             result.columns == 1 ? result.typmods[0] : -1,
             result.no_shared_transaction ? "on" : "off", preview_nested,
             result.physical_plan ? "on" : "off",
             result.always_rebind ? "on" : "off",
             result.stopped_before_execution ? "on" : "off", result.postgres_scans,
             result.scan_pushdown ? "on" : "off");
}

static const char *
show_preview_receipt(void)
{
    return preview_receipt;
}

typedef struct CarrierState
{
    CustomScanState scan;
    MemoryContextCallback cleanup;
    const PgDuckdbLocalReadProbe *api;
    PgDuckdbLocalReadCursor *cursor;
    PlanState *native;
    Oid role_at_start;
    bool selected;
} CarrierState;

static SeqScan *
fixture_seqscan(Plan *source)
{
    if (IsA(source, Agg))
    {
        if (source->righttree != NULL || source->initPlan != NIL)
            return NULL;
        source = source->lefttree;
        if (source != NULL && IsA(source, Sort))
        {
            if (source->righttree != NULL || source->initPlan != NIL)
                return NULL;
            source = source->lefttree;
        }
    }
    if (source == NULL || !IsA(source, SeqScan) ||
        source->lefttree != NULL || source->righttree != NULL || source->initPlan != NIL)
        return NULL;
    return (SeqScan *) source;
}

static bool
is_adoption_fixture(Query *query, const PlannedStmt *native)
{
    RangeTblEntry *rte;
    RangeTblEntry *native_relation;
    RangeTblRef *from;
    SeqScan *source = fixture_seqscan(native->planTree);
    Index scanrelid;
    ListCell *cell;

    // The lab preserves heap locks acquired by the ordinary plan at Bind.
    // Index scans have their own executor-initialisation locks.
    if (source == NULL)
        return false;

    if (query->hasRowSecurity || query->hasForUpdate || query->hasTargetSRFs ||
        query->hasSubLinks || query->cteList != NIL || query->setOperations != NULL ||
        query->havingQual != NULL || query->groupClause != NIL || query->groupingSets != NIL ||
        query->sortClause != NIL || query->distinctClause != NIL ||
        query->limitOffset != NULL || query->limitCount != NULL ||
        list_length(query->rtable) != 1 || list_length(query->jointree->fromlist) != 1 ||
        list_length(query->rteperminfos) != 1 ||
        OidIsValid(linitial_node(RTEPermissionInfo, query->rteperminfos)->checkAsUser) ||
        native->subplans != NIL || native->planTree->initPlan != NIL ||
        native->planTree->targetlist == NIL)
        return false;

    rte = linitial_node(RangeTblEntry, query->rtable);
    if (!IsA(linitial(query->jointree->fromlist), RangeTblRef))
        return false;
    from = linitial_node(RangeTblRef, query->jointree->fromlist);
    if (from->rtindex != 1 || rte->rtekind != RTE_RELATION ||
        rte->relkind != RELKIND_RELATION || rte->tablesample != NULL ||
        list_length(native->planTree->targetlist) > PGDUCKDB_LOCAL_READ_MAX_COLUMNS)
        return false;

    scanrelid = source->scan.scanrelid;
    if (scanrelid == 0 || scanrelid > list_length(native->rtable))
        return false;
    native_relation = list_nth_node(RangeTblEntry, native->rtable, scanrelid - 1);
    if (native_relation->rtekind != RTE_RELATION || native_relation->relid != rte->relid)
        return false;

    foreach(cell, native->planTree->targetlist)
    {
        TargetEntry *target = lfirst_node(TargetEntry, cell);
        if (target->resjunk)
            return false;
    }
    return true;
}

static List *
carrier_targetlist(List *targetlist)
{
    List *result = NIL;
    ListCell *cell;

    foreach(cell, targetlist)
    {
        TargetEntry *target = lfirst_node(TargetEntry, cell);
        Node *expression = (Node *) target->expr;
        TargetEntry *output = copyObject(target);

        output->expr = (Expr *) makeVar(INDEX_VAR, target->resno, exprType(expression),
                                        exprTypmod(expression), exprCollation(expression), 0);
        result = lappend(result, output);
    }
    return result;
}

static bool
vote_for_fixture(const PgDuckdbLocalReadProbeResult *candidate, void *argument)
{
    TupleDesc descriptor = argument;
    unsigned int index;

    if (decline_adoption || !candidate->transport_attested || !candidate->semantics_attested ||
        candidate->columns != descriptor->natts)
        return false;
    for (index = 0; index < candidate->columns; index++)
    {
        Form_pg_attribute attribute = TupleDescAttr(descriptor, index);
        const PgDuckdbLocalReadType *destination = &candidate->destination[index];

        if (destination->oid != attribute->atttypid ||
            destination->typmod != attribute->atttypmod ||
            destination->collation != attribute->attcollation)
            return false;
    }
    adoption_vote_accepted = true;
    return true;
}

static Oid
fixture_heap(Query *original)
{
    Oid relid = linitial_node(RangeTblEntry, original->rtable)->relid;
    Relation relation;
    Form_pg_class form;
    bool ordinary;

    if (IsCatalogRelationOid(relid))
        return InvalidOid;
    relation = table_open(relid, NoLock);
    form = relation->rd_rel;
    ordinary = form->relam == HEAP_TABLE_AM_OID &&
               form->relpersistence == RELPERSISTENCE_PERMANENT &&
               !form->relhassubclass && !form->relispartition &&
               !form->relrowsecurity;

    table_close(relation, NoLock);
    return ordinary ? relid : InvalidOid;
}

static bool
try_adoption(CarrierState *state, Query *original, PgDuckdbLocalReadProbeResult *result)
{
    EState *estate = state->scan.ss.ps.state;
    CarrierParameters parameters = {.params = estate->es_param_list_info, .typed = true};
    CarrierPreviewBindings bindings = {.params = estate->es_param_list_info};
    Query *parameterised;
    Oid relation;

    if (!adopt_enabled || !lab_enabled || GetUserId() != state->role_at_start || !superuser() ||
        estate->es_instrument != 0 ||
        ExecutorCheckPerms_hook != NULL || object_access_hook != NULL || needs_fmgr_hook != NULL ||
        (parameters.params != NULL && parameters.params->paramFetch != NULL) ||
        ActivePortal == NULL || ActivePortal->status != PORTAL_ACTIVE ||
        ActivePortal->queryDesc == NULL || ActivePortal->queryDesc->estate != estate)
        return false;
    relation = fixture_heap(original);
    if (!OidIsValid(relation))
        return false;
    walk_parameters((Node *) original, &parameters);
    if (!parameters.typed)
        return false;
    state->api = local_read_provider();
    if (state->api == NULL)
        return false;
    parameterised = (Query *) preview_bind_slots((Node *) original, &bindings);
    if (mismatch_slot && bindings.slots != NIL)
        linitial_node(Const, bindings.slots)->consttypmod = 7;
    adoption_nested = 0;
    adoption_vote_accepted = false;
    adoption_running = true;
    PG_TRY();
    {
        state->cursor = state->api->adopt(parameterised, bindings.slots, relation,
                                           estate->es_snapshot, vote_for_fixture,
                                           state->scan.ss.ss_ScanTupleSlot->tts_tupleDescriptor,
                                           result);
    }
    PG_FINALLY();
    {
        adoption_running = false;
    }
    PG_END_TRY();
    return true;
}

static void
close_adoption(void *argument)
{
    CarrierState *state = argument;

    if (state->cursor != NULL)
    {
        state->api->close(state->cursor);
        state->cursor = NULL;
    }
}

static void
begin_carrier(CustomScanState *scan, EState *estate, int eflags)
{
    CarrierState *state = (CarrierState *) scan;
    CustomScan *plan = (CustomScan *) scan->ss.ps.plan;

    state->role_at_start = GetUserId();
    /*
     * Preserve the ordinary Bind-time permissions and relcache references.
     * Within this fixture the inner scan starts only on its first ExecProcNode.
     */
    state->native = ExecInitNode(linitial(plan->custom_plans), estate, eflags);
    scan->custom_ps = list_make1(state->native);
    state->cleanup.func = close_adoption;
    state->cleanup.arg = state;
    MemoryContextRegisterResetCallback(estate->es_query_cxt, &state->cleanup);
}

static TupleTableSlot *
execute_carrier(CustomScanState *scan)
{
    CarrierState *state = (CarrierState *) scan;
    PlanState *planstate = &scan->ss.ps;
    TupleTableSlot *slot = scan->ss.ss_ScanTupleSlot;
    MemoryContext old_context;
    bool has_row;

    if (!state->selected)
    {
        CustomScan *plan = (CustomScan *) planstate->plan;
        PgDuckdbLocalReadProbeResult result;
        TupleTableSlot *native_slot = NULL;
        PlanState *source = state->native;
        bool native_scan_started;
        bool proposed;

        state->selected = true;
        old_context = MemoryContextSwitchTo(planstate->state->es_query_cxt);
        proposed = try_adoption(state, linitial_node(Query, plan->custom_private), &result);
        MemoryContextSwitchTo(old_context);
        if (proposed && result.committed && state->cursor == NULL)
            elog(ERROR, "pg_duckdb committed without a cursor");
        if (state->cursor == NULL)
            native_slot = ExecProcNode(state->native);
        while (!IsA(source, SeqScanState))
            source = outerPlanState(source);
        native_scan_started = castNode(SeqScanState, source)->ss.ss_currentScanDesc != NULL;
        Assert(state->cursor == NULL || !native_scan_started);

        if (proposed)
            snprintf(adoption_receipt, sizeof(adoption_receipt),
                     "committed=%s;physical=%s;stopped=%s;pg_scans=%u;scan_inits=%u;"
                     "nested=%u;native_reads=%s;no_shared_xact=%s;sequence=" UINT64_FORMAT
                     ";status=%d;transport=%s;semantics=%s",
                     result.committed ? "on" : "off", result.physical_plan ? "on" : "off",
                     result.stopped_before_execution ? "on" : "off", result.postgres_scans,
                     result.scan_initializations, adoption_nested, native_scan_started ? "on" : "off",
                     result.no_shared_transaction ? "on" : "off", ++adoption_sequence,
                     result.status, result.transport_attested ? "on" : "off",
                     result.semantics_attested ? "on" : "off");
        else
            strlcpy(adoption_receipt, "native", sizeof(adoption_receipt));
        if (state->cursor == NULL)
            return native_slot;
    }
    if (state->cursor == NULL)
        return ExecProcNode(state->native);

    ExecClearTuple(slot);
    ResetExprContext(planstate->ps_ExprContext);
    old_context = MemoryContextSwitchTo(planstate->ps_ExprContext->ecxt_per_tuple_memory);
    has_row = state->api->next(state->cursor, slot);
    MemoryContextSwitchTo(old_context);
    return has_row ? ExecStoreVirtualTuple(slot) : slot;
}

static void
end_carrier(CustomScanState *scan)
{
    CarrierState *state = (CarrierState *) scan;

    ExecEndNode(state->native);
    close_adoption(state);
}

static void
rescan_carrier(CustomScanState *scan)
{
    CarrierState *state = (CarrierState *) scan;

    if (state->cursor == NULL)
        ExecReScan(state->native);
    else if (state->selected)
        elog(ERROR, "unexpected rescan of the adopted carrier fixture");
}

static const CustomExecMethods carrier_exec_methods = {
    .CustomName = "PgQiSelectCarrierLab",
    .BeginCustomScan = begin_carrier,
    .ExecCustomScan = execute_carrier,
    .EndCustomScan = end_carrier,
    .ReScanCustomScan = rescan_carrier
};

static Node *
create_carrier_state(CustomScan *carrier)
{
    CarrierState *state = palloc0(sizeof(*state));

    (void) carrier;
    NodeSetTag(&state->scan, T_CustomScanState);
    state->scan.methods = &carrier_exec_methods;
    return (Node *) state;
}

static const char *
show_adoption_receipt(void)
{
    return adoption_receipt;
}

static void
carrier_utility(PlannedStmt *stmt, const char *source, bool read_only,
                ProcessUtilityContext context, ParamListInfo params,
                QueryEnvironment *environment, DestReceiver *dest, QueryCompletion *completion)
{
    ProcessUtility_hook_type next = previous_utility ? previous_utility : standard_ProcessUtility;

    utility_depth++;
    PG_TRY();
    {
        next(stmt, source, read_only, context, params, environment, dest, completion);
    }
    PG_FINALLY();
    {
        utility_depth--;
    }
    PG_END_TRY();
}
#endif

QI_PLANNER_PROTO(carrier_planner)
{
    Query *original = NULL;
    PlannedStmt *planned;
    CustomScan *carrier;

    if (lab_enabled && parse->commandType == CMD_SELECT &&
        (ActivePortal == NULL || ActivePortal->queryDesc == NULL) &&
#if PG_QI_LAB_PREVIEW
        !preview_running && !adoption_running &&
#endif
        !parse->hasModifyingCTE && parse->rteperminfos != NIL)
        original = copyObject(parse);

    planned = QI_CALL_PLANNER(previous_planner ? previous_planner : standard_planner,
                               parse, query_string, cursor_options, bound_params,
                               QI_CURRENT_EXPLAIN_STATE);
    if (original == NULL || planned->planTree == NULL ||
        planned->parallelModeNeeded || IsA(planned->planTree, CustomScan))
        return planned;

    carrier = makeNode(CustomScan);
    carrier->methods = &carrier_methods;
    if (ExecSupportsBackwardScan(planned->planTree))
        carrier->flags |= CUSTOMPATH_SUPPORT_BACKWARD_SCAN;
    carrier->scan.plan.startup_cost = planned->planTree->startup_cost;
    carrier->scan.plan.total_cost = planned->planTree->total_cost;
    carrier->scan.plan.plan_rows = planned->planTree->plan_rows;
    carrier->scan.plan.plan_width = planned->planTree->plan_width;
    carrier->scan.plan.targetlist = planned->planTree->targetlist;
    carrier->custom_plans = list_make1(planned->planTree);
    carrier->custom_private = list_make1(original);
#if PG_QI_LAB_PREVIEW
    if (adopt_enabled && is_adoption_fixture(original, planned))
    {
        Plan *node;
        int last_node_id = 0;

        for (node = planned->planTree; node != NULL; node = node->lefttree)
            last_node_id = Max(last_node_id, node->plan_node_id);
        carrier->scan.plan.plan_node_id = last_node_id + 1;
        carrier->custom_scan_tlist = planned->planTree->targetlist;
        carrier->scan.plan.targetlist = carrier_targetlist(carrier->custom_scan_tlist);
    }
#endif
    planned->planTree = &carrier->scan.plan;
    return planned;
}

static void
carrier_executor_start(QueryDesc *desc, int eflags)
{
    PlannedStmt *envelope = desc->plannedstmt;
    Plan *root = envelope->planTree;

#if PG_QI_LAB_PREVIEW
    if (preview_running)
        preview_nested++;
    if (adoption_running)
    {
        adoption_nested++;
        if (adoption_vote_accepted && error_on_scan)
        {
            strlcpy(adoption_receipt, "accepted scan before error", sizeof(adoption_receipt));
            ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED), errmsg("injected local scan error")));
        }
        if (adoption_vote_accepted && cancel_on_scan)
        {
            strlcpy(adoption_receipt, "accepted scan before cancellation", sizeof(adoption_receipt));
            raise(SIGINT);
        }
    }
#endif
    if (root != NULL && IsA(root, CustomScan) &&
        ((CustomScan *) root)->methods == &carrier_methods)
    {
        const CustomScan *carrier = (CustomScan *) root;

#if PG_QI_LAB_PREVIEW
        if (adopt_enabled && lab_enabled && utility_depth == 0 &&
            !adoption_running && !preview_running &&
            carrier->custom_scan_tlist != NIL && eflags == 0 && desc->instrument_options == 0 &&
            ActivePortal != NULL && ActivePortal->commandTag == CMDTAG_SELECT &&
            !(ActivePortal->cursorOptions & (CURSOR_OPT_HOLD | CURSOR_OPT_SCROLL | CURSOR_OPT_FAST_PLAN)) &&
            ActivePortal->status == PORTAL_DEFINED && ActivePortal->strategy == PORTAL_ONE_SELECT &&
            ActivePortal->queryDesc == NULL && list_length(ActivePortal->stmts) == 1 &&
            linitial(ActivePortal->stmts) == envelope && desc->params == ActivePortal->portalParams)
            strlcpy(adoption_receipt, "pending", sizeof(adoption_receipt));
        else
#endif
        {
            PlannedStmt *execution_copy = palloc(sizeof(*execution_copy));
            CarrierParameters parameters = {.params = desc->params, .typed = true};
            const char *origin = "none";

            if (ActivePortal != NULL && ActivePortal->cplan != NULL)
                origin = "cached";
            else if (ActivePortal != NULL && !ActivePortal->visible)
                origin = "simple";

            walk_parameters((Node *) linitial(carrier->custom_private), &parameters);
            *execution_copy = *envelope;
            execution_copy->planTree = linitial(carrier->custom_plans);
            desc->plannedstmt = execution_copy;

#if PG_QI_LAB_PREVIEW
            if (preview_enabled && !preview_running && eflags == 0)
                run_preview(linitial(carrier->custom_private), execution_copy, desc->params);
#endif

            snprintf(last_start, sizeof(last_start),
                     "starts=%u;origin=%s;param_uses=%u;typed=%s;acl=%d;snapshot=%s",
                     ++starts, origin, parameters.uses, parameters.typed ? "on" : "off",
                     list_length(execution_copy->permInfos),
                     ActiveSnapshotSet() && GetActiveSnapshot() == desc->snapshot
                         ? "on" : "off");
        }
    }
    if (previous_start)
        previous_start(desc, eflags);
    else
        standard_ExecutorStart(desc, eflags);
}

static const char *
show_last_start(void)
{
    return last_start;
}

void
_PG_init(void)
{
    if (!process_shared_preload_libraries_in_progress)
        elog(ERROR, "the carrier feasibility test must be preloaded");

    DefineCustomBoolVariable("pg_qi_carrier_lab.enabled", NULL, NULL,
                             &lab_enabled, false, PGC_SUSET, 0,
                             NULL, NULL, NULL);
    DefineCustomStringVariable("pg_qi_carrier_lab.last_start", NULL, NULL,
                               &last_start_placeholder, "", PGC_INTERNAL,
                               GUC_NO_SHOW_ALL | GUC_NOT_IN_SAMPLE, NULL, NULL, show_last_start);
#if PG_QI_LAB_PREVIEW
    DefineCustomBoolVariable("pg_qi_carrier_lab.preview", NULL, NULL,
                             &preview_enabled, false, PGC_SUSET, 0,
                             NULL, NULL, NULL);
    DefineCustomBoolVariable("pg_qi_carrier_lab.inspect", NULL, NULL,
                             &inspect_enabled, false, PGC_SUSET, 0,
                             NULL, NULL, NULL);
    DefineCustomBoolVariable("pg_qi_carrier_lab.adopt", NULL, NULL,
                             &adopt_enabled, false, PGC_SUSET, 0,
                             NULL, NULL, NULL);
    DefineCustomBoolVariable("pg_qi_carrier_lab.decline", NULL, NULL,
                             &decline_adoption, false, PGC_SUSET, 0,
                             NULL, NULL, NULL);
    DefineCustomBoolVariable("pg_qi_carrier_lab.mismatch_slot", NULL, NULL,
                             &mismatch_slot, false, PGC_SUSET, 0,
                             NULL, NULL, NULL);
    DefineCustomBoolVariable("pg_qi_carrier_lab.mismatch_provider", NULL, NULL,
                             &mismatch_provider, false, PGC_SUSET, 0,
                             NULL, NULL, NULL);
    DefineCustomBoolVariable("pg_qi_carrier_lab.cancel_on_scan", NULL, NULL,
                             &cancel_on_scan, false, PGC_SUSET, 0,
                             NULL, NULL, NULL);
    DefineCustomBoolVariable("pg_qi_carrier_lab.error_on_scan", NULL, NULL,
                             &error_on_scan, false, PGC_SUSET, 0,
                             NULL, NULL, NULL);
    DefineCustomStringVariable("pg_qi_carrier_lab.last_preview", NULL, NULL,
                               &preview_receipt_placeholder, "", PGC_INTERNAL,
                               GUC_NO_SHOW_ALL | GUC_NOT_IN_SAMPLE, NULL, NULL, show_preview_receipt);
    DefineCustomStringVariable("pg_qi_carrier_lab.last_adoption", NULL, NULL,
                               &adoption_receipt_placeholder, "", PGC_INTERNAL,
                               GUC_NO_SHOW_ALL | GUC_NOT_IN_SAMPLE, NULL, NULL, show_adoption_receipt);
    previous_utility = ProcessUtility_hook;
    ProcessUtility_hook = carrier_utility;
#endif
    RegisterCustomScanMethods(&carrier_methods);
    previous_planner = planner_hook;
    planner_hook = carrier_planner;
    previous_start = ExecutorStart_hook;
    ExecutorStart_hook = carrier_executor_start;
}
