/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: Apache-2.0
 *
 * Reference measured site for qualified SELECT routing. prepare.sh generates
 * build_ids.h for the exact binaries and fit.py generates windows.h from
 * paired measurements; see README.md.
 */
#include "postgres.h"

#include <fcntl.h>
#include <math.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <unistd.h>

#include "access/relation.h"
#include "access/xact.h"
#include "common/relpath.h"
#include "fmgr.h"
#include "miscadmin.h"
#include "nodes/parsenodes.h"
#include "pg_qi/qi_select_route.h"
#include "pg_qi/qi_stats_confidence.h"
#include "port/atomics.h"
#include "storage/ipc.h"
#include "storage/lmgr.h"
#include "storage/lwlock.h"
#include "storage/shmem.h"
#include "storage/procarray.h"
#include "utils/guc.h"
#include "utils/rel.h"
#include "utils/relcache.h"
#include "utils/timestamp.h"

#include "build_ids.h"
#include "windows.h"
#include "site_affinity.h"
#include "site_scope.h"

/*
 * Real measurement windows require an independently verified seal. The
 * functional fixture remains a separate synthetic calibration; an unbound
 * reference build cannot infer confidence from cumulative counters.
 */
#if defined(SITE_FUNCTIONAL_FIXTURE) && defined(SITE_MEASURED_BINDING)
#error "Functional and measured statistics proofs are mutually exclusive"
#endif
#ifdef SITE_MEASURED_BINDING
#include "site_measurement_seal.h"
#elif defined(SITE_FUNCTIONAL_FIXTURE)
#ifndef SITE_COLLECTING
#error "The functional fixture proof cannot be used in a fitted calibration"
#endif
#include "site_fixture_stats.h"
#else
static QiStatsConfidenceState
site_relation_confidence(Relation table)
{
    (void) table;
    return QI_STATS_CONFIDENCE_UNKNOWN;
}
#endif

PG_MODULE_MAGIC;

void _PG_init(void);

typedef struct SiteLease
{
    QiSelectRuntimeMeasurements observed;
    bool held;
} SiteLease;

typedef struct CacheSample
{
    uint64 identity;
    uint32 minimum_residency;
} CacheSample;

static SiteLease capacity;
static pg_atomic_uint32 *cluster_capacity;
static shmem_request_hook_type previous_request;
static shmem_startup_hook_type previous_startup;
static char *cache_guc;
static char cache_text[16];
static char *connections_guc;
static char connections_text[16];
static char *capacity_guc;
#ifdef SITE_MEASURED_BINDING
static char *seal_guc;
#endif

static uint64
identity_word(uint64 hash, uint64 value)
{
    return (hash ^ value) * UINT64CONST(1099511628211);
}

static uint64
identity_setting(uint64 hash, const char *name)
{
    const unsigned char *value = (const unsigned char *) GetConfigOption(name, false, false);

    while (*value)
        hash = identity_word(hash, *value++);
    return identity_word(hash, 0);
}

static int
open_main_fork(Relation relation)
{
#if PG_VERSION_NUM >= 180000
    /* PostgreSQL 18 returns the path in a fixed-size value. */
    RelPathStr path = relpathperm(relation->rd_locator, MAIN_FORKNUM);

    return open(path.str, O_RDONLY | O_CLOEXEC);
#else
    char *path = relpathperm(relation->rd_locator, MAIN_FORKNUM);
    int fd = open(path, O_RDONLY | O_CLOEXEC);

    pfree(path);
    return fd;
#endif
}

