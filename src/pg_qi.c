/*
 * Copyright 2026 Baremon s.r.o.
 *
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#include "postgres.h"

#include <limits.h>

#include "executor/executor.h"
#include "fmgr.h"
#include "miscadmin.h"
#include "pg_qi/planner_compat.h"
#include "pg_qi/qi_benefit.h"
#include "pg_qi/qi_context.h"
#include "pg_qi/qi_count_certificate.h"
#include "pg_qi/qi_decision.h"
#include "pg_qi/qi_decision_v2.h"
#include "pg_qi/qi_delegation.h"
#include "pg_qi/qi_detector.h"
#include "pg_qi/qi_lifecycle.h"
#include "pg_qi/qi_plan_features.h"
#include "pg_qi/qi_profile.h"
#include "pg_qi/qi_select_route.h"
#include "pg_qi/qi_stage_timing.h"
#include "pg_qi/qi_shadow_p0.h"
#include "pg_qi/qi_semantic.h"
#include "pg_qi/qi_snapshot.h"
#include "pg_qi/qi_stats_confidence.h"
#if PG_QI_TESTING
#include "pg_qi/qi_classify.h"
#include "pg_qi/qi_diag.h"
#include "pg_qi/qi_reenter.h"
#else
#include "pg_qi/qi_pgss_context.h"
#endif
#include "portability/instr_time.h"
#include "storage/ipc.h"
#include "tcop/tcopprot.h"
#include "utils/builtins.h"
#include "utils/guc.h"
#include "utils/plancache.h"
#include "utils/timestamp.h"

PG_MODULE_MAGIC;

#define PG_QI_VERSION "0.0.1"

static bool pg_qi_enabled = true;
static bool pg_qi_preloaded = false;
static int pg_qi_routing_mode = QI_ROUTING_OFF;
#if PG_QI_TESTING
static bool pg_qi_last_plan_has_duckdb_scan = false;
static bool pg_qi_previous_hook_present = false;
static bool pg_qi_final_report_registered = false;
static int pg_qi_benchmark_mode = QI_BENCH_NORMAL;
static bool pg_qi_benchmark_collect = true;
#endif
static qi_planner_fn_type previous_planner_hook = NULL;
#if !PG_QI_TESTING
static int pg_qi_shadow_planner_depth = 0;
static int pg_qi_qualified_plan_id = 0;
#endif

static const struct config_enum_entry pg_qi_routing_mode_options[] = {
    {"off", QI_ROUTING_OFF, false},
    {"shadow", QI_ROUTING_SHADOW, false},
    {"qualified", QI_ROUTING_QUALIFIED, false},
    {NULL, 0, false}
};

static void
pg_qi_check_startup_routing_mode(void)
{
    const struct config_enum_entry *option;
    const char *configured;

    if (!process_shared_preload_libraries_in_progress)
        return;
    configured = GetConfigOption("pg_qi.routing_mode", true, false);
    if (configured == NULL)
        return;

    for (option = pg_qi_routing_mode_options; option->name != NULL; option++)
    {
        if (pg_strcasecmp(configured, option->name) == 0)
            return;
    }

    /* Reject the preload-time placeholder before PostgreSQL replaces it. */
    ereport(FATAL,
            (errcode(ERRCODE_INVALID_PARAMETER_VALUE),
             errmsg("invalid value for parameter \"pg_qi.routing_mode\": \"%s\"", configured),
             errhint("Set pg_qi.routing_mode to off, shadow, or qualified before restarting PostgreSQL.")));
}

#if PG_QI_TESTING
static const struct config_enum_entry pg_qi_benchmark_options[] = {
    {"normal", QI_BENCH_NORMAL, false},
    {"bypass", QI_BENCH_BYPASS, false},
    {"frame_only", QI_BENCH_FRAME_ONLY, false},
    {"shadow_save", QI_BENCH_SHADOW_SAVE, false},
    {"delegate", QI_BENCH_DELEGATE, false},
    {NULL, 0, false}
};
#endif

static inline PlannedStmt *
pg_qi_call_downstream(Query *parse, const char *query_string,
                      int cursor_options, ParamListInfo bound_params
#if QI_HAVE_PLANNER_ES
                      , ExplainState *es
#endif
                      )
{
    if (previous_planner_hook != NULL)
        return QI_CALL_PLANNER(previous_planner_hook, parse, query_string,
                               cursor_options, bound_params,
                               QI_CURRENT_EXPLAIN_STATE);
    return QI_CALL_PLANNER(standard_planner, parse, query_string,
                           cursor_options, bound_params,
                           QI_CURRENT_EXPLAIN_STATE);
}

