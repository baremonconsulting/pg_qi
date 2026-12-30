/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#include "postgres.h"

#include <math.h>

#include "access/htup_details.h"
#include "access/transam.h"
#include "access/xact.h"
#include "catalog/catalog.h"
#include "catalog/pg_am_d.h"
#include "catalog/pg_class.h"
#include "catalog/pg_proc.h"
#include "fmgr.h"
#include "nodes/nodeFuncs.h"
#include "pg_qi/qi_select.h"
#include "tcop/pquery.h"
#include "utils/acl.h"
#include "utils/lsyscache.h"
#include "utils/plancache.h"
#include "utils/portal.h"
#include "utils/snapmgr.h"
#include "utils/syscache.h"
#include "varatt.h"

#define QI_SELECT_MAX_DEPTH 48
#define QI_SELECT_MAX_NODES 2048
#define QI_SELECT_MAX_RELATIONS 64
#define QI_SELECT_MAX_SLOTS 64
#define QI_SELECT_MAX_VALUE_BYTES (64 * 1024)

typedef struct QiSelectWalk
{
    ParamListInfo params;
    QiSelectEvidence evidence;
    uint32 depth;
    uint64 seen_parameters;
    Size value_bytes;
    bool unbound_parameter;
    const PgDuckdbLocalReadTypeCatalog *types;
} QiSelectWalk;

static bool qi_select_walk(Node *node, void *context);

const PgDuckdbLocalReadTypeCatalog *
qi_select_provider_types(void)
{
    const PgDuckdbLocalReadTypeCatalog *catalog =
        *find_rendezvous_variable(PGDUCKDB_LOCAL_TYPES_SLOT);
    Size source_length;

    if (catalog == NULL || catalog->version != PGDUCKDB_LOCAL_TYPES_VERSION ||
        catalog->size != sizeof(*catalog) || catalog->postgres_version != PG_VERSION_NUM ||
        catalog->transport_revision == 0 || catalog->supports_transport == NULL ||
        catalog->provider_version == NULL || catalog->provider_version[0] == '\0' ||
        catalog->engine_source_id == NULL)
        return NULL;
    source_length = strnlen(catalog->engine_source_id, sizeof(QI_EXPECTED_DUCKDB_SHA));
    if (source_length < 8 || source_length >= sizeof(QI_EXPECTED_DUCKDB_SHA) ||
        strncmp(catalog->engine_source_id, QI_EXPECTED_DUCKDB_SHA, source_length) != 0)
        return NULL;
    return catalog;
}

static void
qi_select_type_use(QiSelectWalk *walk, Oid oid, int32 typmod, Oid collation, bool storage)
{
    PgDuckdbLocalReadType type = {oid, typmod, collation};

    walk->evidence.type_uses++;
    if (walk->types != NULL && walk->types->supports_transport(type, storage))
        walk->evidence.supported_type_uses++;
}

static bool
qi_select_stop(QiSelectWalk *walk, QiSelectReason reason)
{
    walk->evidence.preflight = reason;
    return true;
}

static bool
qi_select_value(QiSelectWalk *walk, int16 length, bool is_null, Datum value)
{
    Size bytes;

    if (length != -1 && length <= 0)
        return qi_select_stop(walk, QI_SELECT_UNQUALIFIED_TYPE);
    if (is_null)
        return false;
    if (length == -1)
    {
        const struct varlena *datum = (const struct varlena *) DatumGetPointer(value);

        if (datum == NULL || VARATT_IS_EXTERNAL(datum) || VARATT_IS_COMPRESSED(datum))
            return qi_select_stop(walk, QI_SELECT_UNQUALIFIED_PARAMETER);
        bytes = VARSIZE_ANY(datum);
    }
    else
        bytes = Max((Size) length, sizeof(Datum));
    if (bytes > QI_SELECT_MAX_VALUE_BYTES - walk->value_bytes)
        return qi_select_stop(walk, QI_SELECT_BUDGET);
    walk->value_bytes += bytes;
    return false;
}