static bool
measure_file(Relation relation, CacheSample *cache)
{
    int fd = open_main_fork(relation);
    const long page_bytes = sysconf(_SC_PAGESIZE);
    const Size chunk_size = 32 * (Size) 1024 * 1024;
    struct stat status;
    unsigned char *residency;
    uint64 total = 0;
    uint64 resident = 0;
    bool success = false;

    if (fd == -1)
        return false;
    if (page_bytes <= 0 || (chunk_size % page_bytes) != 0 ||
        fstat(fd, &status) != 0 || status.st_size < 0 ||
        status.st_size >= (off_t) RELSEG_SIZE * BLCKSZ)
    {
        close(fd);
        return false;
    }
    residency = palloc(chunk_size / page_bytes);
    for (off_t offset = 0; offset < status.st_size; offset += chunk_size)
    {
        Size bytes = Min((off_t) chunk_size, status.st_size - offset);
        Size pages = (bytes + page_bytes - 1) / page_bytes;
        void *view = mmap(NULL, bytes, PROT_NONE, MAP_SHARED, fd, offset);
        int result;

        if (view == MAP_FAILED)
            goto finish;
        result = mincore(view, bytes, residency);
        munmap(view, bytes);
        if (result != 0)
            goto finish;
        total += pages;
        for (Size i = 0; i < pages; i++)
            resident += (residency[i] & 1) != 0;
    }
    if (total != 0)
        cache->minimum_residency = Min(cache->minimum_residency, (uint32) (1000000 * resident / total));
    success = true;
finish:
    pfree(residency);
    close(fd);
    return success;
}

static bool
measure_relation(Relation table, CacheSample *cache);

/*
 * Samples a relation that the plan holds no lock on, such as an index or a
 * TOAST table. Waiting for its lock could stall a statement that PostgreSQL
 * would run at once, so a busy relation counts as unmeasurable.
 */
static bool
measure_related(Oid relid, CacheSample *cache)
{
    Relation relation;
    bool valid;

    if (!ConditionalLockRelationOid(relid, AccessShareLock))
        return false;
    relation = try_relation_open(relid, NoLock);
    if (relation == NULL)
    {
        UnlockRelationOid(relid, AccessShareLock);
        return false;
    }
    valid = relation->rd_rel->relkind == RELKIND_TOASTVALUE ? measure_relation(relation, cache) :
        measure_file(relation, cache);
    relation_close(relation, AccessShareLock);
    return valid;
}

static bool
measure_relation(Relation table, CacheSample *cache)
{
    List *indexes;
    ListCell *cell;
    Oid toast = table->rd_rel->reltoastrelid;
    bool valid;

    if (!RELKIND_HAS_STORAGE(table->rd_rel->relkind) || !measure_file(table, cache))
        return false;
    indexes = RelationGetIndexList(table);
    valid = true;
    foreach(cell, indexes)
    {
        valid = measure_related(lfirst_oid(cell), cache);
        if (!valid)
            break;
    }
    list_free(indexes);
    if (valid && OidIsValid(toast))
        valid = measure_related(toast, cache);
    return valid;
}

static void
request_capacity(void)
{
    if (previous_request)
        previous_request();
    RequestAddinShmemSpace(MAXALIGN(sizeof(*cluster_capacity)));
#ifdef SITE_MEASURED_BINDING
    seal_request();
#endif
}

static void
initialize_capacity(void)
{
    bool found;

    if (previous_startup)
        previous_startup();
    LWLockAcquire(AddinShmemInitLock, LW_EXCLUSIVE);
    cluster_capacity = ShmemInitStruct("pg_qi measured capacity", sizeof(*cluster_capacity), &found);
    if (!found)
        pg_atomic_init_u32(cluster_capacity, 0);
#ifdef SITE_MEASURED_BINDING
    seal_initialize();
#endif
    LWLockRelease(AddinShmemInitLock);
}

#ifndef SITE_COLLECTING
static bool
estimate_ceil(double value, uint64 *estimate)
{
    value = ceil(value);
    if (!isfinite(value) || value < 0 || value >= 0x1p64)
        return false;
    *estimate = (uint64) value;
    return true;
}

/*
 * Whether a confirmed window could hold this request on the axes that the native
 * plan and the request already fix, computed as the router computes them for
 * the benefit workload. A request outside every window could only end in
 * profile_unknown after a provider planned it, so the site refuses it first,
 * before it samples storage or a provider is asked. The window's other axes are
 * checked by the router once the candidate is known.
 */
