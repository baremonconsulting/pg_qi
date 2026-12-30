/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef PG_QI_SELECT_PROVIDER_H
#define PG_QI_SELECT_PROVIDER_H

#include "postgres.h"

#include "executor/execdesc.h"
#include "optimizer/planner.h"

#define QI_SELECT_PROVIDERS_SLOT "pg_qi.select_providers.14"
#define QI_SELECT_PROVIDER_VERSION 14U
#define QI_SELECT_TRANSPORT_VERSION 2U
#define QI_SELECT_PLAN_EVIDENCE_VERSION 3U
#define QI_SELECT_PLAN_NO_PARENT ((unsigned int) -1)

/*
 * Bits describe the actual execution, independently of the SQL syntax. A
 * candidate for an execution that can run again, which is a portal read in
 * parts or any executor outside a portal, must also declare every context of
 * a later run: TOP_LEVEL, NESTED, UTILITY, TRANSACTION, READ_ONLY,
 * SUBTRANSACTION and ROLE_CHANGED, and TEXT and BINARY when the formats can
 * change. pg_qi keeps an execution that WHERE CURRENT OF can reach native, so
 * no request carries POSITIONED and declaring it has no effect.
 */
#define QI_SELECT_TOP_LEVEL      (1U << 0)
#define QI_SELECT_NESTED         (1U << 1)
#define QI_SELECT_PORTAL         (1U << 2)
#define QI_SELECT_PARTIAL        (1U << 3)
#define QI_SELECT_SCROLL         (1U << 4)
#define QI_SELECT_HOLD           (1U << 5)
#define QI_SELECT_POSITIONED     (1U << 6)
#define QI_SELECT_READ_ONLY      (1U << 7)
#define QI_SELECT_TRANSACTION    (1U << 8)
#define QI_SELECT_TEXT           (1U << 9)
#define QI_SELECT_BINARY         (1U << 10)
#define QI_SELECT_UTILITY        (1U << 11)
#define QI_SELECT_SUBTRANSACTION (1U << 12)
#define QI_SELECT_ROLE_CHANGED   (1U << 13)

/* Each fact applies to the candidate, request and registered build together. */
#define QI_SELECT_PROVEN_VALUES        (1U << 0)
#define QI_SELECT_PROVEN_DESCRIPTOR    (1U << 1)
#define QI_SELECT_PROVEN_SEMANTICS     (1U << 2)
#define QI_SELECT_PROVEN_ORDER         (1U << 3)
#define QI_SELECT_PROVEN_SOURCES       (1U << 4)
#define QI_SELECT_PROVEN_AUTHORIZATION (1U << 5)
#define QI_SELECT_PROVEN_SNAPSHOT      (1U << 6)
#define QI_SELECT_PROVEN_SQLSTATE      (1U << 7)
#define QI_SELECT_PROVEN_RESOURCES     (1U << 8)
#define QI_SELECT_REQUIRED_PROOFS     ((1U << 9) - 1)

typedef enum QiSelectDelivery
{
    QI_SELECT_MATERIALIZED = 1,
    QI_SELECT_STREAMING
} QiSelectDelivery;

typedef enum QiSelectInvocation
{
    QI_SELECT_INVOKE_OTHER,
    QI_SELECT_INVOKE_SIMPLE,
    QI_SELECT_INVOKE_CUSTOM_BIND,
    QI_SELECT_INVOKE_GENERIC_BIND,
    QI_SELECT_INVOKE_CURSOR,
    QI_SELECT_INVOKE_SQL_EXECUTE,
    QI_SELECT_INVOKE_SPI
} QiSelectInvocation;

typedef enum QiSelectRefusal
{
    QI_SELECT_REFUSAL_NONE,
    QI_SELECT_REFUSAL_CONTEXT,
    QI_SELECT_REFUSAL_BINDING,
    QI_SELECT_REFUSAL_TRANSPORT,
    QI_SELECT_REFUSAL_SEMANTICS,
    QI_SELECT_REFUSAL_PLAN,
    QI_SELECT_REFUSAL_RESOURCE,
    /* An approved private materialization ran out of capacity before exposing rows. */
    QI_SELECT_REFUSAL_RESOURCE_COMPLETION,
    /*
     * An approved private materialization met a stored value it could not
     * read or convert before exposing rows. PostgreSQL may not need it.
     */
    QI_SELECT_REFUSAL_SOURCE_COMPLETION,
    /* A budget-aware proposal stopped before approval or observable work. */
    QI_SELECT_REFUSAL_TIME,
    /* An approved private materialisation stopped at its time budget. */
    QI_SELECT_REFUSAL_TIME_COMPLETION
} QiSelectRefusal;

typedef struct QiSelectResources
{
    uint64 memory_bytes;
    uint64 spill_bytes;
    uint64 result_bytes;
    uint32 workers;
} QiSelectResources;