#if !PG_QI_TESTING
bool
qi_select_route_enabled(void)
{
    return pg_qi_enabled && pg_qi_routing_mode == QI_ROUTING_QUALIFIED;
}

static void
qi_assign_routing_mode(int mode, void *extra)
{
    if (IsUnderPostmaster && mode == QI_ROUTING_QUALIFIED && pg_qi_routing_mode != mode)
        ResetPlanCache();
}

static void
qi_assign_enabled(bool enabled, void *extra)
{
    if (IsUnderPostmaster && enabled && !pg_qi_enabled && pg_qi_routing_mode == QI_ROUTING_QUALIFIED)
        ResetPlanCache();
}

QI_PLANNER_PROTO(pg_qi_planner);

QI_PLANNER_PROTO(pg_qi_plan_qualified)
{
    List *candidate = NIL;
    PlannedStmt *plan;
    QiSelectMonitorProfile monitor = qi_pgss_profile();
    bool monitored = qi_pgss_verified(monitor);
    uint64 query_id = monitored ? (uint64) parse->queryId : 0;

    if (pg_qi_enabled && monitor != QI_MONITOR_UNSUPPORTED &&
        (planner_hook == pg_qi_planner || monitored) &&
        !qi_select_route_inside_engine())
    {
        bool client_carrier = pg_qi_shadow_planner_depth == 1 &&
            qi_context_carrier_allowed(query_string);
        bool nested_carrier = !client_carrier &&
            qi_context_nested_carrier_allowed(query_string);

        if (client_carrier || nested_carrier)
            candidate = qi_select_route_capture(parse, bound_params != NULL,
                                                nested_carrier);
    }

    plan = QI_CALL_PLANNER(pg_qi_call_downstream, parse, query_string,
                           cursor_options, bound_params, QI_CURRENT_EXPLAIN_STATE);

    /* A plan owned by another engine keeps no qualified carrier. */
    if (candidate != NIL && plan != NULL && qi_select_route_planned_engine(plan) == NULL &&
        (!monitored || (query_id != 0 && (uint64) parse->queryId == query_id &&
                       (uint64) plan->queryId == query_id)))
        qi_select_route_attach(candidate, plan);

    /* A completed client plan is distinct from a portal execution receipt. */
    if (pg_qi_qualified_plan_id < INT_MAX &&
        (qi_context_proven_for_routing(planner_hook == pg_qi_planner,
                                       pg_qi_shadow_planner_depth, query_string) ||
         (monitored && qi_pgss_profile() == monitor &&
          qi_context_client_plan(pg_qi_shadow_planner_depth, query_string))))
        pg_qi_qualified_plan_id++;
    return plan;
}

