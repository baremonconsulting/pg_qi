/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: Apache-2.0
 */

#include "postgres.h"

#include "fmgr.h"
#include "pg_qi/qi_pgss_context.h"
#include "utils/guc.h"
#include "utils/varlena.h"

static bool pgss_requested;

#if defined(__linux__) && defined(__ELF__) && !defined(EXEC_BACKEND) && PG_VERSION_NUM == 180007
#include <dlfcn.h>

#include "commands/explain.h"
#include "miscadmin.h"
#include "parser/analyze.h"
#include "pg_qi/qi_loaded_build_id.h"
#include "storage/ipc.h"
#include "tcop/utility.h"

typedef struct QiPgssHooks
{
    planner_hook_type planner;
    post_parse_analyze_hook_type parse;
    ExecutorStart_hook_type start;
    ExecutorRun_hook_type run;
    ExecutorFinish_hook_type finish;
    ExecutorEnd_hook_type end;
    ProcessUtility_hook_type utility;
    ExplainOneQuery_hook_type explain;
    emit_log_hook_type log;
    shmem_request_hook_type request;
    shmem_startup_hook_type startup;
} QiPgssHooks;

static QiPgssHooks pgss_hooks;
static bool pgss_valid;
static char pgss_build[QI_BUILD_ID_CAPACITY];
static char provider_build[QI_BUILD_ID_CAPACITY];
static char site_build[QI_BUILD_ID_CAPACITY];
static shmem_startup_hook_type previous_startup;
static ExplainOneQuery_hook_type provider_explain;
static emit_log_hook_type provider_log;
static const QiSelectProvider *reference_provider;
static const QiSelectCalibration *reference_site;

static const char *
library_name(const char *path)
{
    const char *slash = strrchr(path, '/');

    return slash == NULL ? path : slash + 1;
}

static bool
same_image(const void *symbol, const void *base)
{
    Dl_info info;

    return symbol != NULL && dladdr(symbol, &info) != 0 && info.dli_fbase == base;
}

static bool
optional_image(const void *symbol, const void *base)
{
    return symbol == NULL || same_image(symbol, base);
}

static bool
library_image(const void *symbol, const char *name, Dl_info *info)
{
    return symbol != NULL && dladdr(symbol, info) != 0 && info->dli_fname != NULL &&
        strcmp(library_name(info->dli_fname), name) == 0;
}

static bool
capture_inner_hooks(bool has_site)
{
    Dl_info provider_image;
    const void *base;
    const QiSelectProvider *provider = *find_rendezvous_variable(QI_SELECT_PROVIDERS_SLOT);

    /* The pinned provider also owns ProcessUtility through its DDL integration. */
    if (!library_image((const void *) planner_hook, "pg_duckdb.so", &provider_image))
    {
        elog(DEBUG1, "pg_qi monitor refused: provider planner identity");
        return false;
    }
    base = provider_image.dli_fbase;
    if (!same_image((const void *) ExecutorStart_hook, base) ||
        !same_image((const void *) ExecutorFinish_hook, base) ||
        !same_image((const void *) post_parse_analyze_hook, base) ||
        !same_image((const void *) ExplainOneQuery_hook, base) ||
        !same_image((const void *) emit_log_hook, base) ||
        !same_image((const void *) ProcessUtility_hook, base) || ExecutorRun_hook != NULL ||
        ExecutorEnd_hook != NULL ||
        !qi_loaded_build_id((const void *) planner_hook, provider_build))
    {
        elog(DEBUG1, "pg_qi monitor refused: provider hook identity");
        return false;
    }
    if (provider == NULL || provider->version != QI_SELECT_PROVIDER_VERSION ||
        provider->size != sizeof(*provider) || provider->postgres_version != PG_VERSION_NUM ||
        provider->name == NULL || provider->build == NULL || strcmp(provider->name, "pg_duckdb") != 0 ||
        strcmp(provider->build, provider_build) != 0 ||
        !same_image((const void *) provider->planner_compatible, base) ||
        !same_image((const void *) provider->adopt, base) ||
        !same_image((const void *) provider->next, base) ||
        !same_image((const void *) provider->close, base) ||
        !optional_image((const void *) provider->begin_run, base) ||
        !optional_image((const void *) provider->scan_count, base) ||
        !optional_image((const void *) provider->rewind, base) ||
        !optional_image((const void *) provider->nested_carrier, base))
    {
        elog(DEBUG1, "pg_qi monitor refused: provider registry identity");
        return false;
    }
    if (has_site)
    {
        Dl_info site_image;
        const QiSelectCalibration *site = *find_rendezvous_variable(QI_SELECT_CALIBRATIONS_SLOT);

        if (!library_image((const void *) shmem_startup_hook, "qi_measured_site.so", &site_image) ||
            !same_image((const void *) shmem_request_hook, site_image.dli_fbase) || site == NULL ||
            site->version != QI_SELECT_CALIBRATION_VERSION || site->size != sizeof(*site) ||
            !same_image((const void *) site->reserve, site_image.dli_fbase) ||
            !same_image((const void *) site->observe, site_image.dli_fbase) ||
            !same_image((const void *) site->release, site_image.dli_fbase) ||
            !qi_loaded_build_id((const void *) site->reserve, site_build))
        {
            elog(DEBUG1, "pg_qi monitor refused: measured site identity");
            return false;
        }
        reference_site = site;
    }
    else if (!optional_image((const void *) shmem_startup_hook, base) ||
             !optional_image((const void *) shmem_request_hook, base))
        return false;

    reference_provider = provider;
    provider_explain = ExplainOneQuery_hook;
    provider_log = emit_log_hook;
    return true;
}

