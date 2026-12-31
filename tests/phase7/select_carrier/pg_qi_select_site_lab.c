/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#include "postgres.h"

#include <limits.h>
#include <sys/resource.h>

#include "access/toast_internals.h"
#include "access/transam.h"
#include "access/xact.h"
#include "catalog/namespace.h"
#include "catalog/pg_operator_d.h"
#include "catalog/pg_type_d.h"
#include "executor/executor.h"
#include "fmgr.h"
#include "miscadmin.h"
#include "nodes/extensible.h"
#include "optimizer/planner.h"
#include "nodes/value.h"
#include "pg_qi/pgduckdb_local_operators.h"
#include "pg_qi/pgduckdb_local_read.h"
#include "pg_qi/qi_loaded_build_id.h"
#include "pg_qi/qi_select_route.h"
#include "pg_qi/qi_select_route_budget_internal.h"
#include "pg_qi/qi_stats_confidence.h"
#include "port/atomics.h"
#include "portability/instr_time.h"
#include "storage/ipc.h"
#include "storage/lwlock.h"
#include "storage/proc.h"
#include "storage/shmem.h"
#include "utils/builtins.h"
#include "utils/fmgroids.h"
#include "utils/guc.h"
#include "utils/memutils.h"
#include "utils/timestamp.h"
#include "varatt.h"

#include "site_build_ids.h"

PG_MODULE_MAGIC;

PG_FUNCTION_INFO_V1(qi_select_test_invalid_text);
PG_FUNCTION_INFO_V1(qi_select_test_damaged_compressed);

/* Text that is not valid UTF-8, which only C code or damage can store. */
Datum
qi_select_test_invalid_text(PG_FUNCTION_ARGS)
{
    static const char bytes[] = {'b', 'a', 'd', (char) 0xff, (char) 0xfe};

    PG_RETURN_TEXT_P(cstring_to_text_with_len(bytes, sizeof(bytes)));
}

/* A compressed inline value whose pglz data cannot be decompressed. */
Datum
qi_select_test_damaged_compressed(PG_FUNCTION_ARGS)
{
    const Size payload = 8;
    struct varlena *value = palloc0(VARHDRSZ_COMPRESSED + payload);

    SET_VARSIZE_COMPRESSED(value, VARHDRSZ_COMPRESSED + payload);
    TOAST_COMPRESS_SET_SIZE_AND_COMPRESS_METHOD(value, 32, TOAST_PGLZ_COMPRESSION_ID);
    memset((char *) value + VARHDRSZ_COMPRESSED, 0xff, payload);
    PG_RETURN_POINTER(value);
}

void _PG_init(void);

static bool reserved;
static bool predicted;
static bool fail_start;
static bool fail_start_audit;
static bool start_audit_fault_seen;
static bool fail_run_audit;
static bool run_audit_fault_seen;
static char *run_audit_fault_guc;
/* The invocation of the last nested request a site saw; SET resets it. */
static char *last_nested_invocation_guc;
static const char *last_nested_invocation = "none";
static bool fail_native_run;
static bool fail_scan;
static bool cancel_scan;
static bool fail_run;
static bool double_fault;
static bool fail_release;
static bool release_fault_seen;
static bool fail_candidate_cleanup;
static int budget_delay_ms;
static int slow_success_ms;
static int native_success_ms;
static int budget_cleanup_delay_ms;
static int budget_pre_vote_ms;
static int budget_between_proposals_ms;
static bool budget_between_proposals_seen;
static char *budget_between_proposals_seen_guc;
static int alternate_post_vote_refusal_ms;
static bool alternate_post_vote_refusal_seen;
static char *alternate_post_vote_refusal_seen_guc;
static uint64 budget_reserve_calls;
static char *budget_reserve_calls_guc;
static bool budget_delay_seen;
static char *budget_delay_seen_guc;
static bool budget_delay_interrupt_seen;
static char *budget_delay_interrupt_seen_guc;
static bool budget_cleanup_interrupt_seen;
static char *budget_cleanup_interrupt_seen_guc;
static bool budget_cleanup_started_without_interrupt;
static char *budget_cleanup_started_without_interrupt_guc;
static bool short_budget_window;
static bool cleanup_fault_pending;
static bool cleanup_fault_seen;
static bool require_pushdown;
static bool resource_veto;
static bool memory_veto;
static bool spill_veto;
static bool benefit_veto;
static bool cache_uncovered;
static bool runtime_changed;
static bool stats_unconfident;
/* Held-out completion pairs of every fixture window, and whether the two windows overlap. */
static int heldout_pairs = 64;
static int heldout_wins = 64;
static bool overlapping_windows;
static bool shared_capacity;
static char *expected_structure;
static char *expected_provider_structure;
static bool stale_build;
static bool stale_operation;
static bool stale_function;
static bool function_enabled;
static bool alternate_provider_enabled;
typedef enum AlternateBudgetFault
{
    ALTERNATE_BUDGET_VALID,
    ALTERNATE_BUDGET_MISSING,
    ALTERNATE_BUDGET_SHORT_TAIL,
    ALTERNATE_BUDGET_DUPLICATE
} AlternateBudgetFault;

static int alternate_budget_fault;
static const struct config_enum_entry alternate_budget_fault_options[] = {
    {"none", ALTERNATE_BUDGET_VALID, false},
    {"missing", ALTERNATE_BUDGET_MISSING, false},
    {"short_tail", ALTERNATE_BUDGET_SHORT_TAIL, false},
    {"duplicate", ALTERNATE_BUDGET_DUPLICATE, false},
    {NULL, 0, false},
};
static bool alternate_values_enabled;
static bool alternate_max_fingerprint;
static bool alternate_no_result_binary;
static bool alternate_stream_without_resume;
static bool alternate_bad_plan;
static bool alternate_missing_source_value;
static bool alternate_positioned;
static bool alternate_subtransaction;
static bool alternate_role_changed;
typedef enum AlternateVoteFault
{
    ALTERNATE_VOTE_VALID,
    ALTERNATE_VOTE_MISSING,
    ALTERNATE_VOTE_WRONG_PROVIDER,
    ALTERNATE_VOTE_COPIED_REQUEST,
    ALTERNATE_VOTE_NO_TOKEN,
    ALTERNATE_VOTE_ZERO_FINGERPRINT,
    ALTERNATE_VOTE_BAD_DELIVERY,
    ALTERNATE_VOTE_UNAPPROVED
} AlternateVoteFault;

static int alternate_vote_fault;
static const struct config_enum_entry alternate_vote_fault_options[] = {
    {"none", ALTERNATE_VOTE_VALID, false},
    {"missing", ALTERNATE_VOTE_MISSING, false},
    {"wrong_provider", ALTERNATE_VOTE_WRONG_PROVIDER, false},
    {"copied_request", ALTERNATE_VOTE_COPIED_REQUEST, false},
    {"no_token", ALTERNATE_VOTE_NO_TOKEN, false},
    {"zero_fingerprint", ALTERNATE_VOTE_ZERO_FINGERPRINT, false},
    {"bad_delivery", ALTERNATE_VOTE_BAD_DELIVERY, false},
    {"unapproved", ALTERNATE_VOTE_UNAPPROVED, false},
    {NULL, 0, false},
};

