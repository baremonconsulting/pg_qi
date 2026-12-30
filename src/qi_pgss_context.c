/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#include "postgres.h"

#include "fmgr.h"
#include "pg_qi/qi_pgss_context.h"
#include "pg_qi/qi_select_route_budget_internal.h"
#include "utils/guc.h"
#include "utils/varlena.h"

static bool pgss_requested;

#if defined(__linux__) && defined(__ELF__) && !defined(EXEC_BACKEND) && PG_VERSION_NUM == 180007
#include <dlfcn.h>

#include "commands/explain.h"
#include "miscadmin.h"
#include "nodes/queryjumble.h"
#include "parser/analyze.h"
#include "pg_qi/qi_loaded_build_id.h"
#include "storage/ipc.h"
#include "tcop/utility.h"
#include "utils/guc_tables.h"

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

typedef struct QiPgssSettings
{
	const int  *track;
	const int  *max;
	const bool *track_planning;
	const bool *track_utility;
	const bool *save;
	int			top;
	int			all;
} QiPgssSettings;

static QiPgssHooks pgss_hooks;
static QiPgssSettings pgss_settings;
static bool pgss_valid;
static char pgss_build[QI_BUILD_ID_CAPACITY];
static char provider_build[QI_BUILD_ID_CAPACITY];
static char site_build[QI_BUILD_ID_CAPACITY];
static shmem_startup_hook_type previous_startup;
static ExplainOneQuery_hook_type provider_explain;
static emit_log_hook_type provider_log;
static const QiSelectProvider *reference_provider;
static const QiSelectBudgetProvider *reference_budget;
static const void *reference_budget_adopt;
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
	Dl_info		info;

	return symbol !=NULL && dladdr(symbol, &info) != 0 && info.dli_fbase == base;
}

static bool
optional_image(const void *symbol, const void *base)
{
	return symbol == NULL || same_image(symbol, base);
}

static bool
library_image(const void *symbol, const char *name, Dl_info *info)
{
	return symbol !=NULL && dladdr(symbol, info) != 0 && info->dli_fname != NULL &&
				strcmp(library_name(info->dli_fname), name) == 0;
}

