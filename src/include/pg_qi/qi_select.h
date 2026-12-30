/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#ifndef PG_QI_QI_SELECT_H
#define PG_QI_QI_SELECT_H

#include "postgres.h"

#include "executor/execdesc.h"
#include "nodes/params.h"
#include "nodes/parsenodes.h"
#include "nodes/plannodes.h"
#include "pg_qi/pgduckdb_local_types.h"
#include "pg_qi/qi_decision_v2.h"

typedef enum QiSelectReason
{
    QI_SELECT_NOT_OBSERVED = 0,
    QI_SELECT_PREFLIGHT_PASSED,
    QI_SELECT_COMMAND,
    QI_SELECT_SECURITY_CONTEXT,
    QI_SELECT_SIDE_EFFECTS,
    QI_SELECT_UNQUALIFIED_RELATION,
    QI_SELECT_UNQUALIFIED_NODE,
    QI_SELECT_UNQUALIFIED_TYPE,
    QI_SELECT_UNQUALIFIED_OPERATION,
    QI_SELECT_UNBOUND_PARAMETER,
    QI_SELECT_UNQUALIFIED_PARAMETER,
    QI_SELECT_BUDGET,
    QI_SELECT_NO_TABLE
} QiSelectReason;

typedef enum QiSelectNativeRoot
{
    QI_SELECT_NATIVE_UNOBSERVED = 0,
    QI_SELECT_NATIVE_SEQ_SCAN,
    QI_SELECT_NATIVE_INDEX_SCAN,
    QI_SELECT_NATIVE_INDEX_ONLY_SCAN,
    QI_SELECT_NATIVE_BITMAP_HEAP_SCAN,
    QI_SELECT_NATIVE_AGG,
    QI_SELECT_NATIVE_OTHER
} QiSelectNativeRoot;

typedef enum QiSelectOrigin
{
    QI_SELECT_ORIGIN_UNPROVED = 0,
    QI_SELECT_ORIGIN_SIMPLE,
    QI_SELECT_ORIGIN_CUSTOM_BIND,
    QI_SELECT_ORIGIN_GENERIC_BIND,
    QI_SELECT_ORIGIN_PARAMETERLESS_BIND,
    QI_SELECT_ORIGIN_SQL_EXECUTE
} QiSelectOrigin;

typedef struct QiSelectNativeEstimate
{
    double startup_cost;
    double total_cost;
    double rows;
    int width;
    bool known;
} QiSelectNativeEstimate;

typedef struct QiSelectEvidence
{
    QiSelectReason preflight;
    QiGateState eligible;
    QiGateState safe;
    QiGateState beneficial;
    QiSelectNativeRoot native_root;
    QiSelectNativeEstimate native_estimate;
    QiSelectOrigin origin;
    uint32 nodes;
    uint32 max_depth;
    uint32 relations;
    uint32 literal_slots;
    uint32 bound_slots;
    uint32 type_uses;
    uint32 supported_type_uses;
    uint32 transport_revision;
    bool planning_with_params;
    bool transaction_block;
    bool execution_snapshot;
    bool exact_plan;
} QiSelectEvidence;

extern QiSelectEvidence qi_select_preflight(Query *query, ParamListInfo params);
extern const PgDuckdbLocalReadTypeCatalog *qi_select_provider_types(void);
extern void qi_select_observe_plan(QiSelectEvidence *evidence,
                                   const PlannedStmt *plan,
                                   QiShadowEngine observed_engine);
extern void qi_select_observe_execution(QiSelectEvidence *evidence,
                                        const QueryDesc *query_desc,
                                        bool exact_plan, bool sql_execute,
                                        int executor_flags);
extern const char *qi_select_reason_name(QiSelectReason reason);
extern const char *qi_select_native_root_name(QiSelectNativeRoot root);
extern const char *qi_select_origin_name(QiSelectOrigin origin);

#endif /* PG_QI_QI_SELECT_H */