typedef struct QiSelectRequest
{
    /* NULL when the provider is attesting directly from the native executor. */
    const Query *query;
    const QueryDesc *executor;
    const int16 *formats;
    Snapshot snapshot;
    Oid database;
    Oid role;
    Oid session_role;
    CommandId command_id;
    CommandId snapshot_command_id;
    uint64 fetch_count;
    uint64 portal_position;
    uint32 context;
    QiSelectInvocation invocation;
    ScanDirection direction;
    int isolation_level;
    int executor_flags;
    bool formats_can_change;
} QiSelectRequest;

/* Optional diagnostic callbacks, independent of the provider/witness ABI. */
#define QI_SELECT_STAGE_RENDEZVOUS "pg_qi.select_stage_timing.v1"

typedef enum QiSelectStage
{
    QI_SELECT_STAGE_TRANSPORT,
    QI_SELECT_STAGE_PROVIDER,
    QI_SELECT_STAGE_MATERIALISE,
    QI_SELECT_STAGE_COUNT
} QiSelectStage;

typedef struct QiSelectStageHooks
{
    uint64 (*clock_ns)(void);
    void (*observe)(QiSelectStage stage, uint64 elapsed_ns);
} QiSelectStageHooks;

typedef struct QiSelectColumn
{
    Oid type;
    int32 typmod;
    Oid collation;
} QiSelectColumn;

typedef enum QiSelectTransportDirection
{
    QI_SELECT_TRANSPORT_VALUE = 1,
    QI_SELECT_TRANSPORT_SOURCE,
    QI_SELECT_TRANSPORT_RESULT
} QiSelectTransportDirection;

/*
 * Facts discharged for this crossing, including NULL and all values in its
 * scope. Collation concerns value transport here. A comparison, collation
 * change or implicit cast still needs a semantic proof.
 */
#define QI_SELECT_TRANSPORT_EXACT      (1U << 0)
#define QI_SELECT_TRANSPORT_NULL       (1U << 1)
#define QI_SELECT_TRANSPORT_TYPE       (1U << 2)
#define QI_SELECT_TRANSPORT_COLLATION  (1U << 3)
#define QI_SELECT_TRANSPORT_TIMEZONE   (1U << 4)
#define QI_SELECT_TRANSPORT_RANGE      (1U << 5)
#define QI_SELECT_TRANSPORT_SQLSTATE   (1U << 6)
/* Binding and wire output are performed by PostgreSQL's native type codecs. */
#define QI_SELECT_TRANSPORT_DATUM      (1U << 7)
#define QI_SELECT_TRANSPORT_TEXT_CODEC (1U << 8)
#define QI_SELECT_TRANSPORT_BINARY_CODEC (1U << 9)
#define QI_SELECT_TRANSPORT_REQUIRED   ((1U << 7) - 1)

typedef struct QiSelectTransportRecord
{
    QiSelectTransportDirection direction;
    /* Zero-based scan identity for SOURCE, zero otherwise. */
    unsigned int scan;
    /* Zero-based position in the normalised input, source or result layout. */
    unsigned int position;
    QiSelectColumn postgres;
    Oid mapped_type;
    int32 mapped_typmod;
    uint64 engine_type;
    uint32 facts;
    /* Original PostgreSQL Bind ordinal, or zero for a literal or other direction. */
    unsigned int external_parameter;
    bool value_is_null;
} QiSelectTransportRecord;

typedef struct QiSelectTransportManifest
{
    unsigned int version;
    const void *plan_token;
    const char *provider_build;
    const char *attestation;
    /* VALUE, SOURCE, RESULT in order, with ascending position within a scan. */
    const QiSelectTransportRecord *records;
    unsigned int record_count;
    unsigned int value_count;
    unsigned int source_count;
} QiSelectTransportManifest;

typedef struct QiSelectOperationIdentity
{
    const char *build;
    const char *attestation;
} QiSelectOperationIdentity;

typedef enum QiSelectOperationKind
{
    QI_SELECT_OPERATOR = 1,
    QI_SELECT_FUNCTION
} QiSelectOperationKind;

/* The provider checked the catalogue identity and signature at this use. */
typedef struct QiSelectOperationRecord
{
    QiSelectOperationIdentity module;
    QiSelectOperationKind kind;
    Oid original;
    Oid canonical;
} QiSelectOperationRecord;

/* Estimated rows and live source bytes for the exact pre-execution plan. */
typedef struct QiSelectPlanMeasurements
{
    uint64 output_rows;
    uint64 source_rows;
    uint64 source_bytes;
    unsigned int operators;
} QiSelectPlanMeasurements;

typedef struct QiSelectPlanNode
{
    /* A rule identity in the registered provider's attestation namespace. */
    uint64 capability;
    unsigned int parent;
    unsigned int child_count;
    /* First index after this node's subtree in the preorder evidence array. */
    unsigned int subtree_end;
} QiSelectPlanNode;

typedef struct QiSelectSourceEvidence
{
    const void *source_token;
    unsigned int node;
    Oid postgres_relation;
    Snapshot snapshot;
    /* Physical PostgreSQL column crossings, excluding local bookkeeping. */
    unsigned int transport_count;
} QiSelectSourceEvidence;