QI_PLANNER_PROTO(pg_qi_plan_observer)
{
    QiRoutingMode mode = (QiRoutingMode) pg_qi_routing_mode;
    bool enabled = pg_qi_enabled;
    bool context_proven = qi_context_proven_for_routing(
        planner_hook == pg_qi_planner, pg_qi_shadow_planner_depth, query_string);
    QiShadowContext context = QI_SHADOW_CONTEXT_UNPROVED_OUTERMOST;
    QiForceOrigin force_origin = qi_current_force_origin();
    QiShadowClassifierStatus classifier = QI_SHADOW_CLASSIFIER_NOT_EVALUATED;
    QiShadowReason reason;
    QiShadowEngine engine = QI_SHADOW_ENGINE_UNKNOWN;
    QiVerification verification = QI_VERIFICATION_UNVERIFIED;
    QiShadowObservation observation = QI_SHADOW_OBSERVATION_NO_AUTHORITATIVE_MATCH;
    QiV2SnapshotToken token = {0};
    QiV2SnapshotCandidate candidate;
    QiShadowP0Facts p0 = {0};
    QiSemanticFacts semantic = {0};
    QiNativePlanFeatures features = qi_plan_features_unknown(QI_PLAN_FEATURE_NOT_OBSERVED);
    QiStatsConfidence stats = qi_stats_confidence_unknown(QI_STATS_NOT_OBSERVED);
    QiProfileEvidence profile = qi_profile_not_observed();
    QiProfileModel profile_model = {0};
    QiBenefitResult benefit = {
        .state = QI_BENEFIT_NOT_EVALUATED,
        .reason = QI_BENEFIT_NOT_OBSERVED
    };
    QiSpillEvidence spill = {0};
    QiSelectEvidence select = {0};
    bool observe_p0 = false;
    bool inspect_spill = false;
    PlannedStmt *plan;

    if (pg_qi_shadow_planner_depth > 1)
        context = QI_SHADOW_CONTEXT_NESTED;
    else if (context_proven)
        context = QI_SHADOW_CONTEXT_PROVEN_CLIENT;
    if (context_proven)
        token = qi_snapshot_begin();

    if (!enabled)
        reason = QI_SHADOW_CONTROL_DISABLED;
    else if (context == QI_SHADOW_CONTEXT_NESTED)
        reason = QI_SHADOW_CONTEXT_NESTED_REASON;
    else if (force_origin != QI_FORCE_OFF)
        reason = QI_SHADOW_FORCE_EXTERNAL;
    else if (!context_proven)
        reason = QI_SHADOW_CONTEXT_UNPROVED_REASON;
    else if (mode == QI_ROUTING_OFF)
        reason = QI_SHADOW_CONTROL_DISABLED;
    else
    {
        p0 = qi_shadow_p0_observe_query(parse);
        semantic = qi_semantic_observe_query(parse, &p0);
        observe_p0 = true;
        inspect_spill = qi_spill_query_requested(parse);

        select = qi_select_preflight(parse, bound_params);
        if (select.preflight == QI_SELECT_PREFLIGHT_PASSED)
        {
            classifier = QI_SHADOW_CLASSIFIER_CANDIDATE;
            reason = QI_SHADOW_DECISION_ONLY;
        }
        else
        {
            classifier = QI_SHADOW_CLASSIFIER_REJECTED;
            reason = QI_SHADOW_CLASSIFIER_REJECTED_REASON;
        }
    }

    plan = QI_CALL_PLANNER(pg_qi_call_downstream, parse, query_string,
                           cursor_options, bound_params, QI_CURRENT_EXPLAIN_STATE);

    if (qi_plan_has_duckdb_scan(plan))
    {
        engine = QI_SHADOW_ENGINE_DUCKDB;
        observation = QI_SHADOW_OBSERVATION_DUCKDB_SCAN_AT_DOWNSTREAM_BOUNDARY;
        if (context_proven && planner_hook == pg_qi_planner)
            verification = QI_VERIFICATION_VERIFIED;
    }
    if (observe_p0)
    {
        features = qi_plan_features_observe(plan, &p0);
        stats = qi_stats_confidence_observe(&features);
        profile = qi_profile_observe_model(GetCurrentTimestamp(), &profile_model);
        benefit = qi_benefit_observe(&features, &stats, &profile, &profile_model);
        if (inspect_spill)
        {
            spill = qi_spill_observe(plan);
            benefit = qi_benefit_apply_spill(benefit, spill);
        }
    }
    if (select.preflight != QI_SELECT_NOT_OBSERVED)
        qi_select_observe_plan(&select, plan, engine);

    /* Nested planner and executor work cannot replace the outer observation. */
    if (pg_qi_shadow_planner_depth == 1 && !qi_context_inside_executor())
    {
        if (observe_p0)
            qi_shadow_p0_publish_facts(p0);
        else
            qi_shadow_p0_reset_facts();
        qi_shadow_publish(context, force_origin, classifier, reason, engine,
                          verification, observation);
    }
    if (context_proven &&
        qi_context_proven_for_routing(planner_hook == pg_qi_planner,
                                      pg_qi_shadow_planner_depth, query_string) &&
        qi_snapshot_prepare(&candidate, token, mode, enabled, context,
                            force_origin, engine, verification, observation,
                            semantic, features, stats, profile, benefit, spill,
                            observe_p0 ? &p0 : NULL,
                            select.preflight != QI_SELECT_NOT_OBSERVED ? &select : NULL))
        (void) qi_lifecycle_arm(plan, &candidate);
    return plan;
}
#endif

void _PG_init(void);
void _PG_fini(void);