static void
capture_pgss_hooks(void)
{
    Dl_info monitor_image;
    const void *base;

    /* A postmaster restart must never retain an earlier successful snapshot. */
    pgss_valid = false;
    pgss_build[0] = '\0';
    MemSet(&pgss_hooks, 0, sizeof(pgss_hooks));
    if (previous_startup != NULL)
        previous_startup();
    if (IsUnderPostmaster || !library_image((const void *) planner_hook, "pg_stat_statements.so", &monitor_image))
    {
        elog(DEBUG1, "pg_qi monitor refused: outer planner identity");
        return;
    }
    base = monitor_image.dli_fbase;
    if (!same_image((const void *) post_parse_analyze_hook, base) ||
        !same_image((const void *) ExecutorStart_hook, base) ||
        !same_image((const void *) ExecutorRun_hook, base) ||
        !same_image((const void *) ExecutorFinish_hook, base) ||
        !same_image((const void *) ExecutorEnd_hook, base) ||
        !same_image((const void *) ProcessUtility_hook, base) ||
        !same_image((const void *) shmem_request_hook, base) ||
        !same_image((const void *) shmem_startup_hook, base) ||
        ExplainOneQuery_hook != provider_explain || emit_log_hook != provider_log ||
        !qi_loaded_build_id((const void *) planner_hook, pgss_build))
    {
        elog(DEBUG1, "pg_qi monitor refused: outer hook identity");
        return;
    }

    pgss_hooks = (QiPgssHooks) {
        .planner = planner_hook,
        .parse = post_parse_analyze_hook,
        .start = ExecutorStart_hook,
        .run = ExecutorRun_hook,
        .finish = ExecutorFinish_hook,
        .end = ExecutorEnd_hook,
        .utility = ProcessUtility_hook,
        .explain = ExplainOneQuery_hook,
        .log = emit_log_hook,
        .request = shmem_request_hook,
        .startup = shmem_startup_hook,
    };
    pgss_valid = true;
    elog(DEBUG1, "pg_qi pg_stat_statements hooks verified: provider=%s site=%s monitor=%s",
         provider_build, site_build[0] == '\0' ? "none" : site_build, pgss_build);
}

static bool
hooks_current(void)
{
    return pgss_valid && planner_hook == pgss_hooks.planner &&
        post_parse_analyze_hook == pgss_hooks.parse && ExecutorStart_hook == pgss_hooks.start &&
        ExecutorRun_hook == pgss_hooks.run && ExecutorFinish_hook == pgss_hooks.finish &&
        ExecutorEnd_hook == pgss_hooks.end && ProcessUtility_hook == pgss_hooks.utility &&
        ExplainOneQuery_hook == pgss_hooks.explain && emit_log_hook == pgss_hooks.log &&
        shmem_request_hook == pgss_hooks.request && shmem_startup_hook == pgss_hooks.startup;
}

static bool
setting_is(const char *name, const char *expected)
{
    const char *value = GetConfigOption(name, true, false);

    return value != NULL && strcmp(value, expected) == 0;
}
#endif