typedef struct QiSelectPlanEvidence
{
    unsigned int version;
    const void *plan_token;
    const char *provider_build;
    const char *attestation;
    const QiSelectPlanNode *nodes;
    unsigned int node_count;
    const QiSelectSourceEvidence *sources;
    unsigned int source_count;
    /* Normalized operator payloads at the physical plan boundary. */
    uint64 structure;
    /* Nonzero runtime class in this provider's exact attestation namespace. */
    uint64 execution_class;
} QiSelectPlanEvidence;

typedef struct QiSelectProvider QiSelectProvider;

typedef struct QiSelectCandidate
{
    /* Pass the same request pointer supplied to adopt. */
    const QiSelectRequest *request;
    const QiSelectProvider *provider;
    /* Non-NULL opaque identity of the exact plan. Only equality is defined. */
    const void *plan_token;
    /* The fingerprint must be nonzero. */
    uint64 plan_fingerprint;
    uint32 proofs;
    uint32 contexts;
    QiSelectDelivery delivery;
    const QiSelectColumn *columns;
    unsigned int column_count;
    unsigned int planned_scans;
    QiSelectResources resources;
    const void *features;
    unsigned int features_version;
    const QiSelectTransportManifest *transport;
    const QiSelectOperationRecord *operations;
    unsigned int operation_count;
    QiSelectPlanMeasurements measurements;
    const QiSelectPlanEvidence *plan_evidence;
} QiSelectCandidate;

typedef struct QiSelectProviderReceipt
{
    const void *plan_token;
    QiSelectRefusal refusal;
    unsigned int initialized_scans;
    bool committed;
} QiSelectProviderReceipt;

typedef bool (*QiSelectVote)(const QiSelectCandidate *candidate, void *argument);

/*
 * Preloaded modules prepend static registrations to the rendezvous list.
 * The engine, build and attestation strings identify a deployed implementation
 * and its proof rules. A vote is synchronous and precedes every scan and other
 * observable work. Approved private materialization may report a resource
 * completion refusal with the approved plan token and the number of scans
 * attempted before exposure. It must leave the original PostgreSQL snapshot,
 * executor and receiver untouched. Committed executions propagate errors with
 * their SQLSTATE and cannot be retried in PostgreSQL.
 *
 * The memory context current during adopt remains live until decline or
 * cursor close. The provider owns its cursor and copies any borrowed request,
 * candidate or vote data that it needs. Both delivery modes use PostgreSQL
 * tuple slots and destination receivers. Close must be safe on error and
 * during cleanup.
 */
struct QiSelectProvider
{
    /* Keep the registry prefix fixed across versions of this slot. */
    unsigned int version;
    unsigned int size;
    const QiSelectProvider *next_provider;
    unsigned int postgres_version;
    const char *name;
    const char *engine;
    const char *build;
    const char *engine_build;
    const char *attestation;
    bool (*planner_compatible)(planner_hook_type downstream);
    void *(*adopt)(const QiSelectRequest *request, const QiSelectResources *grant,
                   QiSelectVote vote, void *argument, QiSelectProviderReceipt *receipt);
    bool (*begin_run)(void *cursor, const QiSelectRequest *request);
    bool (*next)(void *cursor, TupleTableSlot *slot, ScanDirection direction);
    unsigned int (*scan_count)(void *cursor);
    void (*close)(void *cursor);
    /* These providers prove the initialised native plan without a Query. */
    bool attests_native_plan;
    /* Required to advertise QI_SELECT_SCROLL. Restore the initial position. */
    bool (*rewind)(void *cursor);
    /* The original Query is carried through an executor-bearing nested plan. */
    bool (*nested_carrier)(const Query *query);
    /*
     * Custom scan names, ending with NULL, through which the provider's own
     * planner integration already runs a plan in its engine. pg_qi reports
     * such a plan as running in that engine and proposes it to no provider.
     */
    const char *const *engine_scans;
};

/*
 * The budget-aware adoption interface is separately versioned so the original
 * provider registry and its ABI remain usable by earlier routers. A provider
 * registers its own callback for the exact provider registration. The budget
 * and argument are borrowed for this synchronous call only; the predicate is
 * nonthrowing, runs on the backend thread, and never changes PG interrupts.
 *
 * A positive predicate before approval permits TIME with no scans. After an
 * approved private materialisation it permits TIME_COMPLETION only after
 * discarding the private result and releasing its resources. Streaming uses
 * the preparation budget until approval and then its existing error contract.
 */
#define QI_SELECT_BUDGET_PROVIDERS_SLOT "pg_qi.select_budget_providers.1"
#define QI_SELECT_BUDGET_PROVIDER_VERSION 1U
#define QI_SELECT_BUDGET_POLICY_VERSION 1U

typedef struct QiSelectBudget
{
    bool (*expired)(void *argument);
    void *argument;
} QiSelectBudget;

typedef struct QiSelectBudgetProvider
{
    unsigned int version;
    unsigned int size;
    const struct QiSelectBudgetProvider *next_provider;
    const QiSelectProvider *provider;
    void *(*adopt)(const QiSelectRequest *request, const QiSelectResources *grant,
                   const QiSelectBudget *budget, QiSelectVote vote, void *argument,
                   QiSelectProviderReceipt *receipt);
} QiSelectBudgetProvider;

#endif