static int address_baseline_mb;
/* Another library's upper-path hook, which makes pg_duckdb's registration not current. */
static bool upper_paths_hook_setting;
/* Whether pg_duckdb's registration is left out of the registry, as for a provider without one. */
static bool hide_duckdb_registration;
static bool upper_paths_hook_installed;
static create_upper_paths_hook_type previous_upper_paths;
static bool allow_read_write;
static bool nested_native_plan_seen;
static bool nested_native_selected;
static int alias_oid;
static const QiSelectProvider *duckdb_provider;
static char *nested_native_plan_guc;
static char *nested_native_selected_guc;
static ExecutorStart_hook_type previous_start;
static ExecutorRun_hook_type previous_run;
static ExecutorEnd_hook_type previous_end;
static emit_log_hook_type previous_log;
static shmem_request_hook_type previous_shmem_request;
static shmem_startup_hook_type previous_shmem_startup;
static pg_atomic_uint32 *shared_slot;
static bool (*original_receiver)(TupleTableSlot *, DestReceiver *);
static unsigned int received_rows;
static char *cleanup_fault_guc;
static char *release_fault_guc;
static char *start_audit_fault_guc;

typedef struct SelectTestLease
{
    MemoryContextCallback cleanup;
    bool released;
    bool held_shared_slot;
} SelectTestLease;

static SelectTestLease *active_lease;
static QiBenefitWindow fixture_windows[2];
static QiBenefitWindow alternate_window;

static void
fixture_identity(QiBenefitWindow *window, const QiBenefitWorkload *workload)
{
    for (unsigned int axis = 0; axis < QI_BENEFIT_AXIS_COUNT; axis++)
        if (qi_benefit_axis_is_categorical(axis) && axis != QI_BENEFIT_RUNTIME_IDENTITY)
            window->lower[axis] = window->upper[axis] = workload->axis[axis];
}

static void
request_test_capacity(void)
{
    if (previous_shmem_request != NULL)
        previous_shmem_request();
    RequestAddinShmemSpace(MAXALIGN(sizeof(*shared_slot)));
}

static void
initialize_test_capacity(void)
{
    bool found;

    if (previous_shmem_startup != NULL)
        previous_shmem_startup();
    LWLockAcquire(AddinShmemInitLock, LW_EXCLUSIVE);
    shared_slot = ShmemInitStruct("pg_qi SELECT test capacity", sizeof(*shared_slot), &found);
    if (!found)
        pg_atomic_init_u32(shared_slot, 0);
    LWLockRelease(AddinShmemInitLock);
}

static void
check_lease_context(void *argument)
{
    SelectTestLease *lease = argument;

    if (!lease->released)
        elog(ERROR, "calibration context reset before lease release");
}

static void
fail_audit_log(ErrorData *error)
{
    if (budget_between_proposals_ms > 0 && error->elevel == DEBUG1 &&
        error->message != NULL &&
        strstr(error->message, "pg_qi SELECT proposal provider=test_alternative") != NULL &&
        strstr(error->message, "reason=plan") != NULL)
    {
        budget_between_proposals_seen = true;
        pg_usleep((long) budget_between_proposals_ms * 1000L);
    }
    if (fail_start_audit && error->elevel == DEBUG1 && error->message != NULL &&
        strstr(error->message, "pg_qi SELECT failed stage=start") != NULL)
    {
        start_audit_fault_seen = true;
        ereport(ERROR, (errcode(ERRCODE_INDEX_CORRUPTED), errmsg("injected audit log failure")));
    }
    if (fail_run_audit && error->elevel == DEBUG1 && error->message != NULL &&
        strstr(error->message, "SELECT failed stage=run") != NULL)
    {
        run_audit_fault_seen = true;
        ereport(ERROR, (errcode(ERRCODE_INDEX_CORRUPTED), errmsg("injected run audit failure")));
    }
    if (previous_log != NULL)
        previous_log(error);
}

static void
raise_read_error(void)
{
    ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED), errmsg("injected SELECT read error"),
                    errdetail("The scan could not read a fixture tuple."),
                    errhint("Retry after clearing the fixture fault."),
                    err_generic_string(PG_DIAG_SCHEMA_NAME, "public"),
                    err_generic_string(PG_DIAG_TABLE_NAME, "comparison_heap")));
}

static bool
test_interrupt_pending(void)
{
#if PG_VERSION_NUM >= 170000
    if (TransactionTimeoutPending && TransactionTimeout > 0)
        return true;
#endif
    return QueryCancelPending || ProcDiePending || ClientConnectionLost;
}

/* A signal can end pg_usleep early even before a query cancel is pending. */
static bool
wait_for_test_delay(int milliseconds)
{
    instr_time started;
    instr_time elapsed;
    uint64 total_us = (uint64) milliseconds * 1000;
    uint64 spent_us;

    INSTR_TIME_SET_CURRENT(started);
    for (;;)
    {
        if (test_interrupt_pending())
            return true;
        INSTR_TIME_SET_CURRENT(elapsed);
        INSTR_TIME_SUBTRACT(elapsed, started);
        spent_us = INSTR_TIME_GET_MICROSEC(elapsed);
        if (spent_us >= total_us)
            return false;
        pg_usleep((long) Min(total_us - spent_us, UINT64CONST(20000)));
    }
}

static void
check_start(QueryDesc *desc, int flags)
{
    if ((fail_start && !reserved && desc->operation == CMD_SELECT) ||
        (reserved && predicted && fail_scan && desc->dest == None_Receiver))
        raise_read_error();
    if (reserved && predicted && fail_candidate_cleanup && desc->dest == None_Receiver)
        cleanup_fault_pending = true;
    if (reserved && predicted && cancel_scan && desc->dest == None_Receiver)
    {
        QueryCancelPending = true;
        InterruptPending = true;
    }
    if (previous_start != NULL)
        previous_start(desc, flags);
    else
        standard_ExecutorStart(desc, flags);
    if (reserved && predicted && desc->dest == None_Receiver &&
        budget_delay_ms > 0 && !budget_delay_seen)
    {
        /* Slow the real provider's first initialized scan, never the native rerun. */
        budget_delay_seen = true;
        budget_delay_interrupt_seen = wait_for_test_delay(budget_delay_ms);
    }
}

static void
check_end(QueryDesc *desc)
{
    bool fail = cleanup_fault_pending && desc->dest == None_Receiver;

    if (previous_end != NULL)
        previous_end(desc);
    else
        standard_ExecutorEnd(desc);
    if (fail)
    {
        cleanup_fault_pending = false;
        cleanup_fault_seen = true;
        if (budget_cleanup_delay_ms > 0)
        {
            budget_cleanup_started_without_interrupt = !test_interrupt_pending();
            budget_cleanup_interrupt_seen = wait_for_test_delay(budget_cleanup_delay_ms);
        }
        ereport(ERROR, (errcode(ERRCODE_INDEX_CORRUPTED), errmsg("injected scan cleanup error")));
    }
}

static bool
fail_after_rows(TupleTableSlot *slot, DestReceiver *receiver)
{
    bool keep_reading = original_receiver(slot, receiver);

    if (++received_rows == 4)
    {
        cleanup_fault_pending = true;
        ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED), errmsg("injected stream output error")));
    }
    return keep_reading;
}

