/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: Apache-2.0
 */

#include "postgres.h"

#include <math.h>

#include "executor/executor.h"
#include "fmgr.h"
#include "nodes/nodeFuncs.h"
#include "pg_qi/qi_loaded_build_id.h"
#include "pg_qi/qi_pgss_context.h"
#include "pg_qi/qi_select_route_site_internal.h"
#include "portability/instr_time.h"
#include "utils/lsyscache.h"
#include "utils/timeout.h"
#include "utils/timestamp.h"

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

static char qi_select_postgres_build[QI_BUILD_ID_CAPACITY];
static char qi_select_router_build[QI_BUILD_ID_CAPACITY];

static bool qi_select_estimate_ceil(double value, uint64 *estimate);

bool
qi_select_calibration_current(const QiSelectCalibration *site)
{
    TimestampTz now = GetCurrentTimestamp();

    return !TIMESTAMP_NOT_FINITE(site->valid_from) && !TIMESTAMP_NOT_FINITE(site->expires_at) &&
        now >= site->valid_from && now < site->expires_at;
}

bool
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
        qi_select_calibration_current(site) && qi_pgss_calibration_matches(site);
}

/*
 * Whether a window of a registered calibration could hold a plan with this
 * native cost and row estimate. These are the only workload axes known when
 * the plan is made; the router and the site check the others at execution.
 * With no calibration registered, execution records the refusal itself.
 */
bool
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
        if (!qi_pgss_calibration_matches(site))
            continue;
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

bool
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

bool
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

bool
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

bool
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

void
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

void
qi_select_capacity_reset(void)
{
    MemSet(qi_select_capacity_failures, 0, sizeof(qi_select_capacity_failures));
    qi_select_next_failure = 0;
}

bool
qi_select_site_builds_named(void)
{
    return qi_select_build_named(qi_select_router_build) &&
        qi_select_build_named(qi_select_postgres_build);
}

void
qi_select_site_init(void)
{
    qi_loaded_build_id((const void *) standard_planner, qi_select_postgres_build);
    qi_loaded_build_id((const void *) qi_select_route_init, qi_select_router_build);
}