PG_FUNCTION_INFO_V1(pg_qi_version);
PG_FUNCTION_INFO_V1(pg_qi_is_preloaded);
#if PG_QI_TESTING
PG_FUNCTION_INFO_V1(qi_test_force_meta);
PG_FUNCTION_INFO_V1(qi_test_force_save_roundtrip);
PG_FUNCTION_INFO_V1(qi_test_detector_contract);
PG_FUNCTION_INFO_V1(qi_test_frame_contract);
PG_FUNCTION_INFO_V1(qi_test_frame_state);
PG_FUNCTION_INFO_V1(qi_spike_arm_next);
PG_FUNCTION_INFO_V1(qi_spike_disarm);
PG_FUNCTION_INFO_V1(qi_spike_reset_token);
PG_FUNCTION_INFO_V1(qi_test_token_state);
PG_FUNCTION_INFO_V1(qi_spike_reset_state);
PG_FUNCTION_INFO_V1(qi_spike_state);
PG_FUNCTION_INFO_V1(qi_spike_observer);
PG_FUNCTION_INFO_V1(qi_test_active_control_guard);
PG_FUNCTION_INFO_V1(qi_test_classifier_contract);
PG_FUNCTION_INFO_V1(qi_test_decision_v2_contract);
PG_FUNCTION_INFO_V1(qi_test_plan_features_contract);
PG_FUNCTION_INFO_V1(qi_test_stats_confidence_contract);
PG_FUNCTION_INFO_V1(qi_test_profile_contract);
PG_FUNCTION_INFO_V1(qi_test_profile_parse);
PG_FUNCTION_INFO_V1(qi_test_benefit_contract);
PG_FUNCTION_INFO_V1(qi_test_lifecycle_contract);
PG_FUNCTION_INFO_V1(qi_test_lifecycle_fingerprint_permille);
PG_FUNCTION_INFO_V1(qi_test_shadow_p0_observer_contract);
PG_FUNCTION_INFO_V1(qi_test_semantic_contract);
PG_FUNCTION_INFO_V1(qi_test_semantic_probe);
PG_FUNCTION_INFO_V1(qi_test_v2_snapshot_contract);
#endif