static void
#if PG_VERSION_NUM >= 180000
check_run(QueryDesc *desc, ScanDirection direction, uint64 count)
#else
check_run(QueryDesc *desc, ScanDirection direction, uint64 count, bool once)
#endif
{
    DestReceiver *receiver = desc->dest;
    bool inject = double_fault && reserved && predicted &&
        receiver != None_Receiver && original_receiver == NULL;
    bool client_full = desc->operation == CMD_SELECT && receiver != NULL &&
        (receiver->mydest == DestRemote || receiver->mydest == DestRemoteExecute) &&
        count == 0 && ScanDirectionIsForward(direction);
    bool routed = reserved && desc->planstate != NULL && IsA(desc->planstate, CustomScanState) &&
        strcmp(((CustomScanState *) desc->planstate)->methods->CustomName, "pg_qi SELECT") == 0;

    if (fail_native_run && !reserved && desc->operation == CMD_SELECT)
        raise_read_error();
    if (reserved && predicted && fail_run)
        ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED), errmsg("injected suspended portal error")));
    /* Delay the client's delivery after adoption, outside the provider's budget. */
    if (client_full && routed && slow_success_ms > 0)
    {
        (void) wait_for_test_delay(slow_success_ms);
        CHECK_FOR_INTERRUPTS();
    }
    if (client_full && !reserved && !routed && native_success_ms > 0)
    {
        (void) wait_for_test_delay(native_success_ms);
        CHECK_FOR_INTERRUPTS();
    }
    if (inject)
    {
        original_receiver = receiver->receiveSlot;
        received_rows = 0;
        receiver->receiveSlot = fail_after_rows;
    }
    PG_TRY();
    {
#if PG_VERSION_NUM >= 180000
        if (previous_run != NULL)
            previous_run(desc, direction, count);
        else
            standard_ExecutorRun(desc, direction, count);
#else
        if (previous_run != NULL)
            previous_run(desc, direction, count, once);
        else
            standard_ExecutorRun(desc, direction, count, once);
#endif
    }
    PG_FINALLY();
    {
        if (inject)
        {
            receiver->receiveSlot = original_receiver;
            original_receiver = NULL;
        }
    }
    PG_END_TRY();
}

static void *
reserve(const QiSelectRequest *request, QiSelectResources *grant, QiSelectSiteRefusal *refusal)
{
    struct rlimit limit;
    SelectTestLease *lease;

    budget_reserve_calls++;
    if (request->context & QI_SELECT_NESTED)
    {
        static const char *const names[] = {
            "other", "simple", "custom_bind", "generic_bind", "cursor", "sql_execute", "spi"
        };

        last_nested_invocation = (unsigned int) request->invocation < lengthof(names) ?
            names[request->invocation] : "invalid";
    }
    *refusal = QI_SELECT_SITE_CAPACITY;
    if (reserved)
        return NULL;
    *refusal = QI_SELECT_SITE_SCOPE;
    if ((!XactReadOnly && !allow_read_write) || work_mem != 4096 ||
        getrlimit(RLIMIT_AS, &limit) != 0 || limit.rlim_cur == RLIM_INFINITY ||
        limit.rlim_cur <= (rlim_t) address_baseline_mb * 1024 * 1024)
        return NULL;
    *refusal = QI_SELECT_SITE_CAPACITY;
    /* Only the address space above the baseline that a sanitizer runtime reserves. */
    limit.rlim_cur -= (rlim_t) address_baseline_mb * 1024 * 1024;
    *grant = (QiSelectResources) {limit.rlim_cur, 536870912, limit.rlim_cur, 0};
    if (resource_veto)
        grant->result_bytes = 1;
    if (memory_veto)
        grant->memory_bytes = 1024 * 1024;
    if (spill_veto)
        grant->spill_bytes = 0;
    lease = palloc0(sizeof(*lease));
    if (shared_capacity)
    {
        uint32 available = 0;

        if (!pg_atomic_compare_exchange_u32(shared_slot, &available, 1))
            return NULL;
        lease->held_shared_slot = true;
    }
    reserved = true;
    predicted = false;
    budget_delay_seen = false;
    budget_delay_interrupt_seen = false;
    budget_cleanup_interrupt_seen = false;
    budget_cleanup_started_without_interrupt = false;
    active_lease = lease;
    active_lease->cleanup.func = check_lease_context;
    active_lease->cleanup.arg = active_lease;
    MemoryContextRegisterResetCallback(CurrentMemoryContext, &active_lease->cleanup);
    return active_lease;
}

static bool
observe(void *lease, const QiSelectCandidate *candidate, const QiBenefitWorkload *workload,
        QiSelectRuntimeMeasurements *runtime)
{
    const PgDuckdbLocalReadProbeResult *features = candidate->features;

    if (lease != active_lease || !reserved || !candidate->plan_fingerprint ||
        candidate->features_version != PGDUCKDB_LOCAL_READ_PROBE_VERSION ||
        features == NULL || !features->physical_plan ||
        (require_pushdown && (!features->scan_pushdown || features->postgres_scans < 2)))
        return false;
    for (unsigned int i = 0; i < lengthof(fixture_windows); i++)
    {
        QiBenefitWindow *window = &fixture_windows[i];

        fixture_identity(window, workload);
        if (*expected_structure != '\0')
            window->lower[QI_BENEFIT_NATIVE_STRUCTURE] = window->upper[QI_BENEFIT_NATIVE_STRUCTURE] =
                strtoull(expected_structure, NULL, 10);
        if (*expected_provider_structure != '\0')
            window->lower[QI_BENEFIT_PROVIDER_STRUCTURE] = window->upper[QI_BENEFIT_PROVIDER_STRUCTURE] =
                strtoull(expected_provider_structure, NULL, 10);
        window->completion_margin = (QiBenefitHeldOut) {(uint32_t) heldout_pairs, (uint32_t) heldout_wins};
    }
    fixture_windows[1].lower[QI_BENEFIT_CONCURRENT_QUERIES] = fixture_windows[1].upper[QI_BENEFIT_CONCURRENT_QUERIES] =
        overlapping_windows ? 1 : 2;
    predicted = true;
    *runtime = (QiSelectRuntimeMeasurements) {
        .cache_resident_ppm = cache_uncovered ? 710000 : 990000,
        .concurrent_queries = benefit_veto ? 2 : 1,
        /* Synthetic proof supplied by the controlled functional fixture. */
        .stats_confident = qi_stats_proven_confident(stats_unconfident ?
            QI_STATS_CONFIDENCE_UNKNOWN : QI_STATS_CONFIDENCE_PROVEN),
        .runtime_identity = runtime_changed ? 2 : 1,
    };
    if (budget_pre_vote_ms > 0)
        pg_usleep((long) budget_pre_vote_ms * 1000L);
    return true;
}

static void
release(void *lease)
{
    SelectTestLease *reservation = lease;

    if (reservation->held_shared_slot)
        pg_atomic_write_u32(shared_slot, 0);
    reservation->released = true;
    active_lease = NULL;
    reserved = false;
    predicted = false;
    if (fail_release && !release_fault_seen)
    {
        release_fault_seen = true;
        ereport(ERROR, (errcode(ERRCODE_INDEX_CORRUPTED), errmsg("injected calibration release error")));
    }
}

