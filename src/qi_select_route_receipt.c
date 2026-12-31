/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#include "postgres.h"

#include "miscadmin.h"
#include "pg_qi/qi_select_route_budget_internal.h"
#include "pg_qi/qi_select_route_receipt_internal.h"
#include "pg_qi/qi_stage_timing.h"
#include "utils/guc.h"

/* The version of the receipt's fields and reason codes. */
#define QI_SELECT_RECEIPT_VERSION 1
static int qi_select_receipt_version = QI_SELECT_RECEIPT_VERSION;
static uint64 qi_select_route_sequence;
static char qi_select_route_receipt[1200] = "none";
static char *qi_select_route_placeholder;

void
qi_select_route_state(const char *state)
{
    strlcpy(qi_select_route_receipt, state, sizeof(qi_select_route_receipt));
}

/* Recording the client's receipt cannot fail. */
void
qi_select_note_failure(bool outermost, int sqlstate, const char *stage, const char *reason,
                       const char *provider)
{
    if (outermost)
    {
        char receipt[256];

        snprintf(receipt, sizeof(receipt), "failed;stage=%s;sqlstate=%s;reason=%s;provider=%s",
                 stage, unpack_sql_state(sqlstate), reason, provider);
        qi_select_route_state(receipt);
    }
}

/* The trace is a log call, which a hook can make fail. */
void
qi_select_trace_failure(bool outermost, int sqlstate, const char *stage, const char *reason,
                        const char *provider, bool committed)
{
    elog(DEBUG1, "pg_qi %sSELECT failed stage=%s sqlstate=%s provider=%s committed=%s reason=%s",
         outermost ? "" : "nested ", stage, unpack_sql_state(sqlstate), provider,
         committed ? "on" : "off", reason);
}

void
qi_select_record_failure(bool outermost, int sqlstate, const char *stage, const char *reason,
                         const char *provider, bool committed)
{
    qi_select_note_failure(outermost, sqlstate, stage, reason, provider);
    qi_select_trace_failure(outermost, sqlstate, stage, reason, provider, committed);
}

const char *
qi_select_site_refusal_name(QiSelectSiteRefusal refusal)
{
    switch (refusal)
    {
        case QI_SELECT_SITE_CAPACITY:
            return "capacity";
        case QI_SELECT_SITE_SCOPE:
            return "site_scope";
        case QI_SELECT_SITE_STORAGE:
            return "site_storage";
    }
    return "site_refusal";
}

const char *
qi_select_refusal_name(QiSelectRefusal refusal)
{
    switch (refusal)
    {
        case QI_SELECT_REFUSAL_CONTEXT: return "context";
        case QI_SELECT_REFUSAL_BINDING: return "binding";
        case QI_SELECT_REFUSAL_TRANSPORT: return "transport";
        case QI_SELECT_REFUSAL_SEMANTICS: return "semantics";
        case QI_SELECT_REFUSAL_PLAN: return "plan";
        case QI_SELECT_REFUSAL_RESOURCE: return "resource";
        case QI_SELECT_REFUSAL_RESOURCE_COMPLETION: return "resource_completion";
        case QI_SELECT_REFUSAL_SOURCE_COMPLETION: return "source_data";
        case QI_SELECT_REFUSAL_TIME: return "provider_budget";
        case QI_SELECT_REFUSAL_TIME_COMPLETION: return "time_completion";
        case QI_SELECT_REFUSAL_NONE: return "provider";
    }
    return "provider_contract";
}

void
qi_select_audit_proposal(QiSelectExecution *execution)
{
    const QiSelectProvider *provider = execution->provider;

    qi_select_budget_record_elapsed(execution);
    elog(DEBUG1, "pg_qi SELECT proposal provider=%s build=%s attestation=%s eligible=%s safe=%s benefit=%d reason=%s"
         " budget_policy=%u budget_ns=" UINT64_FORMAT " reserve_ns=" UINT64_FORMAT
         " attempt_ns=" UINT64_FORMAT " budget_expired=%s",
         provider->name, provider->build, provider->attestation,
         execution->eligible ? "pass" : "unknown", execution->safe ? "pass" : "unknown",
         (int) execution->benefit, execution->reason, QI_SELECT_BUDGET_POLICY_VERSION,
         execution->budget_limit_ns, execution->budget_reserve_ns, execution->budget_elapsed_ns,
         execution->budget_expired ? "on" : "off");
}