QI_PLANNER_PROTO(pg_qi_planner)
{
#if PG_QI_TESTING
    PlannedStmt *volatile planned_stmt = NULL;
    QiDelegationFrame *volatile frame = NULL;
    volatile uint64 frame_id = 0;
    int save_nestlevel;
    bool delegation_requested;
    uint64 generation = 0;
#if PG_QI_TESTING
    instr_time started_at;
    instr_time finished_at;
    QiClassifyResult classification = qi_classify_query(parse);
    bool publish_last_plan = !qi_context_inside_executor();
    bool has_duckdb_scan;

    INSTR_TIME_SET_CURRENT(started_at);

    if (!pg_qi_final_report_registered && MyBackendType == B_BACKEND)
    {
        before_shmem_exit(qi_backend_final_report, (Datum) 0);
        pg_qi_final_report_registered = true;
    }

    if (!pg_qi_benchmark_collect)
        return pg_qi_call_downstream(parse, query_string, cursor_options,
                                     bound_params
#if QI_HAVE_PLANNER_ES
                                     , es
#endif
                                     );
#endif

    if (!pg_qi_enabled)
    {
        planned_stmt = pg_qi_call_downstream(parse, query_string,
                                              cursor_options, bound_params
#if QI_HAVE_PLANNER_ES
                                              , es
#endif
                                              );
        goto done;
    }

#if PG_QI_TESTING
    if (pg_qi_benchmark_mode == QI_BENCH_BYPASS)
    {
        planned_stmt = pg_qi_call_downstream(parse, query_string,
                                              cursor_options, bound_params
#if QI_HAVE_PLANNER_ES
                                              , es
#endif
                                              );
        goto done;
    }
#endif

    /* Token consumption must precede every operation that can throw. */
    delegation_requested = false;
#if PG_QI_TESTING
    delegation_requested = pg_qi_benchmark_mode == QI_BENCH_DELEGATE;
    if (!delegation_requested)
        delegation_requested = qi_token_consume_top_level(&generation);
    qi_failpoint_hit(QI_FAILPOINT_BEFORE_PUSH);
#endif
    save_nestlevel = NewGUCNestLevel();
    frame = qi_frame_push(save_nestlevel, qi_current_force_origin(),
                          delegation_requested,
#if PG_QI_TESTING
                          qi_reenter_is_active(),
#else
                          false,
#endif
                          generation);
    frame_id = frame->frame_id;

    PG_TRY();
    {
#if PG_QI_TESTING
        qi_failpoint_hit(QI_FAILPOINT_INSIDE_TRY_BEFORE_POLICY);
        if (pg_qi_benchmark_mode == QI_BENCH_SHADOW_SAVE)
            qi_set_force_execution(false);
        else if (pg_qi_benchmark_mode != QI_BENCH_FRAME_ONLY &&
                 frame->guc_changed)
            qi_set_force_execution(frame->effective_origin != QI_FORCE_OFF);
        qi_failpoint_hit(QI_FAILPOINT_INSIDE_TRY_AFTER_POLICY);

        if (qi_reenter_is_active())
            qi_failpoint_hit(QI_FAILPOINT_INNER_PLANNER);
        if (qi_reenter_inner_error_enabled())
            ereport(ERROR,
                    (errmsg("pg_qi synthetic inner planner error")));

        qi_maybe_reenter(parse, query_string, cursor_options, bound_params,
                         QI_CURRENT_EXPLAIN_STATE, delegation_requested);
        qi_failpoint_hit(QI_FAILPOINT_INSIDE_TRY_BEFORE_DOWNSTREAM);
#else
        if (frame->guc_changed)
            qi_set_force_execution(frame->effective_origin != QI_FORCE_OFF);
#endif

        planned_stmt = pg_qi_call_downstream(parse, query_string,
                                              cursor_options, bound_params
#if QI_HAVE_PLANNER_ES
                                              , es
#endif
                                              );

#if PG_QI_TESTING
        /* pg_duckdb can plan a PostgreSQL scan during execution. */
        has_duckdb_scan = qi_plan_has_duckdb_scan((PlannedStmt *) planned_stmt);
        if (publish_last_plan)
            pg_qi_last_plan_has_duckdb_scan = has_duckdb_scan;
        qi_record_completed_plan(has_duckdb_scan);
#endif
    }
    PG_CATCH();
    {
        (void) qi_frame_unwind_on_error(frame_id);
        PG_RE_THROW();
    }
    PG_END_TRY();

    AtEOXact_GUC(true, save_nestlevel);
    (void) qi_frame_pop(frame_id);
done:
#if PG_QI_TESTING
    if (publish_last_plan)
        qi_classify_record_test_result(classification);
    INSTR_TIME_SET_CURRENT(finished_at);
    INSTR_TIME_SUBTRACT(finished_at, started_at);
    qi_record_planner_timing((uint64) INSTR_TIME_GET_MICROSEC(finished_at));
#endif
    return (PlannedStmt *) planned_stmt;
#else
    PlannedStmt *volatile planned_stmt = NULL;
    uint64 stage_started = 0;
    uint64 stage_generation = 0;
    Oid stage_role = InvalidOid;
    Oid stage_session_role = InvalidOid;

    if (qi_stage_measure && parse->commandType == CMD_SELECT &&
        pg_qi_shadow_planner_depth == 0 && qi_context_carrier_allowed(query_string))
    {
        qi_stage_clear();
        stage_started = qi_stage_clock_ns();
        stage_generation = qi_stage_generation_id();
        stage_role = GetUserId();
        stage_session_role = GetSessionUserId();
    }

    pg_qi_shadow_planner_depth++;
    PG_TRY();
    {
        qi_planner_fn_type plan = pg_qi_routing_mode == QI_ROUTING_QUALIFIED
            ? pg_qi_plan_qualified : pg_qi_plan_observer;

        planned_stmt = QI_CALL_PLANNER(plan, parse, query_string, cursor_options,
                                       bound_params, QI_CURRENT_EXPLAIN_STATE);
    }
    PG_FINALLY();
    {
        pg_qi_shadow_planner_depth--;
    }
    PG_END_TRY();
    if (stage_started != 0 && planned_stmt != NULL && qi_stage_measure &&
        stage_generation == qi_stage_generation_id() && stage_role == GetUserId() &&
        stage_session_role == GetSessionUserId())
        qi_stage_note_plan((PlannedStmt *) planned_stmt, stage_started,
                           query_string == debug_query_string);
    return (PlannedStmt *) planned_stmt;
#endif
}