static bool
calibrated_shape(const QiSelectRequest *request)
{
    const Plan *native = request->executor->plannedstmt->planTree;
    static const QiBenefitWorkloadAxis known[] = {
        QI_BENEFIT_NATIVE_STARTUP_MILLICOST, QI_BENEFIT_NATIVE_TOTAL_MILLICOST, QI_BENEFIT_NATIVE_ROWS,
        QI_BENEFIT_FETCH_ROWS, QI_BENEFIT_INVOCATION, QI_BENEFIT_OUTPUT_FORMATS,
    };
    uint64 axis[QI_BENEFIT_AXIS_COUNT] = {0};

    /* The router refuses estimates it cannot measure; leave that decision to it. */
    if (!estimate_ceil(native->startup_cost * 1000, &axis[QI_BENEFIT_NATIVE_STARTUP_MILLICOST]) ||
        !estimate_ceil(native->total_cost * 1000, &axis[QI_BENEFIT_NATIVE_TOTAL_MILLICOST]) ||
        !estimate_ceil(native->plan_rows, &axis[QI_BENEFIT_NATIVE_ROWS]))
        return true;
    axis[QI_BENEFIT_FETCH_ROWS] = request->fetch_count;
    axis[QI_BENEFIT_INVOCATION] = request->invocation;
    axis[QI_BENEFIT_OUTPUT_FORMATS] = request->context & (QI_SELECT_TEXT | QI_SELECT_BINARY);
    for (unsigned int i = 0; i < lengthof(site_windows); i++)
    {
        const QiBenefitWindow *window = &site_windows[i];
        bool inside = window->version == QI_BENEFIT_WORKLOAD_VERSION &&
            (axis[QI_BENEFIT_FETCH_ROWS] == 0 || window->intervals.has_partial);

        for (unsigned int k = 0; inside && k < lengthof(known); k++)
            inside = axis[known[k]] >= window->lower[known[k]] && axis[known[k]] <= window->upper[known[k]];
        if (inside)
            return true;
    }
    return false;
}
#endif

