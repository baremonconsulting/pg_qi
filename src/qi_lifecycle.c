/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#include "postgres.h"

#include "common/hashfn.h"
#include "fmgr.h"
#include "access/xact.h"
#include "pg_qi/qi_count_certificate.h"
#include "pg_qi/qi_lifecycle.h"
#include "portability/instr_time.h"
#if PG_QI_TESTING
#include "common/cryptohash.h"
#include "common/sha2.h"
#endif
#include "utils/memutils.h"

#define QI_LIFECYCLE_MAX_PENDING 8
#define QI_LIFECYCLE_MAX_PLAN_NODES 8192
/*
 * The digest identifies a copied plan with the planning observation armed for
 * it in this backend; it is no security boundary, and an exact semantic
 * certificate has its own guard. Two independently seeded 64-bit lanes of
 * PostgreSQL's hash_bytes_extended give 128 bits without a cryptographic
 * context per plan: through OpenSSL each SHA-256 digest cost about 1.8 us on
 * the read path, and off and shadow fingerprint a cached plan twice (PQ-89).
 */
#define QI_LIFECYCLE_DIGEST_BYTES 16
#define QI_LIFECYCLE_LANE_SEED_0 UINT64CONST(0x9e3779b97f4a7c15)
#define QI_LIFECYCLE_LANE_SEED_1 UINT64CONST(0xc2b2ae3d27d4eb4f)

typedef struct QiLifecycleFingerprint
{
    uint64 lanes[2];
    uint32 nodes;
    bool valid;
} QiLifecycleFingerprint;

typedef struct QiLifecyclePlanToken
{
    NodeTag type;
    Cost startup_cost;
    Cost total_cost;
    Cardinality plan_rows;
    int plan_width;
    int target_count;
    int qual_count;
    int init_count;
    bool parallel_aware;
    bool parallel_safe;
    bool async_capable;
} QiLifecyclePlanToken;

typedef struct QiLifecycleStatementToken
{
    CmdType command_type;
    uint64 query_id;
    int jit_flags;
    int subplan_count;
    int relation_count;
    bool has_returning;
    bool has_modifying_cte;
    bool parallel_mode_needed;
} QiLifecycleStatementToken;

typedef struct QiLifecycleGuard QiLifecycleGuard;

typedef struct QiLifecyclePending
{
    const PlannedStmt *planned_stmt;
    uint8 fingerprint[QI_LIFECYCLE_DIGEST_BYTES];
    QueryDesc *query_desc;
    QiV2SnapshotCandidate candidate;
    QiLifecycleGuard *certificate_guard;
    bool armed;
    bool bound;
    bool fingerprint_valid;
} QiLifecyclePending;

struct QiLifecycleGuard
{
    MemoryContextCallback callback;
    QiLifecyclePending *pending;
    QiCountCertificateBinding certificate;
};

static QiLifecyclePending qi_lifecycle_pending[QI_LIFECYCLE_MAX_PENDING];
static bool qi_lifecycle_callbacks_registered = false;

static void
qi_lifecycle_hash(QiLifecycleFingerprint *state, const void *data, Size size)
{
    if (!state->valid)
        return;
    /* Each lane chains the running value as the seed of the next chunk. */
    state->lanes[0] = hash_bytes_extended((const unsigned char *) data, (int) size, state->lanes[0]);
    state->lanes[1] = hash_bytes_extended((const unsigned char *) data, (int) size, state->lanes[1]);
}