void
_PG_init(void)
{
    pg_qi_check_startup_routing_mode();
    DefineCustomBoolVariable("pg_qi.enabled",
                             "Enables pg_qi policy evaluation in this backend.",
                             "Provider selection requires qualified routing.",
                             &pg_qi_enabled,
                             true,
                             PGC_SUSET,
                             0,
                             NULL,
#if !PG_QI_TESTING
                             qi_assign_enabled,
#else
                             NULL,
#endif
                             NULL);

    DefineCustomEnumVariable("pg_qi.routing_mode",
                             "Selects the pg_qi routing policy.",
                             "The qualified mode uses an eligible and safe plan with verified cost and capacity evidence.",
                             &pg_qi_routing_mode,
                             QI_ROUTING_OFF,
                             pg_qi_routing_mode_options,
                             PGC_SUSET,
                             0,
                             NULL,
#if !PG_QI_TESTING
                             qi_assign_routing_mode,
#else
                             NULL,
#endif
                             NULL);

    qi_shadow_init_gucs();
    qi_shadow_p0_init_gucs();
    qi_profile_init_gucs();
    qi_spill_init_gucs();
    qi_count_certificate_init();
    qi_snapshot_init_guc();

#if !PG_QI_TESTING
    qi_stage_init();
    DefineCustomIntVariable("pg_qi.qualified_plan_id",
                            "Reports completed client plans in qualified mode for this backend.",
                            NULL, &pg_qi_qualified_plan_id, 0, 0, INT_MAX, PGC_INTERNAL,
                            GUC_NO_SHOW_ALL | GUC_NOT_IN_SAMPLE, NULL, NULL, NULL);
#else
    DefineCustomBoolVariable("pg_qi.spike_last_plan_has_duckdb_scan",
                             "Reports whether the last completed plan contained DuckDBScan.",
                             NULL,
                             &pg_qi_last_plan_has_duckdb_scan,
                             false,
                             PGC_INTERNAL,
                             0,
                             NULL,
                             NULL,
                             NULL);
    DefineCustomBoolVariable("pg_qi.spike_previous_planner_hook_present",
                             NULL, NULL,
                             &pg_qi_previous_hook_present,
                             false, PGC_INTERNAL, 0,
                             NULL, NULL, NULL);
    DefineCustomEnumVariable("pg_qi.spike_benchmark_mode",
                             "Selects the Spike 1 benchmark layer.",
                             "Test-only; normal is required outside WP11.",
                             &pg_qi_benchmark_mode, QI_BENCH_NORMAL,
                             pg_qi_benchmark_options, PGC_USERSET, 0,
                             NULL, NULL, NULL);
    DefineCustomBoolVariable("pg_qi.spike_benchmark_collect",
                             "Collects WP11 planner timing and counters.",
                             "Disable only for benchmark metadata queries.",
                             &pg_qi_benchmark_collect, true,
                             PGC_USERSET, 0, NULL, NULL, NULL);

    qi_init_frame_diagnostics();
    qi_classify_init_test_gucs();
    qi_reenter_init_gucs();
    qi_diag_init_gucs();
#endif

    MarkGUCPrefixReserved("pg_qi");

    /*
     * SQL-callable functions remain available when the library is loaded by
     * CREATE EXTENSION. The planner hook is installed only during server
     * preload, which is the required deployment mode for pg_qi.
     */
    if (!process_shared_preload_libraries_in_progress)
        return;

#if PG_QI_TESTING
    qi_preflight_force_execution();
#else
    qi_select_route_init(planner_hook);
    qi_pgss_init();
#endif
    pg_qi_preloaded = true;
    previous_planner_hook = planner_hook;
#if PG_QI_TESTING
    pg_qi_previous_hook_present = previous_planner_hook != NULL;
#endif
    planner_hook = pg_qi_planner;
    qi_context_init_hooks();
}

void
_PG_fini(void)
{
    qi_context_fini_hooks();
#if !PG_QI_TESTING
    qi_pgss_fini();
#endif
    if (planner_hook == pg_qi_planner)
        planner_hook = previous_planner_hook;
}

Datum
pg_qi_version(PG_FUNCTION_ARGS)
{
    PG_RETURN_TEXT_P(cstring_to_text(PG_QI_VERSION));
}

Datum
pg_qi_is_preloaded(PG_FUNCTION_ARGS)
{
    PG_RETURN_BOOL(pg_qi_preloaded);
}