static QiSelectCalibration calibration = {
    .version = QI_SELECT_CALIBRATION_VERSION,
    .size = sizeof(QiSelectCalibration),
    .postgres_version = PG_VERSION_NUM,
    .provider_abi_version = QI_SELECT_PROVIDER_VERSION,
    .postgres_build = LAB_POSTGRES_BUILD,
    .pg_qi_build = LAB_PG_QI_BUILD,
    .provider_name = "pg_duckdb",
    .provider_build = LAB_PROVIDER_BUILD,
    .engine_build = LAB_ENGINE_BUILD,
    .attestation = LAB_ATTESTATION,
    .reserve = reserve,
    .observe = observe,
    .windows = fixture_windows,
    .window_count = lengthof(fixture_windows),
    .release = release,
};
static QiSelectCalibration operation_calibration;
static QiSelectOperationIdentity operation_modules[2];

static bool
alternate_planner(planner_hook_type downstream)
{
    return alternate_provider_enabled &&
        (duckdb_provider == NULL ? downstream == NULL : duckdb_provider->planner_compatible(downstream));
}

#define ALTERNATE_MAX_ROWS 16

typedef struct AlternateRow
{
    int32 value;
    int32 key;
} AlternateRow;

typedef struct AlternateCursor
{
    AlternateRow rows[ALTERNATE_MAX_ROWS];
    int count;
    int position;
} AlternateCursor;

static int
alternate_compare(const void *a, const void *b)
{
    int32 left = ((const AlternateRow *) a)->key;
    int32 right = ((const AlternateRow *) b)->key;

    return (left > right) - (left < right);
}

static bool
alternate_const(const Node *node, int32 *value)
{
    const Const *constant;

    if (!IsA(node, Const))
        return false;
    constant = (const Const *) node;
    if (constant->consttype != INT4OID || constant->constisnull)
        return false;
    *value = DatumGetInt32(constant->constvalue);
    return true;
}

static bool
alternate_ordered_values(const Plan *plan, AlternateCursor *data)
{
    const Sort *sort;
    const ValuesScan *values;
    const Var *value;
    const Var *key;
    const TargetEntry *target;
    ListCell *item;

    if (!IsA(plan, Sort) || !IsA(plan->lefttree, ValuesScan) ||
        plan->qual != NIL || plan->initPlan != NIL || list_length(plan->targetlist) != 2)
        return false;
    sort = (const Sort *) plan;
    if (sort->numCols != 1 || sort->sortColIdx[0] != 2 || sort->sortOperators[0] != Int4LessOperator)
        return false;
    values = (const ValuesScan *) plan->lefttree;
    if (values->scan.plan.qual != NIL || values->scan.plan.initPlan != NIL ||
        list_length(values->scan.plan.targetlist) != 2 ||
        list_length(values->values_lists) > ALTERNATE_MAX_ROWS)
        return false;
    target = linitial_node(TargetEntry, plan->targetlist);
    if (target->resjunk || !lsecond_node(TargetEntry, plan->targetlist)->resjunk ||
        !IsA(linitial_node(TargetEntry, values->scan.plan.targetlist)->expr, Var) ||
        !IsA(lsecond_node(TargetEntry, values->scan.plan.targetlist)->expr, Var))
        return false;
    value = (const Var *) linitial_node(TargetEntry, values->scan.plan.targetlist)->expr;
    key = (const Var *) lsecond_node(TargetEntry, values->scan.plan.targetlist)->expr;
    if (value->varattno != 1 || key->varattno != 2)
        return false;
    foreach(item, values->values_lists)
    {
        const List *row = lfirst_node(List, item);
        AlternateRow *out = &data->rows[data->count];

        if (list_length(row) != 2 || !alternate_const(linitial(row), &out->value) ||
            !alternate_const(lsecond(row), &out->key))
            return false;
        data->count++;
    }
    qsort(data->rows, data->count, sizeof(AlternateRow), alternate_compare);
    for (int i = 1; i < data->count; i++)
        if (data->rows[i - 1].key == data->rows[i].key)
            return false;
    return true;
}

static QiSelectProvider alternate_provider;