void
qi_pgss_init(void)
{
    char *raw = pstrdup(GetConfigOption("shared_preload_libraries", false, false));
    List *libraries = NIL;
    ListCell *cell;

    if (!SplitDirectoriesString(raw, ',', &libraries))
    {
        pfree(raw);
        list_free_deep(libraries);
        return;
    }
    foreach (cell, libraries)
    {
        const char *path = lfirst(cell);
        const char *slash = strrchr(path, '/');
        const char *name = slash == NULL ? path : slash + 1;

        if (strcmp(name, "pg_stat_statements") == 0 || strcmp(name, "pg_stat_statements.so") == 0)
            pgss_requested = true;
    }
#if defined(__linux__) && defined(__ELF__) && !defined(EXEC_BACKEND) && PG_VERSION_NUM == 180007
    if (pgss_requested && (list_length(libraries) == 3 || list_length(libraries) == 4))
    {
        bool has_site = list_length(libraries) == 4;
        const char *site = has_site ? library_name(lsecond(libraries)) : NULL;

        if (strcmp(linitial(libraries), "pg_duckdb") == 0 &&
            strcmp(list_nth(libraries, has_site ? 2 : 1), "pg_qi") == 0 &&
            strcmp(llast(libraries), "pg_stat_statements") == 0 &&
            (!has_site || strcmp(site, "qi_measured_site") == 0 || strcmp(site, "qi_measured_site.so") == 0) &&
            capture_inner_hooks(has_site))
        {
            previous_startup = shmem_startup_hook;
            shmem_startup_hook = capture_pgss_hooks;
        }
    }
#endif
    list_free_deep(libraries);
    pfree(raw);
}

void
qi_pgss_fini(void)
{
#if defined(__linux__) && defined(__ELF__) && !defined(EXEC_BACKEND) && PG_VERSION_NUM == 180007
    if (shmem_startup_hook == capture_pgss_hooks)
        shmem_startup_hook = previous_startup;
#endif
}

QiSelectMonitorProfile
qi_pgss_profile(void)
{
    if (!pgss_requested)
        return QI_MONITOR_NONE;
#if defined(__linux__) && defined(__ELF__) && !defined(EXEC_BACKEND) && PG_VERSION_NUM == 180007
    if (hooks_current() && setting_is("compute_query_id", "on") &&
        setting_is("pg_stat_statements.track_utility", "on") &&
        setting_is("pg_stat_statements.max", "5000") && setting_is("pg_stat_statements.save", "on"))
    {
        bool planning = setting_is("pg_stat_statements.track_planning", "on");

        if (!planning && !setting_is("pg_stat_statements.track_planning", "off"))
            return QI_MONITOR_UNSUPPORTED;
        if (setting_is("pg_stat_statements.track", "top"))
            return planning ? QI_MONITOR_PGSS_TOP_ON : QI_MONITOR_PGSS_TOP_OFF;
        if (setting_is("pg_stat_statements.track", "all"))
            return planning ? QI_MONITOR_PGSS_ALL_ON : QI_MONITOR_PGSS_ALL_OFF;
    }
#endif
    return QI_MONITOR_UNSUPPORTED;
}

bool
qi_pgss_provider_matches(const QiSelectProvider *provider)
{
    if (!pgss_requested)
        return true;
#if defined(__linux__) && defined(__ELF__) && !defined(EXEC_BACKEND) && PG_VERSION_NUM == 180007
    return qi_pgss_verified(qi_pgss_profile()) && provider == reference_provider;
#else
    return false;
#endif
}

bool
qi_pgss_calibration_matches(const QiSelectCalibration *site)
{
    QiSelectMonitorProfile profile = qi_pgss_profile();

    if (profile == QI_MONITOR_NONE)
        return site->monitor_profile == QI_MONITOR_NONE && site->pgss_build == NULL;
#if defined(__linux__) && defined(__ELF__) && !defined(EXEC_BACKEND) && PG_VERSION_NUM == 180007
    return qi_pgss_verified(profile) && site == reference_site && site->monitor_profile == profile &&
        site->pgss_build != NULL && strcmp(site->pgss_build, pgss_build) == 0;
#else
    return false;
#endif
}

bool
qi_pgss_plan_matches(QiSelectMonitorProfile profile, const Query *query, const PlannedStmt *plan)
{
    if (profile != qi_pgss_profile())
        return false;
    if (profile == QI_MONITOR_NONE)
        return true;
    return qi_pgss_verified(profile) && query != NULL && plan != NULL && query->queryId != 0 &&
        query->queryId == plan->queryId;
}

bool
qi_pgss_execution_matches(const QiSelectExecution *execution)
{
    if (!qi_pgss_plan_matches(execution->monitor_profile, execution->query, execution->desc->plannedstmt))
        return false;
    if (execution->monitor_profile == QI_MONITOR_NONE)
        return true;
#if defined(__linux__) && defined(__ELF__) && !defined(EXEC_BACKEND) && PG_VERSION_NUM == 180007
    /* pgss allocates this after our ExecutorStart has returned. Nested top-only work has none. */
    return execution->desc->totaltime != NULL && execution->desc->totaltime->need_timer;
#else
    return false;
#endif
}