static void
qi_lifecycle_hash_plan(QiLifecycleFingerprint *state, const Plan *plan)
{
    QiLifecyclePlanToken token;
    ListCell *cell;

    if (!state->valid)
        return;
    if (plan == NULL)
    {
        NodeTag tag = T_Invalid;

        qi_lifecycle_hash(state, &tag, sizeof(tag));
        return;
    }
    if (++state->nodes > QI_LIFECYCLE_MAX_PLAN_NODES)
    {
        state->valid = false;
        return;
    }

    MemSet(&token, 0, sizeof(token));
    token.type = plan->type;
    token.startup_cost = plan->startup_cost;
    token.total_cost = plan->total_cost;
    token.plan_rows = plan->plan_rows;
    token.plan_width = plan->plan_width;
    token.target_count = list_length(plan->targetlist);
    token.qual_count = list_length(plan->qual);
    token.init_count = list_length(plan->initPlan);
    token.parallel_aware = plan->parallel_aware;
    token.parallel_safe = plan->parallel_safe;
    token.async_capable = plan->async_capable;
    qi_lifecycle_hash(state, &token, sizeof(token));
    qi_lifecycle_hash_plan(state, plan->lefttree);
    qi_lifecycle_hash_plan(state, plan->righttree);

    switch (nodeTag(plan))
    {
        case T_Append:
            foreach(cell, ((const Append *) plan)->appendplans)
                qi_lifecycle_hash_plan(state, (Plan *) lfirst(cell));
            break;
        case T_MergeAppend:
            foreach(cell, ((const MergeAppend *) plan)->mergeplans)
                qi_lifecycle_hash_plan(state, (Plan *) lfirst(cell));
            break;
        case T_BitmapAnd:
            foreach(cell, ((const BitmapAnd *) plan)->bitmapplans)
                qi_lifecycle_hash_plan(state, (Plan *) lfirst(cell));
            break;
        case T_BitmapOr:
            foreach(cell, ((const BitmapOr *) plan)->bitmapplans)
                qi_lifecycle_hash_plan(state, (Plan *) lfirst(cell));
            break;
        case T_CustomScan:
            foreach(cell, ((const CustomScan *) plan)->custom_plans)
                qi_lifecycle_hash_plan(state, (Plan *) lfirst(cell));
            break;
        case T_SubqueryScan:
            qi_lifecycle_hash_plan(state,
                ((const SubqueryScan *) plan)->subplan);
            break;
        default:
            break;
    }
}

static bool
qi_lifecycle_fingerprint(const PlannedStmt *planned_stmt,
                         uint8 digest[QI_LIFECYCLE_DIGEST_BYTES])
{
    QiLifecycleFingerprint state;
    QiLifecycleStatementToken token;
    ListCell *cell;

    if (planned_stmt == NULL)
        return false;
    MemSet(&state, 0, sizeof(state));
    state.lanes[0] = QI_LIFECYCLE_LANE_SEED_0;
    state.lanes[1] = QI_LIFECYCLE_LANE_SEED_1;
    state.valid = true;
    MemSet(&token, 0, sizeof(token));
    token.command_type = planned_stmt->commandType;
    token.query_id = planned_stmt->queryId;
    token.jit_flags = planned_stmt->jitFlags;
    token.subplan_count = list_length(planned_stmt->subplans);
    token.relation_count = list_length(planned_stmt->relationOids);
    token.has_returning = planned_stmt->hasReturning;
    token.has_modifying_cte = planned_stmt->hasModifyingCTE;
    token.parallel_mode_needed = planned_stmt->parallelModeNeeded;
    qi_lifecycle_hash(&state, &token, sizeof(token));
    qi_lifecycle_hash_plan(&state, planned_stmt->planTree);
    foreach(cell, planned_stmt->subplans)
        qi_lifecycle_hash_plan(&state, (Plan *) lfirst(cell));
    StaticAssertStmt(sizeof(state.lanes) == QI_LIFECYCLE_DIGEST_BYTES, "lifecycle digest width");
    if (state.valid)
        memcpy(digest, state.lanes, QI_LIFECYCLE_DIGEST_BYTES);
    return state.valid;
}

static void
qi_lifecycle_xact_callback(XactEvent event, void *arg)
{
    (void) arg;
    if (event == XACT_EVENT_COMMIT || event == XACT_EVENT_ABORT ||
        event == XACT_EVENT_PREPARE)
        qi_lifecycle_reset();
}

static void
qi_lifecycle_subxact_callback(SubXactEvent event, SubTransactionId my_subid,
                              SubTransactionId parent_subid, void *arg)
{
    (void) my_subid;
    (void) parent_subid;
    (void) arg;
    if (event == SUBXACT_EVENT_ABORT_SUB)
        qi_lifecycle_reset();
}

void
qi_lifecycle_init(void)
{
    if (!qi_lifecycle_callbacks_registered)
    {
        RegisterXactCallback(qi_lifecycle_xact_callback, NULL);
        RegisterSubXactCallback(qi_lifecycle_subxact_callback, NULL);
        qi_lifecycle_callbacks_registered = true;
    }
}

void
qi_lifecycle_fini(void)
{
    if (qi_lifecycle_callbacks_registered)
    {
        UnregisterSubXactCallback(qi_lifecycle_subxact_callback, NULL);
        UnregisterXactCallback(qi_lifecycle_xact_callback, NULL);
        qi_lifecycle_callbacks_registered = false;
    }
    qi_lifecycle_reset();
}