static void *
alternate_adopt_budget(const QiSelectRequest *request, const QiSelectResources *grant,
                       const QiSelectBudget *budget, QiSelectVote vote, void *argument,
                       QiSelectProviderReceipt *receipt)
{
    const Plan *plan = request->executor->plannedstmt->planTree;
    const QiSelectColumn column = {INT4OID, -1, InvalidOid};
    const uint32 datum_facts = QI_SELECT_TRANSPORT_REQUIRED | QI_SELECT_TRANSPORT_DATUM |
        QI_SELECT_TRANSPORT_TEXT_CODEC | QI_SELECT_TRANSPORT_BINARY_CODEC;
    QiSelectTransportRecord records[ALTERNATE_MAX_ROWS * 2 + 1];
    AlternateCursor data = {0};
    unsigned int inputs;
    AlternateCursor *cursor;
    QiSelectTransportManifest transport;
    QiSelectPlanNode nodes[2];
    QiSelectSourceEvidence source;
    QiSelectPlanEvidence plan_evidence;
    QiSelectCandidate candidate;
    const QiSelectCandidate *offered = &candidate;
    QiSelectRequest copied_request;
    unsigned int node_count;

    if (request->query == NULL && (request->context & QI_SELECT_NESTED))
        nested_native_plan_seen = true;
    receipt->refusal = QI_SELECT_REFUSAL_PLAN;
    if (budget != NULL && budget->expired(budget->argument))
    {
        receipt->refusal = QI_SELECT_REFUSAL_TIME;
        return NULL;
    }
    if (!alternate_values_enabled || request->executor->tupDesc->natts != 1 ||
        TupleDescAttr(request->executor->tupDesc, 0)->atttypid != INT4OID)
        return NULL;

    if (IsA(plan, Result) && plan->lefttree == NULL && plan->righttree == NULL &&
        plan->qual == NIL && plan->initPlan == NIL &&
        ((const Result *) plan)->resconstantqual == NULL &&
        list_length(plan->targetlist) == 1 &&
        alternate_const((Node *) linitial_node(TargetEntry, plan->targetlist)->expr, &data.rows[0].value))
    {
        data.count = 1;
        inputs = 1;
    }
    else if (alternate_ordered_values(plan, &data))
        inputs = data.count * 2;
    else
        return NULL;

    for (unsigned int i = 0; i < inputs; i++)
        records[i] = (QiSelectTransportRecord) {
            QI_SELECT_TRANSPORT_VALUE, 0, i, column, INT4OID, -1, 1, datum_facts, 0, false};
    records[inputs] = (QiSelectTransportRecord) {
        QI_SELECT_TRANSPORT_RESULT, 0, 0, column, INT4OID, -1, 1,
        alternate_no_result_binary ? datum_facts & ~QI_SELECT_TRANSPORT_BINARY_CODEC : datum_facts, 0, false};
    transport = (QiSelectTransportManifest) {
        QI_SELECT_TRANSPORT_VERSION, plan, alternate_provider.build, alternate_provider.attestation,
        records, inputs + 1, inputs, 0};
    node_count = IsA(plan, Sort) ? 2 : 1;
    nodes[0] = (QiSelectPlanNode) {1, QI_SELECT_PLAN_NO_PARENT, node_count - 1,
        alternate_bad_plan ? node_count + 1 : node_count};
    nodes[1] = (QiSelectPlanNode) {2, 0, 0, 2};
    source = (QiSelectSourceEvidence) {plan, 0, FirstNormalObjectId, request->snapshot, 1};
    plan_evidence = (QiSelectPlanEvidence) {
        QI_SELECT_PLAN_EVIDENCE_VERSION, plan, alternate_provider.build, alternate_provider.attestation,
        nodes, node_count, alternate_missing_source_value ? &source : NULL,
        alternate_missing_source_value ? 1 : 0, 1, 1};
    candidate = (QiSelectCandidate) {
        .request = request, .provider = &alternate_provider, .plan_token = plan,
        .plan_fingerprint = alternate_max_fingerprint ? PG_UINT64_MAX : UINT64CONST(1),
        .proofs = QI_SELECT_REQUIRED_PROOFS,
        .contexts = QI_SELECT_TOP_LEVEL | QI_SELECT_NESTED | QI_SELECT_PORTAL | QI_SELECT_PARTIAL |
            QI_SELECT_SCROLL | QI_SELECT_HOLD | QI_SELECT_READ_ONLY | QI_SELECT_TRANSACTION |
            QI_SELECT_TEXT | QI_SELECT_BINARY | QI_SELECT_UTILITY,
        .delivery = QI_SELECT_MATERIALIZED,
        .columns = &column, .column_count = 1,
        .planned_scans = plan_evidence.source_count,
        /* A small spill allowance, so that the site's spill grant applies to this provider. */
        .resources = {4096, 4096, sizeof(data.rows), 0},
        .transport = &transport,
        .measurements = {.output_rows = data.count, .operators = node_count},
        .plan_evidence = &plan_evidence,
    };
    if (alternate_stream_without_resume)
    {
        candidate.delivery = QI_SELECT_STREAMING;
        candidate.contexts &= ~QI_SELECT_PARTIAL;
    }
    if (alternate_positioned)
        candidate.contexts |= QI_SELECT_POSITIONED;
    if (alternate_subtransaction)
        candidate.contexts |= QI_SELECT_SUBTRANSACTION;
    if (alternate_role_changed)
        candidate.contexts |= QI_SELECT_ROLE_CHANGED;
    switch (alternate_vote_fault)
    {
        case ALTERNATE_VOTE_MISSING:
            offered = NULL;
            break;
        case ALTERNATE_VOTE_WRONG_PROVIDER:
            candidate.provider = NULL;
            break;
        case ALTERNATE_VOTE_COPIED_REQUEST:
            copied_request = *request;
            candidate.request = &copied_request;
            break;
        case ALTERNATE_VOTE_NO_TOKEN:
            candidate.plan_token = NULL;
            break;
        case ALTERNATE_VOTE_ZERO_FINGERPRINT:
            candidate.plan_fingerprint = 0;
            break;
        case ALTERNATE_VOTE_BAD_DELIVERY:
            candidate.delivery = (QiSelectDelivery) 0;
            break;
    }
    if (alternate_vote_fault != ALTERNATE_VOTE_UNAPPROVED && !vote(offered, argument))
        return NULL;
    if (alternate_post_vote_refusal_ms > 0)
        pg_usleep((long) alternate_post_vote_refusal_ms * 1000L);
    if (budget != NULL && budget->expired(budget->argument))
    {
        receipt->plan_token = plan;
        receipt->refusal = QI_SELECT_REFUSAL_TIME_COMPLETION;
        return NULL;
    }
    if (alternate_post_vote_refusal_ms > 0)
    {
        alternate_post_vote_refusal_seen = true;
        return NULL;
    }
    cursor = palloc(sizeof(*cursor));
    *cursor = data;
    receipt->plan_token = plan;
    receipt->refusal = QI_SELECT_REFUSAL_NONE;
    receipt->committed = true;
    if (request->query == NULL && (request->context & QI_SELECT_NESTED))
        nested_native_selected = true;
    return cursor;
}

static void *
alternate_adopt(const QiSelectRequest *request, const QiSelectResources *grant,
                QiSelectVote vote, void *argument, QiSelectProviderReceipt *receipt)
{
    return alternate_adopt_budget(request, grant, NULL, vote, argument, receipt);
}

static bool
alternate_observe(void *lease, const QiSelectCandidate *candidate, const QiBenefitWorkload *workload,
                  QiSelectRuntimeMeasurements *runtime)
{
    if (lease != active_lease || !reserved)
        return false;
    fixture_identity(&alternate_window, workload);
    *runtime = (QiSelectRuntimeMeasurements) {
        .cache_resident_ppm = 1000000, .concurrent_queries = 1,
        .stats_confident = qi_stats_proven_confident(stats_unconfident ?
            QI_STATS_CONFIDENCE_UNKNOWN : QI_STATS_CONFIDENCE_PROVEN),
        .runtime_identity = 1,
    };
    return true;
}

static const char *
show_nested_native_plan(void)
{
    return nested_native_plan_seen ? "on" : "off";
}

static const char *
show_nested_native_selected(void)
{
    return nested_native_selected ? "on" : "off";
}

static const char *
show_start_audit_fault(void)
{
    return start_audit_fault_seen ? "on" : "off";
}

static const char *
show_run_audit_fault(void)
{
    return run_audit_fault_seen ? "on" : "off";
}

static void
pass_upper_paths(PlannerInfo *root, UpperRelationKind stage, RelOptInfo *input_rel, RelOptInfo *output_rel,
                 void *extra)
{
    if (previous_upper_paths != NULL)
        previous_upper_paths(root, stage, input_rel, output_rel, extra);
}

static void
assign_upper_paths_hook(bool value, void *extra)
{
    (void) extra;
    if (value && !upper_paths_hook_installed)
    {
        previous_upper_paths = create_upper_paths_hook;
        create_upper_paths_hook = pass_upper_paths;
        upper_paths_hook_installed = true;
    }
    else if (!value && upper_paths_hook_installed && create_upper_paths_hook == pass_upper_paths)
    {
        create_upper_paths_hook = previous_upper_paths;
        upper_paths_hook_installed = false;
    }
}

static void
assign_hide_duckdb_registration(bool value, void *extra)
{
    (void) extra;
    alternate_provider.next_provider = value && duckdb_provider != NULL ? duckdb_provider->next_provider :
        duckdb_provider;
}

static void
reset_last_nested_invocation(const char *value, void *extra)
{
    (void) value;
    (void) extra;
    last_nested_invocation = "none";
}

static const char *
show_last_nested_invocation(void)
{
    return last_nested_invocation;
}

static const char *
show_cleanup_fault(void)
{
    return cleanup_fault_seen ? "on" : "off";
}

static const char *
show_release_fault(void)
{
    return release_fault_seen ? "on" : "off";
}

static bool
alternate_begin(void *opaque, const QiSelectRequest *request)
{
    return true;
}

static bool
alternate_rewind(void *opaque)
{
    ((AlternateCursor *) opaque)->position = 0;
    return true;
}

static bool
alternate_next(void *opaque, TupleTableSlot *slot, ScanDirection direction)
{
    AlternateCursor *cursor = opaque;

    if (ScanDirectionIsForward(direction) && cursor->position <= cursor->count)
        cursor->position++;
    if (ScanDirectionIsBackward(direction) && cursor->position > 0)
        cursor->position--;
    if (cursor->position == 0 || cursor->position > cursor->count)
        return false;
    slot->tts_values[0] = Int32GetDatum(cursor->rows[cursor->position - 1].value);
    slot->tts_isnull[0] = false;
    return true;
}