static void *
reserve(const QiSelectRequest *request, QiSelectResources *grant, QiSelectSiteRefusal *refusal)
{
    struct rlimit limit = {0};
    bool limit_known;
    CacheSample cache = {.identity = UINT64CONST(14695981039346656037), .minimum_residency = 1000000};
    ListCell *cell;
    int connected;
    cpu_set_t cpus;
    int available_cpus;
    uint32 available = 0;
    bool stats_confident = true;
    bool observed_relation = false;
#ifdef SITE_MEASURED_BINDING
    bool seal_locks[lengthof(seal_guard_relations)] = {false};
#endif
    static const char *const settings[] = {
        "work_mem", "shared_buffers", "jit", "max_parallel_workers_per_gather",
        "enable_presorted_aggregate", "TimeZone", "server_encoding", "client_encoding", "duckdb.max_memory"
    };
#ifdef SITE_CPU_AFFINITY
    static const int expected_affinity[] = SITE_CPU_AFFINITY;
#endif
#ifdef SITE_PGSS_BUILD
    static const char *const monitor_settings[] = {
        "compute_query_id", "pg_stat_statements.track", "pg_stat_statements.track_planning",
        "pg_stat_statements.track_utility", "pg_stat_statements.max", "pg_stat_statements.save"
    };
#endif

    *refusal = QI_SELECT_SITE_CAPACITY;
    if (capacity.held)
        return NULL;
    *refusal = QI_SELECT_SITE_SCOPE;
    limit_known = getrlimit(RLIMIT_AS, &limit) == 0;
    if (!site_configuration_in_scope(XactReadOnly, MaxConnections, work_mem, limit_known, limit.rlim_cur))
        return NULL;
#ifndef SITE_COLLECTING
    if (!calibrated_shape(request))
        return NULL;
#endif

    /*
     * The load is every client connection of the server, whichever database
     * it uses: the connection limit bounds them all, and they share the host.
     */
    connected = CountDBConnections(InvalidOid);
    if (connected < 1)
        return NULL;
    /* PQ-91: no delegation while the client sessions occupy every CPU the server may use. */
    *refusal = QI_SELECT_SITE_CAPACITY;
    available_cpus = site_observe_affinity(&cpus);
    if (!site_has_spare_cpu(connected, available_cpus))
        return NULL;
#if defined(SITE_CPU_AFFINITY) || !defined(SITE_COLLECTING)
    *refusal = QI_SELECT_SITE_SCOPE;
#ifdef SITE_CPU_AFFINITY
    if (!site_matches_affinity(&cpus, available_cpus, expected_affinity, lengthof(expected_affinity)))
        return NULL;
#else
    /* Historical offline evidence without a measured mask cannot be activated. */
    return NULL;
#endif
#endif
    *refusal = QI_SELECT_SITE_STORAGE;
    /*
     * Only the relations the plan reads, which the executor has locked. The
     * plan's relationOids also lists every regclass and oid constant.
     */
    foreach (cell, request->executor->plannedstmt->rtable)
    {
        const RangeTblEntry *entry = lfirst_node(RangeTblEntry, cell);
        Relation relation;
        bool sampled;

        if (entry->rtekind != RTE_RELATION)
            continue;
        relation = RelationIdGetRelation(entry->relid);
        if (!RelationIsValid(relation))
            return NULL;
        observed_relation = true;
        stats_confident = stats_confident &&
            qi_stats_proven_confident(site_relation_confidence(relation));
        sampled = measure_relation(relation, &cache);
        RelationClose(relation);
        if (!sampled)
            return NULL;
    }
    /*
     * The runtime identity covers the effective configuration and, for a
     * real measured site, the exact independently verified data/statistics
     * seal. A fitted window from another seal cannot be reused.
     */
    for (int i = 0; i < lengthof(settings); ++i)
        cache.identity = identity_setting(cache.identity, settings[i]);
#ifdef SITE_PGSS_BUILD
    for (int i = 0; i < lengthof(monitor_settings); ++i)
        cache.identity = identity_setting(cache.identity, monitor_settings[i]);
#endif
#ifdef SITE_MEASURED_BINDING
    for (const unsigned char *value = (const unsigned char *) SITE_SEAL_ID; *value; value++)
        cache.identity = identity_word(cache.identity, *value);
    cache.identity = identity_word(cache.identity, 0);
#endif
    capacity.observed = (QiSelectRuntimeMeasurements) {
        .cache_resident_ppm = cache.minimum_residency,
        .concurrent_queries = connected,
        .stats_confident = observed_relation && stats_confident,
        .runtime_identity = cache.identity,
    };
    *refusal = QI_SELECT_SITE_CAPACITY;
#ifdef SITE_MEASURED_BINDING
    /* Finish the fallible proof before taking ownership of the capacity slot. */
    if (pg_atomic_read_u32(cluster_capacity) != 0)
        return NULL;
    if (capacity.observed.stats_confident)
        capacity.observed.stats_confident = seal_protect_read(seal_locks);
#endif
    if (!pg_atomic_compare_exchange_u32(cluster_capacity, &available, 1))
    {
#ifdef SITE_MEASURED_BINDING
        seal_release_read_locks(seal_locks);
#endif
        return NULL;
    }
    *grant = (QiSelectResources) {limit.rlim_cur, SITE_SPILL_BYTES, limit.rlim_cur, 0};
    capacity.held = true;
    return &capacity;
}