static void
qi_lifecycle_clear(QiLifecyclePending *pending)
{
    MemSet(pending, 0, sizeof(*pending));
}

static void
qi_lifecycle_invalidate_certificate(void *arg)
{
    QiLifecycleGuard *guard = (QiLifecycleGuard *) arg;

    if (guard->pending->certificate_guard == guard)
        guard->pending->certificate_guard = NULL;
}

static void
qi_lifecycle_guard_certificate(QiLifecyclePending *pending,
                              const PlannedStmt *planned_stmt,
                              const QiCountCertificateBinding *certificate)
{
    MemoryContext context = GetMemoryChunkContext((void *) planned_stmt);
    QiLifecycleGuard *guard = MemoryContextAllocExtended(context, sizeof(*guard),
                                                         MCXT_ALLOC_NO_OOM);

    if (guard == NULL)
        return;
    guard->pending = pending;
    guard->certificate = *certificate;
    guard->callback.func = qi_lifecycle_invalidate_certificate;
    guard->callback.arg = guard;
    MemoryContextRegisterResetCallback(context, &guard->callback);
    pending->certificate_guard = guard;
}

static bool
qi_lifecycle_matches_certificate(const QiLifecyclePending *pending,
                                 const PlannedStmt *planned_stmt,
                                 const QiCountCertificateBinding *certificate)
{
    const QiLifecycleGuard *guard = pending->certificate_guard;

    return guard != NULL && pending->planned_stmt == planned_stmt &&
        memcmp(guard->certificate.approved_sha256, certificate->approved_sha256,
               sizeof(certificate->approved_sha256)) == 0;
}

bool
qi_lifecycle_arm(const PlannedStmt *planned_stmt,
                 const QiV2SnapshotCandidate *candidate)
{
    QiCountCertificateBinding certificate;
    uint8 fingerprint[QI_LIFECYCLE_DIGEST_BYTES];
    int free_slot = -1;
    int i;

    if (planned_stmt == NULL || candidate == NULL || !candidate->valid ||
        planned_stmt->commandType != CMD_SELECT ||
        planned_stmt->hasModifyingCTE)
        return false;
    if (!qi_lifecycle_fingerprint(planned_stmt, fingerprint))
        return false;

    /*
     * A later planning result supersedes every older result that has not
     * reached ExecutorStart.  This deliberately abstains if PostgreSQL later
     * reuses an older cached alternative: a fresh planning observation must
     * never be attributed to that execution.
     */
    for (i = 0; i < QI_LIFECYCLE_MAX_PENDING; i++)
    {
        QiLifecyclePending *pending = &qi_lifecycle_pending[i];

        if (pending->armed && !pending->bound)
            qi_lifecycle_clear(pending);
        if (!pending->armed && free_slot < 0)
            free_slot = i;
    }
    if (free_slot < 0)
        return false;

    qi_lifecycle_pending[free_slot].planned_stmt = planned_stmt;
    memcpy(qi_lifecycle_pending[free_slot].fingerprint, fingerprint,
           QI_LIFECYCLE_DIGEST_BYTES);
    qi_lifecycle_pending[free_slot].candidate = *candidate;
    qi_lifecycle_pending[free_slot].candidate.lifecycle =
        QI_PLAN_LIFECYCLE_FRESH_EXECUTION;
    qi_lifecycle_pending[free_slot].armed = true;
    qi_lifecycle_pending[free_slot].fingerprint_valid = true;
    if (qi_snapshot_can_certify_count(candidate) &&
        qi_count_certificate_bind(&certificate))
        qi_lifecycle_guard_certificate(&qi_lifecycle_pending[free_slot], planned_stmt,
                                       &certificate);
    return true;
}