static void
alternate_close(void *cursor)
{
    pfree(cursor);
}

static bool uncalibrated_cost;

/* Narrows every window's native total cost to nothing, so that no plan is inside one. */
static void
assign_uncalibrated_cost(bool value, void *extra)
{
    uint64 upper = value ? 0 : PG_UINT64_MAX;

    for (unsigned int i = 0; i < lengthof(fixture_windows); i++)
        fixture_windows[i].upper[QI_BENEFIT_NATIVE_TOTAL_MILLICOST] = upper;
    alternate_window.upper[QI_BENEFIT_NATIVE_TOTAL_MILLICOST] = upper;
}

static void
assign_short_budget_window(bool value, void *extra)
{
    /* A synthetic, independently controlled window for real PG timeout tests. */
    QiBenefitLatencyBounds bounds = value ?
        (QiBenefitLatencyBounds) {1800000000ULL, 2400000000ULL, 0, 1000000000ULL} :
        (QiBenefitLatencyBounds) {2100000000ULL, 6500000000ULL, 0, 1600000000ULL};

    fixture_windows[0].intervals.first_row = bounds;
    fixture_windows[0].intervals.completion = bounds;
    fixture_windows[0].intervals.partial = bounds;
    alternate_window.intervals.first_row = bounds;
    alternate_window.intervals.completion = bounds;
    alternate_window.intervals.partial = bounds;
}

static void
assign_stale_build(bool value, void *extra)
{
    calibration.provider_build = value ? "unmatched-build-for-test" : LAB_PROVIDER_BUILD;
    operation_calibration.provider_build = calibration.provider_build;
}

static void
assign_stale_operation(bool value, void *extra)
{
    operation_modules[0].attestation = value ? "unmatched-operation-for-test" : "operator-alias-fixture.1";
}

static void
assign_stale_function(bool value, void *extra)
{
    operation_modules[1].attestation = value ? "unmatched-function-for-test" : "comparison-function-fixture.1";
}

static Oid
canonical_operator(Oid alias)
{
    if (alias_oid == 0 || alias != (Oid) alias_oid)
        return InvalidOid;
    return OpernameGetOprid(list_make2(makeString("pg_catalog"), makeString("=")), INT4OID, INT4OID);
}

static Oid
canonical_comparison(Oid procedure)
{
    if (!function_enabled || procedure != F_INT4GT)
        return InvalidOid;
    return OpernameGetOprid(list_make2(makeString("pg_catalog"), makeString(">")), INT4OID, INT4OID);
}

static char lab_build[QI_BUILD_ID_CAPACITY];
static QiSelectProvider alternate_provider = {
        .version = QI_SELECT_PROVIDER_VERSION,
        .size = sizeof(QiSelectProvider),
        .postgres_version = PG_VERSION_NUM,
        .name = "test_alternative",
        .engine = "test_engine",
        .build = lab_build,
        .engine_build = lab_build,
        .attestation = "test-alternative.1",
        .planner_compatible = alternate_planner,
        .adopt = alternate_adopt,
        .begin_run = alternate_begin,
        .next = alternate_next,
        .close = alternate_close,
        .attests_native_plan = true,
        .rewind = alternate_rewind,
};

static QiSelectBudgetProvider alternate_budget_provider = {
    .version = QI_SELECT_BUDGET_PROVIDER_VERSION,
    .size = sizeof(QiSelectBudgetProvider),
    .provider = &alternate_provider,
    .adopt = alternate_adopt_budget,
};
static QiSelectBudgetProvider alternate_budget_tail;
static const QiSelectBudgetProvider *alternate_budget_next;

static void
assign_alternate_budget_fault(int fault, void *extra)
{
    alternate_budget_provider.adopt = fault == ALTERNATE_BUDGET_MISSING ? NULL : alternate_adopt_budget;
    alternate_budget_provider.next_provider = alternate_budget_next;
    if (fault == ALTERNATE_BUDGET_SHORT_TAIL || fault == ALTERNATE_BUDGET_DUPLICATE)
    {
        alternate_budget_tail = alternate_budget_provider;
        if (fault == ALTERNATE_BUDGET_SHORT_TAIL)
            alternate_budget_tail.size = offsetof(QiSelectBudgetProvider, next_provider);
        alternate_budget_provider.next_provider = &alternate_budget_tail;
    }
}

static const char *
show_budget_delay_seen(void)
{
    return budget_delay_seen ? "on" : "off";
}

static const char *
show_budget_delay_interrupt_seen(void)
{
    return budget_delay_interrupt_seen ? "on" : "off";
}

static const char *
show_budget_cleanup_interrupt_seen(void)
{
    return budget_cleanup_interrupt_seen ? "on" : "off";
}

static const char *
show_budget_cleanup_started_without_interrupt(void)
{
    return budget_cleanup_started_without_interrupt ? "on" : "off";
}

static const char *
show_budget_between_proposals_seen(void)
{
    return budget_between_proposals_seen ? "on" : "off";
}

static const char *
show_alternate_post_vote_refusal_seen(void)
{
    return alternate_post_vote_refusal_seen ? "on" : "off";
}

static const char *
show_budget_reserve_calls(void)
{
    static char buffer[32];

    snprintf(buffer, sizeof(buffer), UINT64_FORMAT, budget_reserve_calls);
    return buffer;
}

static void
check_budget_deadline_arithmetic(void)
{
    uint64 result;

    if (!qi_select_budget_deadline_limit(130, 10, 100, 20, 40, true, &result) || result != 40 ||
        qi_select_budget_deadline_limit(129, 10, 100, 20, 40, true, &result) ||
        !qi_select_budget_deadline_limit(129, 10, 100, 20, 40, false, &result) || result != 39 ||
        qi_select_budget_deadline_limit(110, 10, 100, 20, 40, false, &result) ||
        qi_select_budget_deadline_limit(109, 10, 100, 20, 40, false, &result) ||
        qi_select_budget_deadline_limit(5, 10, 100, 20, 40, false, &result) ||
        qi_select_budget_deadline_limit(130, 10, 100, 40, 40, false, &result) ||
        !qi_select_budget_deadline_limit(PG_UINT64_MAX, 1, PG_UINT64_MAX - 2,
                                         PG_UINT64_MAX - 1, PG_UINT64_MAX, true, &result) ||
        result != PG_UINT64_MAX)
        elog(ERROR, "SELECT budget deadline arithmetic failed");
}

static QiBenefitWindow
fixture_window(const char *name, unsigned int load, QiBenefitLatencyBounds bounds)
{
    /* Synthetic intervals exercise the routing and veto paths. */
    QiBenefitWindow window = {
        .version = QI_BENEFIT_WORKLOAD_VERSION,
        .evidence_id = name,
        .training_samples = 64,
        .validation_samples = 64,
        .minimum_coverage_ppm = 900000,
        .confidence_ppm = 950000,
        .intervals = {
            .first_row = bounds, .completion = bounds, .partial = bounds, .has_partial = true,
            .absolute_margin_ns = 50000000, .margin_ppm = 200000,
        },
        /* Synthetic held-out pairs, all of which met the saving. */
        .margin_confidence_ppm = 950000,
        .first_row_margin = {64, 64},
        .completion_margin = {64, 64},
        .partial_margin = {64, 64},
    };

    for (unsigned int i = 0; i < QI_BENEFIT_AXIS_COUNT; i++)
        window.upper[i] = PG_UINT64_MAX;
    window.lower[QI_BENEFIT_CACHE_RESIDENT_PPM] = 900000;
    window.upper[QI_BENEFIT_CACHE_RESIDENT_PPM] = 1000000;
    window.lower[QI_BENEFIT_CONCURRENT_QUERIES] = load;
    window.upper[QI_BENEFIT_CONCURRENT_QUERIES] = load;
    window.lower[QI_BENEFIT_RUNTIME_IDENTITY] = 1;
    window.upper[QI_BENEFIT_RUNTIME_IDENTITY] = 1;
    return window;
}