static bool
qi_select_param(const Param *param, QiSelectWalk *walk)
{
    const ParamExternData *value;
    uint64 bit;

    if (!OidIsValid(param->paramtype))
        return qi_select_stop(walk, QI_SELECT_UNQUALIFIED_TYPE);
    qi_select_type_use(walk, param->paramtype, param->paramtypmod, param->paramcollid, false);
    if (param->paramkind == PARAM_SUBLINK)
        return false;
    if (param->paramkind != PARAM_EXTERN || param->paramid <= 0 ||
        param->paramid > QI_SELECT_MAX_SLOTS)
        return qi_select_stop(walk, QI_SELECT_UNQUALIFIED_PARAMETER);
    if (walk->params == NULL || param->paramid > walk->params->numParams)
    {
        walk->unbound_parameter = true;
        return false;
    }
    if (walk->params->paramFetch != NULL || walk->params->paramCompile != NULL)
        return qi_select_stop(walk, QI_SELECT_UNQUALIFIED_PARAMETER);
    value = &walk->params->params[param->paramid - 1];
    if (value->ptype != param->paramtype || !(value->pflags & PARAM_FLAG_CONST))
        return qi_select_stop(walk, QI_SELECT_UNQUALIFIED_PARAMETER);

    bit = UINT64CONST(1) << (param->paramid - 1);
    if ((walk->seen_parameters & bit) == 0)
        walk->evidence.bound_slots++;
    walk->seen_parameters |= bit;
    return qi_select_value(walk, get_typlen(value->ptype), value->isnull, value->value);
}

static bool
qi_select_relation(const RangeTblEntry *entry, QiSelectWalk *walk)
{
    HeapTuple tuple;
    Form_pg_class relation;
    bool local_heap;
    bool rls;

    if (++walk->evidence.relations > QI_SELECT_MAX_RELATIONS)
        return qi_select_stop(walk, QI_SELECT_BUDGET);
    if (entry->tablesample != NULL || entry->relkind != RELKIND_RELATION ||
        IsCatalogRelationOid(entry->relid))
        return qi_select_stop(walk, QI_SELECT_UNQUALIFIED_RELATION);

    tuple = SearchSysCache1(RELOID, ObjectIdGetDatum(entry->relid));
    if (!HeapTupleIsValid(tuple))
        return qi_select_stop(walk, QI_SELECT_UNQUALIFIED_RELATION);
    relation = (Form_pg_class) GETSTRUCT(tuple);
    rls = relation->relrowsecurity || relation->relforcerowsecurity;
    local_heap = relation->relkind == RELKIND_RELATION &&
        relation->relpersistence == RELPERSISTENCE_PERMANENT &&
        relation->relam == HEAP_TABLE_AM_OID && !relation->relispartition &&
        !(entry->inh && relation->relhassubclass);
    ReleaseSysCache(tuple);

    if (rls)
        return qi_select_stop(walk, QI_SELECT_SECURITY_CONTEXT);
    if (!local_heap)
        return qi_select_stop(walk, QI_SELECT_UNQUALIFIED_RELATION);
    return false;
}

static bool
qi_select_rte(const RangeTblEntry *entry, QiSelectWalk *walk)
{
    if (entry->security_barrier || entry->securityQuals != NIL ||
        entry->relkind == RELKIND_VIEW)
        return qi_select_stop(walk, QI_SELECT_SECURITY_CONTEXT);

    switch (entry->rtekind)
    {
        case RTE_RELATION:
            return qi_select_relation(entry, walk);
        case RTE_CTE:
            if (entry->self_reference)
                return qi_select_stop(walk, QI_SELECT_UNQUALIFIED_RELATION);
            return false;
        case RTE_SUBQUERY:
        case RTE_JOIN:
        case RTE_VALUES:
        case RTE_RESULT:
#if PG_VERSION_NUM >= 180000
        case RTE_GROUP:
#endif
            return false;
        default:
            return qi_select_stop(walk, QI_SELECT_UNQUALIFIED_RELATION);
    }
}

static bool
qi_select_query(Query *query, QiSelectWalk *walk)
{
    ListCell *cell;

    if (query->commandType != CMD_SELECT || query->utilityStmt != NULL)
        return qi_select_stop(walk, QI_SELECT_COMMAND);
    if (query->hasModifyingCTE || query->rowMarks != NIL || query->hasForUpdate)
        return qi_select_stop(walk, QI_SELECT_SIDE_EFFECTS);
    if (query->hasRowSecurity || query->withCheckOptions != NIL)
        return qi_select_stop(walk, QI_SELECT_SECURITY_CONTEXT);
    if (query->hasRecursive || query->hasTargetSRFs || query->groupingSets != NIL)
        return qi_select_stop(walk, QI_SELECT_UNQUALIFIED_NODE);
    if (list_length(query->rteperminfos) > QI_SELECT_MAX_RELATIONS)
        return qi_select_stop(walk, QI_SELECT_BUDGET);
    foreach(cell, query->rteperminfos)
    {
        const RTEPermissionInfo *perms = lfirst_node(RTEPermissionInfo, cell);

        if (OidIsValid(perms->checkAsUser) ||
            (perms->requiredPerms & ~ACL_SELECT) != 0)
            return qi_select_stop(walk, QI_SELECT_SECURITY_CONTEXT);
    }

    return query_tree_walker(query, qi_select_walk, walk,
                             QTW_EXAMINE_RTES_BEFORE | QTW_EXAMINE_SORTGROUP);
}