void
qi_lifecycle_executor_start(QueryDesc *query_desc, bool outermost,
                            bool context_proven, bool sql_execute,
                            int executor_flags)
{
    QiLifecyclePending *match = NULL;
    uint8 fingerprint[QI_LIFECYCLE_DIGEST_BYTES];
    int matches = 0;
    int i;

    if (!outermost || !context_proven || query_desc == NULL ||
        query_desc->plannedstmt == NULL)
        return;
    for (i = 0; i < QI_LIFECYCLE_MAX_PENDING; i++)
    {
        QiLifecyclePending *pending = &qi_lifecycle_pending[i];

        if (pending->armed && !pending->bound)
            break;
    }
    if (i == QI_LIFECYCLE_MAX_PENDING)
        return;

    /*
     * The exact object armed by the immediately preceding planner call is an
     * unambiguous identity proof.  The digest path handles PostgreSQL copies.
     */
    for (i = 0; i < QI_LIFECYCLE_MAX_PENDING; i++)
    {
        QiLifecyclePending *pending = &qi_lifecycle_pending[i];

        if (pending->armed && !pending->bound &&
            pending->planned_stmt == query_desc->plannedstmt)
        {
            match = pending;
            matches++;
        }
    }

    if (matches == 0 &&
        !qi_lifecycle_fingerprint(query_desc->plannedstmt, fingerprint))
    {
        qi_lifecycle_reset();
        return;
    }
    if (matches == 0)
    {
        for (i = 0; i < QI_LIFECYCLE_MAX_PENDING; i++)
        {
            QiLifecyclePending *pending = &qi_lifecycle_pending[i];

            if (pending->armed && !pending->bound &&
                pending->fingerprint_valid &&
                memcmp(pending->fingerprint, fingerprint,
                       QI_LIFECYCLE_DIGEST_BYTES) == 0)
            {
                match = pending;
                matches++;
            }
        }
    }
    if (matches != 1)
    {
        qi_lifecycle_reset();
        return;
    }
    /* The first outer execution retires every other unbound candidate. */
    for (i = 0; i < QI_LIFECYCLE_MAX_PENDING; i++)
    {
        QiLifecyclePending *pending = &qi_lifecycle_pending[i];

        if (pending != match && pending->armed && !pending->bound)
            qi_lifecycle_clear(pending);
    }
    match->query_desc = query_desc;
    match->bound = true;
    if (match->candidate.select.preflight != QI_SELECT_NOT_OBSERVED)
        qi_select_observe_execution(&match->candidate.select, query_desc,
                                    match->planned_stmt == query_desc->plannedstmt,
                                    sql_execute, executor_flags);
    MemSet(match->fingerprint, 0, sizeof(match->fingerprint));
    match->fingerprint_valid = false;
}

void
qi_lifecycle_executor_run(QueryDesc *query_desc)
{
    QiCountCertificateBinding certificate;
    int i;

    if (query_desc == NULL)
        return;
    for (i = 0; i < QI_LIFECYCLE_MAX_PENDING; i++)
    {
        QiLifecyclePending *pending = &qi_lifecycle_pending[i];

        if (pending->armed && pending->bound &&
            pending->query_desc == query_desc)
        {
            /* A topology fingerprint is enough for generic historical
             * observations, but not for an exact semantic certificate. A
             * reload cannot requalify a plan armed under another record. */
            if (pending->certificate_guard != NULL &&
                qi_count_certificate_bind(&certificate) &&
                qi_lifecycle_matches_certificate(pending, query_desc->plannedstmt,
                                                 &certificate))
                qi_snapshot_confirm_count(&pending->candidate, query_desc);
            (void) qi_snapshot_commit(&pending->candidate);
            qi_lifecycle_clear(pending);
            return;
        }
    }
}

void
qi_lifecycle_executor_end(QueryDesc *query_desc)
{
    int i;

    if (query_desc == NULL)
        return;
    for (i = 0; i < QI_LIFECYCLE_MAX_PENDING; i++)
    {
        QiLifecyclePending *pending = &qi_lifecycle_pending[i];

        if (pending->armed && pending->bound &&
            pending->query_desc == query_desc)
        {
            qi_lifecycle_clear(pending);
            return;
        }
    }
}

void
qi_lifecycle_reset(void)
{
    int i;

    for (i = 0; i < QI_LIFECYCLE_MAX_PENDING; i++)
        qi_lifecycle_clear(&qi_lifecycle_pending[i]);
}