void
_PG_init(void)
{
    static QiSelectProvider future_provider = {
        .version = QI_SELECT_PROVIDER_VERSION + 1,
        .size = sizeof(QiSelectProvider)
    };
    static QiSelectCalibration alternate_calibration;
    static QiSelectCalibration future_calibration = {
        .version = QI_SELECT_CALIBRATION_VERSION + 1,
        .size = sizeof(QiSelectCalibration),
    };
    static PgDuckdbLocalOperationModule aliases = {
        .version = PGDUCKDB_LOCAL_OPERATOR_VERSION,
        .size = sizeof(PgDuckdbLocalOperationModule),
        .provider_build = LAB_PROVIDER_BUILD,
        .module_build = lab_build,
        .attestation = "operator-alias-fixture.1",
        .canonical_operator = canonical_operator
    };
    static PgDuckdbLocalOperationModule functions = {
        .version = PGDUCKDB_LOCAL_OPERATOR_VERSION,
        .size = sizeof(PgDuckdbLocalOperationModule),
        .provider_build = LAB_PROVIDER_BUILD,
        .module_build = lab_build,
        .attestation = "comparison-function-fixture.1",
        .canonical_comparison = canonical_comparison,
    };
    TimestampTz now = GetCurrentTimestamp();
    void **providers = find_rendezvous_variable(QI_SELECT_PROVIDERS_SLOT);
    void **budget_providers = find_rendezvous_variable(QI_SELECT_BUDGET_PROVIDERS_SLOT);
    void **operations = find_rendezvous_variable(PGDUCKDB_LOCAL_OPERATOR_SLOT);

    check_budget_deadline_arithmetic();
    fixture_windows[0] = fixture_window("fixture-idle", 1,
        (QiBenefitLatencyBounds) {2100000000ULL, 6500000000ULL, 0, 1600000000ULL});
    fixture_windows[1] = fixture_window("fixture-contended", 2,
        (QiBenefitLatencyBounds) {1000, 2000, 900000, 1100000});
    alternate_window = fixture_windows[0];
    qi_loaded_build_id((const void *) canonical_operator, lab_build);
    aliases.next = *operations;
    functions.next = &aliases;
    *operations = &functions;
    calibration.valid_from = TimestampTzPlusMilliseconds(now, -60000);
    calibration.expires_at = TimestampTzPlusMilliseconds(now, 3600000);
    calibration.next_calibration = *find_rendezvous_variable(QI_SELECT_CALIBRATIONS_SLOT);
    operation_calibration = calibration;
    operation_modules[0] = (QiSelectOperationIdentity) {lab_build, aliases.attestation};
    operation_modules[1] = (QiSelectOperationIdentity) {lab_build, functions.attestation};
    operation_calibration.operation_modules = operation_modules;
    operation_calibration.operation_module_count = lengthof(operation_modules);
    calibration.next_calibration = &operation_calibration;
    alternate_calibration = calibration;
    alternate_calibration.provider_name = alternate_provider.name;
    alternate_calibration.provider_build = alternate_provider.build;
    alternate_calibration.engine_build = alternate_provider.engine_build;
    alternate_calibration.attestation = alternate_provider.attestation;
    alternate_calibration.observe = alternate_observe;
    alternate_calibration.windows = &alternate_window;
    alternate_calibration.window_count = 1;
    alternate_calibration.next_calibration = &calibration;
    future_calibration.next_calibration = &alternate_calibration;
    *find_rendezvous_variable(QI_SELECT_CALIBRATIONS_SLOT) = &future_calibration;
    duckdb_provider = *providers;
    alternate_provider.next_provider = duckdb_provider;
    future_provider.next_provider = &alternate_provider;
    *providers = &future_provider;
    alternate_budget_next = *budget_providers;
    alternate_budget_provider.next_provider = alternate_budget_next;
    *budget_providers = &alternate_budget_provider;
    DefineCustomBoolVariable("qi_select_test.fail_scan", NULL, NULL, &fail_scan,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.cancel_scan", NULL, NULL, &cancel_scan,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.fail_start", NULL, NULL, &fail_start,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.fail_start_audit", NULL, NULL, &fail_start_audit,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomStringVariable("qi_select_test.start_audit_fault_seen", NULL, NULL, &start_audit_fault_guc,
                               "", PGC_INTERNAL, 0, NULL, NULL, show_start_audit_fault);
    DefineCustomBoolVariable("qi_select_test.fail_run_audit", NULL, NULL, &fail_run_audit,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomStringVariable("qi_select_test.run_audit_fault_seen", NULL, NULL, &run_audit_fault_guc,
                               "", PGC_INTERNAL, 0, NULL, NULL, show_run_audit_fault);
    DefineCustomStringVariable("qi_select_test.last_nested_invocation", NULL, NULL, &last_nested_invocation_guc,
                               "", PGC_SUSET, 0, NULL, reset_last_nested_invocation, show_last_nested_invocation);
    DefineCustomBoolVariable("qi_select_test.fail_native_run", NULL, NULL, &fail_native_run,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.fail_candidate_cleanup", NULL, NULL, &fail_candidate_cleanup,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomIntVariable("qi_select_test.budget_delay_ms", NULL, NULL, &budget_delay_ms,
                            0, 0, 5000, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomIntVariable("qi_select_test.slow_success_ms", NULL, NULL, &slow_success_ms,
                            0, 0, 5000, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomIntVariable("qi_select_test.native_success_ms", NULL, NULL, &native_success_ms,
                            0, 0, 5000, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomIntVariable("qi_select_test.budget_cleanup_delay_ms", NULL, NULL, &budget_cleanup_delay_ms,
                            0, 0, 5000, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomIntVariable("qi_select_test.budget_pre_vote_ms", NULL, NULL, &budget_pre_vote_ms,
                            0, 0, 5000, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomIntVariable("qi_select_test.budget_between_proposals_ms", NULL, NULL,
                            &budget_between_proposals_ms, 0, 0, 5000, PGC_SUSET, 0,
                            NULL, NULL, NULL);
    DefineCustomStringVariable("qi_select_test.budget_between_proposals_seen", NULL, NULL,
                               &budget_between_proposals_seen_guc, "", PGC_INTERNAL, 0,
                               NULL, NULL, show_budget_between_proposals_seen);
    DefineCustomIntVariable("qi_select_test.alternate_post_vote_refusal_ms", NULL, NULL,
                            &alternate_post_vote_refusal_ms, 0, 0, 5000, PGC_SUSET, 0,
                            NULL, NULL, NULL);
    DefineCustomStringVariable("qi_select_test.alternate_post_vote_refusal_seen", NULL, NULL,
                               &alternate_post_vote_refusal_seen_guc, "", PGC_INTERNAL, 0,
                               NULL, NULL, show_alternate_post_vote_refusal_seen);
    DefineCustomBoolVariable("qi_select_test.short_budget_window", NULL, NULL,
                             &short_budget_window, false, PGC_SUSET, 0, NULL,
                             assign_short_budget_window, NULL);
    DefineCustomStringVariable("qi_select_test.budget_delay_seen", NULL, NULL, &budget_delay_seen_guc,
                               "", PGC_INTERNAL, 0, NULL, NULL, show_budget_delay_seen);
    DefineCustomStringVariable("qi_select_test.budget_delay_interrupt_seen", NULL, NULL,
                               &budget_delay_interrupt_seen_guc, "", PGC_INTERNAL, 0,
                               NULL, NULL, show_budget_delay_interrupt_seen);
    DefineCustomStringVariable("qi_select_test.budget_cleanup_interrupt_seen", NULL, NULL,
                               &budget_cleanup_interrupt_seen_guc, "", PGC_INTERNAL, 0,
                               NULL, NULL, show_budget_cleanup_interrupt_seen);
    DefineCustomStringVariable("qi_select_test.budget_cleanup_started_without_interrupt", NULL, NULL,
                               &budget_cleanup_started_without_interrupt_guc, "", PGC_INTERNAL, 0,
                               NULL, NULL, show_budget_cleanup_started_without_interrupt);
    DefineCustomStringVariable("qi_select_test.budget_reserve_calls", NULL, NULL, &budget_reserve_calls_guc,
                               "", PGC_INTERNAL, 0, NULL, NULL, show_budget_reserve_calls);
    DefineCustomEnumVariable("qi_select_test.alternate_budget_fault", NULL, NULL,
                             &alternate_budget_fault, ALTERNATE_BUDGET_VALID, alternate_budget_fault_options,
                             PGC_SUSET, 0, NULL, assign_alternate_budget_fault, NULL);
    DefineCustomBoolVariable("qi_select_test.fail_run", NULL, NULL, &fail_run,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.double_fault", NULL, NULL, &double_fault,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomStringVariable("qi_select_test.cleanup_fault_seen", NULL, NULL, &cleanup_fault_guc,
                               "", PGC_INTERNAL, 0, NULL, NULL, show_cleanup_fault);
    DefineCustomBoolVariable("qi_select_test.fail_release", NULL, NULL, &fail_release,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomStringVariable("qi_select_test.release_fault_seen", NULL, NULL, &release_fault_guc,
                               "", PGC_INTERNAL, 0, NULL, NULL, show_release_fault);
    DefineCustomBoolVariable("qi_select_test.require_pushdown", NULL, NULL, &require_pushdown,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.resource_veto", NULL, NULL, &resource_veto,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.memory_veto", NULL, NULL, &memory_veto,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.spill_veto", NULL, NULL, &spill_veto,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.benefit_veto", NULL, NULL, &benefit_veto,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.cache_uncovered", NULL, NULL, &cache_uncovered,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.stats_unconfident", NULL, NULL, &stats_unconfident,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomIntVariable("qi_select_test.heldout_pairs", NULL, NULL, &heldout_pairs,
                            64, 0, 64, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomIntVariable("qi_select_test.heldout_wins", NULL, NULL, &heldout_wins,
                            64, 0, 64, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.overlapping_windows", NULL, NULL, &overlapping_windows,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.runtime_changed", NULL, NULL, &runtime_changed,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.shared_capacity", NULL, NULL, &shared_capacity,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomStringVariable("qi_select_test.expected_structure", NULL, NULL, &expected_structure,
                               "", PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomStringVariable("qi_select_test.expected_provider_structure", NULL, NULL, &expected_provider_structure,
                               "", PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.stale_build", NULL, NULL, &stale_build,
                             false, PGC_SUSET, 0, NULL, assign_stale_build, NULL);
    DefineCustomBoolVariable("qi_select_test.stale_operation", NULL, NULL, &stale_operation,
                             false, PGC_SUSET, 0, NULL, assign_stale_operation, NULL);
    DefineCustomBoolVariable("qi_select_test.stale_function", NULL, NULL, &stale_function,
                             false, PGC_SUSET, 0, NULL, assign_stale_function, NULL);
    DefineCustomBoolVariable("qi_select_test.comparison_function", NULL, NULL, &function_enabled,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomIntVariable("qi_select_test.alias_oid", NULL, NULL, &alias_oid,
                            0, 0, INT_MAX, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.alternate_provider", NULL, NULL, &alternate_provider_enabled,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.alternate_values", NULL, NULL, &alternate_values_enabled,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.alternate_max_fingerprint", NULL, NULL, &alternate_max_fingerprint,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.alternate_positioned", NULL, NULL, &alternate_positioned,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.alternate_role_changed", NULL, NULL, &alternate_role_changed,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.upper_paths_hook", NULL, NULL, &upper_paths_hook_setting,
                             false, PGC_SUSET, 0, NULL, assign_upper_paths_hook, NULL);
    DefineCustomBoolVariable("qi_select_test.hide_duckdb_registration", NULL, NULL, &hide_duckdb_registration,
                             false, PGC_SUSET, 0, NULL, assign_hide_duckdb_registration, NULL);
    DefineCustomBoolVariable("qi_select_test.uncalibrated_cost", NULL, NULL, &uncalibrated_cost,
                             false, PGC_SUSET, 0, NULL, assign_uncalibrated_cost, NULL);
    DefineCustomIntVariable("qi_select_test.address_baseline_mb", NULL, NULL, &address_baseline_mb,
                            0, 0, INT_MAX, PGC_POSTMASTER, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.alternate_subtransaction", NULL, NULL, &alternate_subtransaction,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.alternate_no_result_binary", NULL, NULL, &alternate_no_result_binary,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.alternate_stream_without_resume", NULL, NULL,
                             &alternate_stream_without_resume, false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.alternate_bad_plan", NULL, NULL, &alternate_bad_plan,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.alternate_missing_source_value", NULL, NULL,
                             &alternate_missing_source_value, false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomEnumVariable("qi_select_test.alternate_vote_fault", NULL, NULL, &alternate_vote_fault,
                             ALTERNATE_VOTE_VALID, alternate_vote_fault_options, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomBoolVariable("qi_select_test.allow_read_write", NULL, NULL, &allow_read_write,
                             false, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomStringVariable("qi_select_test.nested_native_plan", NULL, NULL, &nested_native_plan_guc,
                               "", PGC_INTERNAL, 0, NULL, NULL, show_nested_native_plan);
    DefineCustomStringVariable("qi_select_test.nested_native_selected", NULL, NULL, &nested_native_selected_guc,
                               "", PGC_INTERNAL, 0, NULL, NULL, show_nested_native_selected);
    previous_start = ExecutorStart_hook;
    ExecutorStart_hook = check_start;
    previous_run = ExecutorRun_hook;
    ExecutorRun_hook = check_run;
    previous_end = ExecutorEnd_hook;
    ExecutorEnd_hook = check_end;
    previous_log = emit_log_hook;
    emit_log_hook = fail_audit_log;
    previous_shmem_request = shmem_request_hook;
    shmem_request_hook = request_test_capacity;
    previous_shmem_startup = shmem_startup_hook;
    shmem_startup_hook = initialize_test_capacity;
}