static bool
observe(void *lease, const QiSelectCandidate *candidate,
        const QiBenefitWorkload *workload, QiSelectRuntimeMeasurements *observed)
{
    if (lease != &capacity || !capacity.held)
        return false;
    *observed = capacity.observed;
#ifdef SITE_MEASURED_BINDING
    /* The provider callback only checks the already protected attestation. */
    observed->stats_confident = observed->stats_confident && seal_is_ready();
#endif
#ifdef SITE_COLLECTING
    for (unsigned int axis = 0; axis < QI_BENEFIT_AXIS_COUNT; axis++)
        if (qi_benefit_axis_is_categorical(axis))
        {
            uint64 identity = axis == QI_BENEFIT_RUNTIME_IDENTITY ?
                observed->runtime_identity : workload->axis[axis];
            site_windows[0].lower[axis] = site_windows[0].upper[axis] = identity;
        }
#endif
    return true;
}

static void
release(void *lease)
{
    ((SiteLease *) lease)->held = false;
    pg_atomic_write_u32(cluster_capacity, 0);
}

static const char *
show_cache(void)
{
    snprintf(cache_text, sizeof(cache_text), "%u", capacity.observed.cache_resident_ppm);
    return cache_text;
}

/* The load the site would attest now, so a measurement can wait for the intended one. */
static const char *
show_connections(void)
{
    snprintf(connections_text, sizeof(connections_text), "%d", CountDBConnections(InvalidOid));
    return connections_text;
}

/* Whether a read holds the cluster-wide slot. */
static const char *
show_capacity(void)
{
    return cluster_capacity != NULL && pg_atomic_read_u32(cluster_capacity) != 0 ? "held" : "free";
}

#ifdef SITE_MEASURED_BINDING
static const char *
show_seal(void)
{
    return seal_is_ready() ? SITE_SEAL_ID : "unavailable";
}
#endif

void
_PG_init(void)
{
    static QiSelectCalibration site = {
        .version = QI_SELECT_CALIBRATION_VERSION,
        .size = sizeof(QiSelectCalibration),
        .postgres_version = PG_VERSION_NUM,
        .provider_abi_version = QI_SELECT_PROVIDER_VERSION,
        .postgres_build = SITE_POSTGRES_BUILD,
        .pg_qi_build = SITE_ROUTER_BUILD,
        .provider_name = "pg_duckdb",
        .provider_build = SITE_PROVIDER_BUILD,
        .engine_build = SITE_ENGINE_BUILD,
        .attestation = SITE_PROVIDER_ATTESTATION,
        .reserve = reserve,
        .observe = observe,
        .windows = site_windows,
        .window_count = lengthof(site_windows),
        .release = release,
#ifdef SITE_PGSS_BUILD
        .pgss_build = SITE_PGSS_BUILD,
        .monitor_profile = SITE_MONITOR_PROFILE,
#endif
    };
    void **registry = find_rendezvous_variable(QI_SELECT_CALIBRATIONS_SLOT);

    previous_request = shmem_request_hook;
    shmem_request_hook = request_capacity;
    previous_startup = shmem_startup_hook;
    shmem_startup_hook = initialize_capacity;
    site.valid_from = SITE_VALID_FROM;
    site.expires_at = SITE_EXPIRES_AT;
    site.next_calibration = *registry;
    *registry = &site;
    DefineCustomStringVariable("qi_select_test.cache_ppm", NULL, NULL, &cache_guc,
                               "", PGC_INTERNAL, 0, NULL, NULL, show_cache);
    DefineCustomStringVariable("qi_select_test.connections", NULL, NULL, &connections_guc,
                               "", PGC_INTERNAL, 0, NULL, NULL, show_connections);
    DefineCustomStringVariable("qi_select_test.capacity", NULL, NULL, &capacity_guc,
                               "", PGC_INTERNAL, 0, NULL, NULL, show_capacity);
#ifdef SITE_MEASURED_BINDING
    DefineCustomStringVariable("qi_select_test.data_seal", NULL, NULL, &seal_guc,
                               "", PGC_INTERNAL, 0, NULL, NULL, show_seal);
    seal_register();
#endif
}