static bool
capture_inner_hooks(bool has_site)
{
	Dl_info		provider_image;
	const void *base;
	const QiSelectProvider *provider = *find_rendezvous_variable(QI_SELECT_PROVIDERS_SLOT);
	const QiSelectBudgetProvider *budget;

	/*
	 * The pinned provider also owns ProcessUtility through its DDL
	 * integration.
	 */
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
	budget = qi_select_budget_provider(provider);
	if (budget == NULL || !same_image((const void *) budget->adopt, base))
	{
		elog(DEBUG1, "pg_qi monitor refused: provider budget identity");
		return false;
	}
	if (has_site)
	{
		Dl_info		site_image;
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
	reference_budget = budget;
	reference_budget_adopt = (const void *) budget->adopt;
	provider_explain = ExplainOneQuery_hook;
	provider_log = emit_log_hook;
	return true;
}

/*
 * The exact preloaded monitor owns these typed GUC values. PostgreSQL rejects
 * redefining an already registered non-placeholder GUC, and a forked backend
 * inherits both the module and its variable addresses. Read the actual values
 * on every admission (including SET LOCAL, rollback and SIGHUP), without
 * repeatedly looking up and formatting the same GUC names.
 */
static struct config_generic *
monitor_setting(const char *name, enum config_type type)
{
	struct config_generic *record = find_option(name, false, true, DEBUG5);

	if (record == NULL || record->vartype != type || (record->flags & GUC_CUSTOM_PLACEHOLDER))
		return NULL;
	return record;
}

static const bool *
monitor_bool_setting(const char *name, const void *base)
{
	struct config_bool *record = (struct config_bool *) monitor_setting(name, PGC_BOOL);

	if (record == NULL || record->show_hook != NULL || !same_image(record->variable, base))
		return NULL;
	return record->variable;
}

static bool
capture_monitor_settings(const void *base)
{
	struct config_enum *track = (struct config_enum *) monitor_setting("pg_stat_statements.track", PGC_ENUM);
	struct config_int *max = (struct config_int *) monitor_setting("pg_stat_statements.max", PGC_INT);
	QiPgssSettings settings = {0};

	settings.track_planning = monitor_bool_setting("pg_stat_statements.track_planning", base);
	settings.track_utility = monitor_bool_setting("pg_stat_statements.track_utility", base);
	settings.save = monitor_bool_setting("pg_stat_statements.save", base);
	if (settings.track_planning == NULL || settings.track_utility == NULL || settings.save == NULL ||
		track == NULL || track->show_hook != NULL || !same_image(track->variable, base) ||
		!same_image(track->options, base) ||
		max == NULL || max->show_hook != NULL || !same_image(max->variable, base) ||
		!config_enum_lookup_by_name(track, "top", &settings.top) ||
		!config_enum_lookup_by_name(track, "all", &settings.all) || settings.top == settings.all ||
		strcmp(config_enum_lookup_by_value(track, settings.top), "top") != 0 ||
		strcmp(config_enum_lookup_by_value(track, settings.all), "all") != 0)
		return false;
	settings.track = track->variable;
	settings.max = max->variable;
	pgss_settings = settings;
	return true;
}

static void
capture_pgss_hooks(void)
{
	Dl_info		monitor_image;
	const void *base;

	/* A postmaster restart must never retain an earlier successful snapshot. */
	pgss_valid = false;
	pgss_build[0] = '\0';
	MemSet(&pgss_hooks, 0, sizeof(pgss_hooks));
	MemSet(&pgss_settings, 0, sizeof(pgss_settings));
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

	if (!capture_monitor_settings(base))
	{
		elog(DEBUG1, "pg_qi monitor refused: monitor GUC identity");
		return;
	}

	pgss_hooks = (QiPgssHooks)
	{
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
#endif

void
qi_pgss_init(void)
{
	char	   *raw = pstrdup(GetConfigOption("shared_preload_libraries", false, false));
	List	   *libraries = NIL;
	ListCell   *cell;

	if (!SplitDirectoriesString(raw, ',', &libraries))
	{
		pfree(raw);
		list_free_deep(libraries);
		return;
	}
	foreach(cell, libraries)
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
		bool		has_site = list_length(libraries) == 4;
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
	if (hooks_current() && compute_query_id == COMPUTE_QUERY_ID_ON &&
		*pgss_settings.track_utility && *pgss_settings.max == 5000 && *pgss_settings.save)
	{
		bool		planning = *pgss_settings.track_planning;
		int			track = *pgss_settings.track;

		if (track == pgss_settings.top)
			return planning ? QI_MONITOR_PGSS_TOP_ON : QI_MONITOR_PGSS_TOP_OFF;
		if (track == pgss_settings.all)
			return planning ? QI_MONITOR_PGSS_ALL_ON : QI_MONITOR_PGSS_ALL_OFF;
	}
#endif
	return QI_MONITOR_UNSUPPORTED;
}

bool
qi_pgss_provider_matches(const QiSelectProvider *provider)
{
#if defined(__linux__) && defined(__ELF__) && !defined(EXEC_BACKEND) && PG_VERSION_NUM == 180007
	const QiSelectBudgetProvider *budget;
#endif

	if (!pgss_requested)
		return true;
#if defined(__linux__) && defined(__ELF__) && !defined(EXEC_BACKEND) && PG_VERSION_NUM == 180007
	budget = qi_select_budget_registration(provider);

	return qi_pgss_verified(qi_pgss_profile()) && provider == reference_provider &&
		budget != NULL && budget == reference_budget &&
		(const void *) budget->adopt == reference_budget_adopt;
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

	/*
	 * pgss allocates this after our ExecutorStart has returned. Nested
	 * top-only work has none.
	 */
	return execution->desc->totaltime != NULL && execution->desc->totaltime->need_timer;
#else
	return false;
#endif
}