static bool
qi_select_function(Oid function, void *context)
{
    QiSelectWalk *walk = context;
    HeapTuple tuple;
    Form_pg_proc proc;
    bool effectful;
    bool needs_context;

    tuple = SearchSysCache1(PROCOID, ObjectIdGetDatum(function));
    if (!HeapTupleIsValid(tuple))
        return qi_select_stop(walk, QI_SELECT_UNQUALIFIED_OPERATION);
    proc = (Form_pg_proc) GETSTRUCT(tuple);
    effectful = proc->provolatile == PROVOLATILE_VOLATILE;
    needs_context = proc->prosecdef;
    ReleaseSysCache(tuple);
    if (effectful)
        return qi_select_stop(walk, QI_SELECT_SIDE_EFFECTS);
    if (needs_context)
        return qi_select_stop(walk, QI_SELECT_SECURITY_CONTEXT);
    return false;
}

static bool
qi_select_node(Node *node, QiSelectWalk *walk)
{
    switch (nodeTag(node))
    {
        case T_Query:
            return qi_select_query((Query *) node, walk);
        case T_RangeTblEntry:
            return qi_select_rte((RangeTblEntry *) node, walk);
        case T_Var:
        {
            const Var *var = (const Var *) node;

            if (var->varattno <= 0)
                return qi_select_stop(walk, QI_SELECT_UNQUALIFIED_NODE);
            qi_select_type_use(walk, var->vartype, var->vartypmod, var->varcollid, true);
            return !OidIsValid(var->vartype) &&
                qi_select_stop(walk, QI_SELECT_UNQUALIFIED_TYPE);
        }
        case T_Const:
        {
            const Const *constant = (const Const *) node;

            if (!OidIsValid(constant->consttype))
                return qi_select_stop(walk, QI_SELECT_UNQUALIFIED_TYPE);
            qi_select_type_use(walk, constant->consttype,
                               constant->consttypmod, constant->constcollid, false);
            if (++walk->evidence.literal_slots > QI_SELECT_MAX_SLOTS)
                return qi_select_stop(walk, QI_SELECT_BUDGET);
            return qi_select_value(walk, constant->constlen,
                                   constant->constisnull, constant->constvalue);
        }
        case T_Param:
            return qi_select_param((Param *) node, walk);
        case T_OpExpr:
        case T_DistinctExpr:
        case T_NullIfExpr:
            if (qi_select_function(get_opcode(((OpExpr *) node)->opno), walk))
                return true;
            break;
        case T_ScalarArrayOpExpr:
            if (qi_select_function(get_opcode(((ScalarArrayOpExpr *) node)->opno), walk))
                return true;
            break;
        case T_SortGroupClause:
        {
            const SortGroupClause *clause = (const SortGroupClause *) node;

            return qi_select_function(get_opcode(clause->eqop), walk) ||
                (OidIsValid(clause->sortop) &&
                 qi_select_function(get_opcode(clause->sortop), walk));
        }
        case T_SetOperationStmt:
        {
            const SetOperationStmt *operation = (const SetOperationStmt *) node;

            if (qi_select_walk((Node *) operation->groupClauses, walk))
                return true;
            break;
        }
        case T_RelabelType:
        {
            const RelabelType *cast = (const RelabelType *) node;

            if (!OidIsValid(cast->resulttype))
                return qi_select_stop(walk, QI_SELECT_UNQUALIFIED_TYPE);
            qi_select_type_use(walk, cast->resulttype,
                               cast->resulttypmod, cast->resultcollid, false);
            break;
        }
        case T_NextValueExpr:
            return qi_select_stop(walk, QI_SELECT_SIDE_EFFECTS);
        default:
            if (check_functions_in_node(node, qi_select_function, walk))
                return true;
            break;
    }

    return expression_tree_walker(node, qi_select_walk, walk);
}