static void
qi_select_report(const QiSelectExecution *execution)
{
    const char *engine = execution->receipt.committed ? execution->provider->engine : execution->native_engine;
    const char *provider = execution->provider == NULL ? "none" : execution->provider->name;
    const char *protocol = (execution->request_context & QI_SELECT_BINARY) ?
        ((execution->request_context & QI_SELECT_TEXT) ? "mixed" : "binary") : "text";
    const char *invocation = "other";
    const char *profile = execution->benefit_evidence;
    size_t length;

    switch (execution->invocation)
    {
        case QI_SELECT_INVOKE_SIMPLE: invocation = "simple"; break;
        case QI_SELECT_INVOKE_CUSTOM_BIND: invocation = "custom_bind"; break;
        case QI_SELECT_INVOKE_GENERIC_BIND: invocation = "generic_bind"; break;
        case QI_SELECT_INVOKE_CURSOR: invocation = "cursor"; break;
        case QI_SELECT_INVOKE_SQL_EXECUTE: invocation = "sql_execute"; break;
        case QI_SELECT_INVOKE_SPI: invocation = "spi"; break;
        case QI_SELECT_INVOKE_OTHER: break;
    }

    snprintf(qi_select_route_receipt, sizeof(qi_select_route_receipt),
             "sequence=" UINT64_FORMAT ";engine=%s;eligible=%s;safe=%s;beneficial=%s"
             ";provider_scans=%u;reason=%s;delivery=%s;proposals=%u"
             ";invocation=%s;protocol=%s;provider=%s;plan=" UINT64_FORMAT ";profile=%s",
             ++qi_select_route_sequence, engine,
             execution->eligible ? "pass" : "unknown",
             execution->safe ? "pass" : "unknown",
             execution->benefit == QI_GATE_PASS ? "pass" :
             execution->benefit == QI_GATE_VETO ? "veto" :
             execution->benefit == QI_GATE_UNKNOWN ? "unknown" : "not_evaluated",
             execution->receipt.initialized_scans, execution->reason,
             !execution->receipt.committed ? "native" :
             execution->delivery == QI_SELECT_STREAMING ? "streaming" : "materialized",
             execution->proposals, invocation, protocol, provider, execution->plan_fingerprint,
             profile != NULL && strcspn(profile, ";\r\n") == strlen(profile) ? profile : "none");
    if (qi_stage_current != NULL)
        qi_stage_receipt(execution, qi_select_route_sequence, invocation, protocol);
    if (!execution->workload_measured)
        return;
    strlcat(qi_select_route_receipt, ";workload=", sizeof(qi_select_route_receipt));
    length = strlen(qi_select_route_receipt);
    for (unsigned int i = 0; i < QI_BENEFIT_AXIS_COUNT &&
         length < sizeof(qi_select_route_receipt) - 1; i++)
    {
        snprintf(qi_select_route_receipt + length, sizeof(qi_select_route_receipt) - length,
                 "%s" UINT64_FORMAT, i > 0 ? "," : "", (uint64) execution->workload.axis[i]);
        length = strlen(qi_select_route_receipt);
    }
}

uint64
qi_select_route_receipt_sequence(void)
{
    return qi_select_route_sequence;
}

/*
 * Only a superuser reads the receipt. The utilities that change the session's
 * roles reset it; a role change without one of them, such as SET LOCAL ROLE
 * reverting at transaction end, an aborted SET ROLE or set_config('role'),
 * does not. The role that a SECURITY DEFINER function or a function's SET
 * clause takes on for its duration does not matter, wherever that function
 * runs.
 */
static const char *
qi_select_route_show(void)
{
    if (!superuser())
        return "denied";
    return qi_select_route_receipt;
}

void
qi_select_report_run(QiSelectExecution *execution)
{
    qi_select_report(execution);
    execution->reported = true;
    elog(DEBUG1, "pg_qi SELECT %s", qi_select_route_receipt);
}

void
qi_select_receipt_init(void)
{
    DefineCustomStringVariable("pg_qi.qualified_evidence",
                               "Reports evidence for the last execution-time local SELECT decision.",
                               NULL, &qi_select_route_placeholder, "", PGC_INTERNAL,
                               GUC_NO_SHOW_ALL | GUC_NOT_IN_SAMPLE, NULL, NULL,
                               qi_select_route_show);
    DefineCustomIntVariable("pg_qi.qualified_evidence_version",
                            "Reports the version of the fields and reason codes in pg_qi.qualified_evidence.",
                            NULL, &qi_select_receipt_version, QI_SELECT_RECEIPT_VERSION,
                            QI_SELECT_RECEIPT_VERSION, QI_SELECT_RECEIPT_VERSION, PGC_INTERNAL,
                            GUC_NOT_IN_SAMPLE, NULL, NULL, NULL);
}