#if PG_QI_TESTING
Datum
qi_test_lifecycle_fingerprint_permille(PG_FUNCTION_ARGS)
{
    /*
     * PQ-89: the cost of the lifecycle digest of a small plan (a Limit over
     * an index scan) relative to a SHA-256 digest of the same chunks through
     * pg_cryptohash, which it replaced, as the best batch of each timed in
     * this call. Off and shadow fingerprint every client SELECT plan.
     */
    static const uint8 chunk[64];
    const Size sizes[] = {
        sizeof(QiLifecycleStatementToken), sizeof(QiLifecyclePlanToken), sizeof(QiLifecyclePlanToken),
        sizeof(NodeTag), sizeof(NodeTag), sizeof(NodeTag)
    };
    PlannedStmt *planned_stmt = makeNode(PlannedStmt);
    Limit *limit = makeNode(Limit);
    IndexScan *scan = makeNode(IndexScan);
    uint8 digest[QI_LIFECYCLE_DIGEST_BYTES];
    uint8 reference[PG_SHA256_DIGEST_LENGTH];
    int64 best_digest = PG_INT64_MAX;
    int64 best_reference = PG_INT64_MAX;

    StaticAssertStmt(sizeof(QiLifecyclePlanToken) <= sizeof(chunk) &&
                     sizeof(QiLifecycleStatementToken) <= sizeof(chunk), "test chunk too small");
    scan->scan.plan.startup_cost = 0.29;
    scan->scan.plan.total_cost = 8.31;
    scan->scan.plan.plan_rows = 1;
    scan->scan.plan.plan_width = 16;
    limit->plan.lefttree = (Plan *) scan;
    limit->plan.total_cost = 8.31;
    limit->plan.plan_rows = 1;
    planned_stmt->commandType = CMD_SELECT;
    planned_stmt->planTree = (Plan *) limit;
    for (int batch = 0; batch < 20; batch++)
    {
        instr_time started;
        instr_time elapsed;

        INSTR_TIME_SET_CURRENT(started);
        for (int i = 0; i < 200; i++)
            if (!qi_lifecycle_fingerprint(planned_stmt, digest))
                PG_RETURN_INT32(-1);
        INSTR_TIME_SET_CURRENT(elapsed);
        INSTR_TIME_SUBTRACT(elapsed, started);
        best_digest = Min(best_digest, (int64) INSTR_TIME_GET_NANOSEC(elapsed));

        INSTR_TIME_SET_CURRENT(started);
        for (int i = 0; i < 200; i++)
        {
            pg_cryptohash_ctx *hash = pg_cryptohash_create(PG_SHA256);

            if (hash == NULL || pg_cryptohash_init(hash) != 0)
                PG_RETURN_INT32(-2);
            for (Size c = 0; c < lengthof(sizes); c++)
                (void) pg_cryptohash_update(hash, chunk, sizes[c]);
            (void) pg_cryptohash_final(hash, reference, sizeof(reference));
            pg_cryptohash_free(hash);
        }
        INSTR_TIME_SET_CURRENT(elapsed);
        INSTR_TIME_SUBTRACT(elapsed, started);
        best_reference = Min(best_reference, (int64) INSTR_TIME_GET_NANOSEC(elapsed));
    }
    PG_RETURN_INT32((int32) (1000 * best_digest / Max(best_reference, 1)));
}