static bool
qi_select_walk(Node *node, void *context)
{
    QiSelectWalk *walk = context;
    bool stopped;

    if (node == NULL)
        return false;
    if (walk->depth >= QI_SELECT_MAX_DEPTH ||
        walk->evidence.nodes >= QI_SELECT_MAX_NODES)
        return qi_select_stop(walk, QI_SELECT_BUDGET);

    walk->depth++;
    walk->evidence.nodes++;
    walk->evidence.max_depth = Max(walk->evidence.max_depth, walk->depth);
    stopped = qi_select_node(node, walk);
    walk->depth--;
    return stopped;
}

QiSelectEvidence
qi_select_preflight(Query *query, ParamListInfo params)
{
    QiSelectWalk walk = {
        .params = params,
        .types = qi_select_provider_types(),
        .evidence.planning_with_params = params != NULL,
        .evidence.transaction_block = IsInTransactionBlock(true)
    };

    if (walk.types != NULL)
        walk.evidence.transport_revision = walk.types->transport_revision;

    if (query == NULL)
        walk.evidence.preflight = QI_SELECT_COMMAND;
    else if (!qi_select_walk((Node *) query, &walk))
        walk.evidence.preflight = walk.unbound_parameter ? QI_SELECT_UNBOUND_PARAMETER :
            walk.evidence.relations > 0 ? QI_SELECT_PREFLIGHT_PASSED : QI_SELECT_NO_TABLE;

    switch (walk.evidence.preflight)
    {
        case QI_SELECT_COMMAND:
            walk.evidence.eligible = QI_GATE_VETO;
            break;
        case QI_SELECT_SECURITY_CONTEXT:
        case QI_SELECT_SIDE_EFFECTS:
            walk.evidence.eligible = QI_GATE_UNKNOWN;
            walk.evidence.safe = QI_GATE_VETO;
            break;
        case QI_SELECT_PREFLIGHT_PASSED:
            /*
             * A complete preflight is a candidate. Physical provider identity,
             * semantic equivalence and the calibrated saving are separate.
             */
            walk.evidence.eligible = QI_GATE_UNKNOWN;
            walk.evidence.safe = QI_GATE_UNKNOWN;
            walk.evidence.beneficial = QI_GATE_UNKNOWN;
            break;
        default:
            walk.evidence.eligible = QI_GATE_UNKNOWN;
            break;
    }
    return walk.evidence;
}

void
qi_select_observe_plan(QiSelectEvidence *evidence, const PlannedStmt *plan,
                       QiShadowEngine observed_engine)
{
    const Plan *root;

    if (evidence->preflight != QI_SELECT_PREFLIGHT_PASSED ||
        observed_engine != QI_SHADOW_ENGINE_UNKNOWN ||
        plan == NULL || plan->commandType != CMD_SELECT || plan->planTree == NULL)
        return;
    root = plan->planTree;
    if (isfinite(root->startup_cost) && root->startup_cost >= 0 &&
        isfinite(root->total_cost) && root->total_cost >= root->startup_cost &&
        isfinite(root->plan_rows) && root->plan_rows >= 0 && root->plan_width >= 0)
    {
        evidence->native_estimate = (QiSelectNativeEstimate) {
            .startup_cost = root->startup_cost,
            .total_cost = root->total_cost,
            .rows = root->plan_rows,
            .width = root->plan_width,
            .known = true
        };
    }

    switch (nodeTag(root))
    {
        case T_SeqScan:
            evidence->native_root = QI_SELECT_NATIVE_SEQ_SCAN;
            break;
        case T_IndexScan:
            evidence->native_root = QI_SELECT_NATIVE_INDEX_SCAN;
            break;
        case T_IndexOnlyScan:
            evidence->native_root = QI_SELECT_NATIVE_INDEX_ONLY_SCAN;
            break;
        case T_BitmapHeapScan:
            evidence->native_root = QI_SELECT_NATIVE_BITMAP_HEAP_SCAN;
            break;
        case T_Agg:
            evidence->native_root = QI_SELECT_NATIVE_AGG;
            break;
        default:
            evidence->native_root = QI_SELECT_NATIVE_OTHER;
            break;
    }
}