Datum
qi_test_lifecycle_contract(PG_FUNCTION_ARGS)
{
    QiLifecyclePending saved[QI_LIFECYCLE_MAX_PENDING];
    QiV2SnapshotCandidate candidate;
    PlannedStmt plans[3];
    QueryDesc query_desc;
    bool latest_supersedes;
    bool ambiguous_abstains;
    bool exact_binding;
    bool reset_clears;
    bool released_plan_invalidates;
    bool replacement_abstains;
    bool copy_binds;
    PlannedStmt *planned;
    PlannedStmt *copied;
    PlannedStmt *changed;
    const QiCountCertificateBinding certificate = {{'a'}};
    const QiCountCertificateBinding replacement = {{'b'}};
    MemoryContext plan_context;
    PlannedStmt *guarded_plan;
    int armed_count;
    int i;

    memcpy(saved, qi_lifecycle_pending, sizeof(saved));
    qi_lifecycle_reset();
    MemSet(&candidate, 0, sizeof(candidate));
    candidate.valid = true;
    candidate.token.valid = true;
    MemSet(plans, 0, sizeof(plans));
    for (i = 0; i < 3; i++)
    {
        plans[i].type = T_PlannedStmt;
        plans[i].commandType = CMD_SELECT;
        plans[i].queryId = (uint64) i + 1;
    }
    latest_supersedes = qi_lifecycle_arm(&plans[0], &candidate) &&
        qi_lifecycle_arm(&plans[1], &candidate);
    armed_count = 0;
    for (i = 0; i < QI_LIFECYCLE_MAX_PENDING; i++)
    {
        if (qi_lifecycle_pending[i].armed)
        {
            armed_count++;
            latest_supersedes = latest_supersedes &&
                qi_lifecycle_pending[i].planned_stmt == &plans[1];
        }
    }
    latest_supersedes = latest_supersedes && armed_count == 1;
    plans[0].queryId = 100;
    plans[1].queryId = 100;
    plans[2].queryId = 100;
    qi_lifecycle_reset();
    (void) qi_lifecycle_arm(&plans[0], &candidate);
    qi_lifecycle_pending[1] = qi_lifecycle_pending[0];
    qi_lifecycle_pending[1].planned_stmt = &plans[1];
    MemSet(&query_desc, 0, sizeof(query_desc));
    query_desc.plannedstmt = &plans[2];
    qi_lifecycle_executor_start(&query_desc, true, true, false, 0);
    ambiguous_abstains = !qi_lifecycle_pending[0].bound &&
        !qi_lifecycle_pending[1].bound;
    qi_lifecycle_reset();
    plans[0].queryId = 1;
    plans[1].queryId = 2;
    latest_supersedes = latest_supersedes &&
        qi_lifecycle_arm(&plans[0], &candidate);
    MemSet(&query_desc, 0, sizeof(query_desc));
    query_desc.plannedstmt = &plans[1];
    qi_lifecycle_executor_start(&query_desc, true, true, false, 0);
    exact_binding = !qi_lifecycle_pending[0].armed;
    (void) qi_lifecycle_arm(&plans[0], &candidate);
    query_desc.plannedstmt = &plans[0];
    qi_lifecycle_executor_start(&query_desc, true, true, false, 0);
    exact_binding = exact_binding && qi_lifecycle_pending[0].bound &&
        qi_lifecycle_pending[0].query_desc == &query_desc;
    qi_lifecycle_executor_end(&query_desc);
    exact_binding = exact_binding && !qi_lifecycle_pending[0].armed;
    (void) qi_lifecycle_arm(&plans[0], &candidate);
    qi_lifecycle_reset();
    reset_clears = !qi_lifecycle_pending[0].armed;
    plan_context = AllocSetContextCreate(CurrentMemoryContext,
                                         "pg_qi test plan ownership", ALLOCSET_SMALL_SIZES);
    guarded_plan = MemoryContextAllocZero(plan_context, sizeof(*guarded_plan));
    *guarded_plan = plans[0];
    (void) qi_lifecycle_arm(guarded_plan, &candidate);
    qi_lifecycle_guard_certificate(&qi_lifecycle_pending[0], guarded_plan, &certificate);
    replacement_abstains =
        qi_lifecycle_matches_certificate(&qi_lifecycle_pending[0], guarded_plan, &certificate) &&
        !qi_lifecycle_matches_certificate(&qi_lifecycle_pending[0], guarded_plan, &replacement);
    released_plan_invalidates = qi_lifecycle_pending[0].certificate_guard != NULL;
    MemoryContextReset(plan_context);
    released_plan_invalidates = released_plan_invalidates &&
        qi_lifecycle_pending[0].certificate_guard == NULL;
    MemoryContextDelete(plan_context);
    /*
     * PQ-89: the plan cache executes a copy of the planned statement, which
     * binds through the digest; a copy with another estimate does not.
     */
    planned = makeNode(PlannedStmt);
    planned->commandType = CMD_SELECT;
    planned->queryId = 7;
    planned->planTree = (Plan *) makeNode(Limit);
    planned->planTree->lefttree = (Plan *) makeNode(IndexScan);
    planned->planTree->lefttree->total_cost = 8.31;
    planned->planTree->lefttree->plan_rows = 1;
    copied = copyObject(planned);
    changed = copyObject(planned);
    changed->planTree->lefttree->total_cost = 8.32;
    qi_lifecycle_reset();
    (void) qi_lifecycle_arm(planned, &candidate);
    MemSet(&query_desc, 0, sizeof(query_desc));
    query_desc.plannedstmt = copied;
    qi_lifecycle_executor_start(&query_desc, true, true, false, 0);
    copy_binds = qi_lifecycle_pending[0].bound && qi_lifecycle_pending[0].query_desc == &query_desc;
    qi_lifecycle_reset();
    (void) qi_lifecycle_arm(planned, &candidate);
    query_desc.plannedstmt = changed;
    qi_lifecycle_executor_start(&query_desc, true, true, false, 0);
    copy_binds = copy_binds && !qi_lifecycle_pending[0].armed;
    qi_lifecycle_reset();
    memcpy(qi_lifecycle_pending, saved, sizeof(saved));
    PG_RETURN_BOOL(latest_supersedes && ambiguous_abstains && exact_binding &&
                   reset_clears && released_plan_invalidates && replacement_abstains && copy_binds);
}
#endif