void
qi_select_observe_execution(QiSelectEvidence *evidence,
                            const QueryDesc *query_desc, bool exact_plan,
                            bool sql_execute, int executor_flags)
{
    Portal portal = ActivePortal;

    /*
     * A structural fingerprint can attribute telemetry after a PostgreSQL
     * copy, but cannot prove the identity at a future selection boundary.
     */
    if (executor_flags != 0 || portal == NULL ||
        portal->status != PORTAL_DEFINED || portal->strategy != PORTAL_ONE_SELECT ||
        portal->commandTag != CMDTAG_SELECT || portal->queryDesc != NULL ||
        list_length(portal->stmts) != 1 ||
        linitial(portal->stmts) != query_desc->plannedstmt)
        return;

    evidence->exact_plan = exact_plan;
    evidence->execution_snapshot = ActiveSnapshotSet() &&
        GetActiveSnapshot() == query_desc->snapshot &&
        IsMVCCSnapshot(query_desc->snapshot);
    if (sql_execute)
    {
        evidence->origin = QI_SELECT_ORIGIN_SQL_EXECUTE;
        return;
    }

    if (portal->cplan == NULL)
    {
        if (exact_plan && !portal->visible && portal->name[0] == '\0' &&
            portal->prepStmtName == NULL && query_desc->params == NULL &&
            !evidence->planning_with_params)
            evidence->origin = QI_SELECT_ORIGIN_SIMPLE;
        return;
    }

    if (portal->cplan->stmt_list != portal->stmts ||
        query_desc->params != portal->portalParams)
        return;
    if (evidence->planning_with_params)
    {
        if (query_desc->params != NULL && query_desc->params->numParams > 0
#if PG_VERSION_NUM >= 190000
            && query_desc->plannedstmt->planOrigin == PLAN_STMT_CACHE_CUSTOM
#endif
            )
            evidence->origin = QI_SELECT_ORIGIN_CUSTOM_BIND;
        return;
    }

#if PG_VERSION_NUM >= 190000
    if (query_desc->plannedstmt->planOrigin != PLAN_STMT_CACHE_GENERIC)
        return;
#endif
    evidence->origin = query_desc->params == NULL || query_desc->params->numParams == 0
        ? QI_SELECT_ORIGIN_PARAMETERLESS_BIND : QI_SELECT_ORIGIN_GENERIC_BIND;
}

const char *
qi_select_reason_name(QiSelectReason reason)
{
    switch (reason)
    {
        case QI_SELECT_NOT_OBSERVED: return "not_observed";
        case QI_SELECT_PREFLIGHT_PASSED: return "preflight_passed";
        case QI_SELECT_COMMAND: return "command";
        case QI_SELECT_SECURITY_CONTEXT: return "security_context";
        case QI_SELECT_SIDE_EFFECTS: return "side_effects";
        case QI_SELECT_UNQUALIFIED_RELATION: return "unqualified_relation";
        case QI_SELECT_UNQUALIFIED_NODE: return "unqualified_node";
        case QI_SELECT_UNQUALIFIED_TYPE: return "unqualified_type";
        case QI_SELECT_UNQUALIFIED_OPERATION: return "unqualified_operation";
        case QI_SELECT_UNBOUND_PARAMETER: return "unbound_parameter";
        case QI_SELECT_UNQUALIFIED_PARAMETER: return "unqualified_parameter";
        case QI_SELECT_BUDGET: return "budget";
        case QI_SELECT_NO_TABLE: return "no_table";
    }
    return "not_observed";
}

const char *
qi_select_native_root_name(QiSelectNativeRoot root)
{
    switch (root)
    {
        case QI_SELECT_NATIVE_UNOBSERVED: return "unobserved";
        case QI_SELECT_NATIVE_SEQ_SCAN: return "seq_scan";
        case QI_SELECT_NATIVE_INDEX_SCAN: return "index_scan";
        case QI_SELECT_NATIVE_INDEX_ONLY_SCAN: return "index_only_scan";
        case QI_SELECT_NATIVE_BITMAP_HEAP_SCAN: return "bitmap_heap_scan";
        case QI_SELECT_NATIVE_AGG: return "agg";
        case QI_SELECT_NATIVE_OTHER: return "other";
    }
    return "unobserved";
}

const char *
qi_select_origin_name(QiSelectOrigin origin)
{
    switch (origin)
    {
        case QI_SELECT_ORIGIN_UNPROVED: return "unproved";
        case QI_SELECT_ORIGIN_SIMPLE: return "simple";
        case QI_SELECT_ORIGIN_CUSTOM_BIND: return "custom_bind";
        case QI_SELECT_ORIGIN_GENERIC_BIND: return "generic_bind";
        case QI_SELECT_ORIGIN_PARAMETERLESS_BIND: return "parameterless_bind";
        case QI_SELECT_ORIGIN_SQL_EXECUTE: return "sql_execute";
    }
    return "unproved";
}
