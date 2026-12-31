/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#include "postgres.h"

#include "access/htup_details.h"
#include "access/xact.h"
#include "catalog/pg_aggregate.h"
#include "catalog/pg_class.h"
#include "catalog/pg_proc.h"
#include "executor/executor.h"
#include "fmgr.h"
#include "miscadmin.h"
#include "nodes/extensible.h"
#include "nodes/nodeFuncs.h"
#include "nodes/value.h"
#include "optimizer/optimizer.h"
#include "pg_qi/qi_pgss_context.h"
#include "pg_qi/qi_select_route_budget_internal.h"
#include "pg_qi/qi_select_route_decision_internal.h"
#include "pg_qi/qi_stage_timing.h"
#include "pg_qi/qi_select_route_feedback_internal.h"
#include "pg_qi/qi_select_route_provider_internal.h"
#include "pg_qi/qi_select_route_receipt_internal.h"
#include "pg_qi/qi_select_route_site_internal.h"
#include "utils/lsyscache.h"
#include "utils/memutils.h"
#include "utils/resowner.h"
#include "utils/snapmgr.h"
#include "utils/syscache.h"
#include "utils/typcache.h"

bool
qi_select_same_snapshot(const QiSelectRequest *request)
{
    return request->snapshot != NULL && ActiveSnapshotSet() &&
        request->snapshot == GetActiveSnapshot() && IsMVCCSnapshot(request->snapshot) &&
        request->snapshot_command_id == request->snapshot->curcid &&
        request->command_id == GetCurrentCommandId(false) &&
        request->role == GetUserId() && request->session_role == GetSessionUserId() &&
        request->database == MyDatabaseId && request->isolation_level == XactIsoLevel;
}

static bool
qi_select_within_grant(const QiSelectResources *use, const QiSelectResources *grant)
{
    return use->memory_bytes > 0 &&
        use->memory_bytes <= grant->memory_bytes &&
        use->spill_bytes <= grant->spill_bytes &&
        use->result_bytes <= grant->result_bytes &&
        use->workers <= grant->workers;
}

static bool
qi_select_descriptor_matches(const QiSelectCandidate *candidate, TupleDesc descriptor)
{
    int column;

    if (candidate->column_count != descriptor->natts ||
        (candidate->column_count != 0 && candidate->columns == NULL))
        return false;
    for (column = 0; column < descriptor->natts; column++)
    {
        const QiSelectColumn *expected = &candidate->columns[column];
        const FormData_pg_attribute *attribute = TupleDescAttr(descriptor, column);

        if (expected->type != attribute->atttypid || expected->typmod != attribute->atttypmod ||
            expected->collation != attribute->attcollation)
            return false;
    }
    return true;
}

static uint32
qi_select_required_context(const QiSelectRequest *request)
{
    uint32 context = request->context;

    if (context & (QI_SELECT_SCROLL | QI_SELECT_HOLD))
        context |= QI_SELECT_PARTIAL;
    /* A named portal can be read by both FETCH and Execute. */
    if (request->formats_can_change && (context & QI_SELECT_PARTIAL))
        context |= QI_SELECT_TEXT | QI_SELECT_BINARY;
    /*
     * An executor that can run again can do so in another context: a portal
     * that the client or nested code reads through FETCH or Execute, or an
     * executor outside a portal, such as the query of a value-per-call SQL
     * function that each later FETCH of an outer cursor resumes, after BEGIN,
     * SET TRANSACTION READ ONLY, SAVEPOINT or SET ROLE. PostgreSQL cannot take
     * over once rows have been sent, so the provider must be able to resume
     * in each of them. These are the executions that the vote marks resumable.
     */
    if ((context & QI_SELECT_PARTIAL) || !(context & QI_SELECT_PORTAL))
        context |= QI_SELECT_TOP_LEVEL | QI_SELECT_NESTED | QI_SELECT_UTILITY | QI_SELECT_TRANSACTION |
            QI_SELECT_READ_ONLY | QI_SELECT_SUBTRANSACTION | QI_SELECT_ROLE_CHANGED;
    return context;
}

static bool
qi_select_plan_matches(const QiSelectCandidate *candidate)
{
    const QiSelectPlanEvidence *evidence = candidate->plan_evidence;
    unsigned int i;

    if (evidence == NULL || evidence->version != QI_SELECT_PLAN_EVIDENCE_VERSION ||
        evidence->plan_token != candidate->plan_token || evidence->structure == 0 || evidence->execution_class == 0 ||
        !qi_select_build_named(evidence->provider_build) || !qi_select_build_named(evidence->attestation) ||
        strcmp(evidence->provider_build, candidate->provider->build) != 0 ||
        strcmp(evidence->attestation, candidate->provider->attestation) != 0 ||
        evidence->node_count == 0 || evidence->node_count != candidate->measurements.operators ||
        evidence->nodes == NULL || evidence->nodes[0].subtree_end != evidence->node_count ||
        evidence->source_count != candidate->planned_scans ||
        (evidence->source_count != 0 && evidence->sources == NULL))
        return false;

    for (i = 0; i < evidence->node_count; i++)
    {
        const QiSelectPlanNode *node = &evidence->nodes[i];
        unsigned int child = i + 1;
        unsigned int j;

        if (node->capability == 0 || node->subtree_end <= i || node->subtree_end > evidence->node_count ||
            (i == 0 ? node->parent != QI_SELECT_PLAN_NO_PARENT : node->parent >= i))
            return false;
        for (j = 0; j < node->child_count; j++)
        {
            unsigned int after;

            if (child >= node->subtree_end || evidence->nodes[child].parent != i)
                return false;
            after = evidence->nodes[child].subtree_end;
            if (after <= child || after > node->subtree_end)
                return false;
            child = after;
        }
        if (child != node->subtree_end)
            return false;
    }
    for (i = 0; i < evidence->source_count; i++)
    {
        const QiSelectSourceEvidence *source = &evidence->sources[i];

        if (source->source_token == NULL || source->node >= evidence->node_count ||
            (i != 0 && source->node < evidence->sources[i - 1].node) ||
            (OidIsValid(source->postgres_relation) ?
             source->snapshot != candidate->request->snapshot : source->transport_count != 0))
            return false;
    }
    return true;
}

static bool
qi_select_bound_parameter_matches(const QiSelectRequest *request, const QiSelectTransportRecord *record)
{
    const ParamListInfoData *parameters = request->executor->params;
    const ParamExternData *parameter;

    if (record->external_parameter == 0)
        return true;
    if (parameters == NULL || parameters->numParams <= 0 ||
        record->external_parameter > (unsigned int) parameters->numParams)
        return false;
    /* A provider that supports lazy evaluation attests its resolved datum. */
    if (parameters->paramFetch != NULL)
        return true;
    parameter = &parameters->params[record->external_parameter - 1];
    return parameter->ptype == record->postgres.type && parameter->isnull == record->value_is_null;
}

static bool
qi_select_transport_covers_parameters(const QiSelectTransportManifest *manifest, const List *parameters)
{
    ListCell *cell;

    foreach(cell, parameters)
    {
        const Param *parameter = lfirst_node(Param, cell);
        unsigned int i;

        for (i = 0; i < manifest->value_count; i++)
        {
            const QiSelectTransportRecord *record = &manifest->records[i];

            if (record->external_parameter == (unsigned int) parameter->paramid &&
                record->postgres.type == parameter->paramtype &&
                record->postgres.typmod == parameter->paramtypmod &&
                record->postgres.collation == parameter->paramcollid)
                break;
        }
        if (i == manifest->value_count)
            return false;
    }
    return true;
}

static bool
qi_select_transport_matches(const QiSelectCandidate *candidate, const List *parameters)
{
    const QiSelectTransportManifest *manifest = candidate->transport;
    const QiSelectPlanEvidence *plan = candidate->plan_evidence;
    unsigned int source_begin;
    unsigned int result_begin;
    unsigned int i;
    uint32 contexts = qi_select_required_context(candidate->request);

    if (manifest == NULL || manifest->version != QI_SELECT_TRANSPORT_VERSION ||
        manifest->plan_token != candidate->plan_token ||
        !qi_select_build_named(manifest->provider_build) ||
        !qi_select_build_named(manifest->attestation) ||
        strcmp(manifest->provider_build, candidate->provider->build) != 0 ||
        strcmp(manifest->attestation, candidate->provider->attestation) != 0 ||
        (manifest->record_count > 0 && manifest->records == NULL) ||
        manifest->value_count > manifest->record_count ||
        manifest->source_count > manifest->record_count - manifest->value_count)
        return false;

    source_begin = manifest->value_count;
    result_begin = source_begin + manifest->source_count;
    if (manifest->record_count - result_begin != candidate->column_count)
        return false;
    i = source_begin;
    for (unsigned int scan = 0; scan < plan->source_count; scan++)
    {
        unsigned int count = plan->sources[scan].transport_count;

        if (count > result_begin - i)
            return false;
        while (count-- > 0)
            if (manifest->records[i++].scan != scan)
                return false;
    }
    if (i != result_begin)
        return false;

    for (i = 0; i < manifest->record_count; i++)
    {
        const QiSelectTransportRecord *record = &manifest->records[i];
        uint32 required = QI_SELECT_TRANSPORT_REQUIRED;

        if (i < source_begin)
        {
            if (record->direction != QI_SELECT_TRANSPORT_VALUE ||
                record->scan != 0 || record->position != i ||
                !qi_select_bound_parameter_matches(candidate->request, record))
                return false;
            required |= QI_SELECT_TRANSPORT_DATUM;
        }
        else if (i < result_begin)
        {
            if (record->direction != QI_SELECT_TRANSPORT_SOURCE ||
                record->scan >= candidate->planned_scans)
                return false;
            if (i > source_begin)
            {
                const QiSelectTransportRecord *previous = record - 1;

                if (record->scan < previous->scan ||
                    (record->scan == previous->scan && record->position <= previous->position))
                    return false;
            }
        }
        else
        {
            const QiSelectColumn *column = &candidate->columns[i - result_begin];

            if (record->direction != QI_SELECT_TRANSPORT_RESULT ||
                record->scan != 0 || record->position != i - result_begin ||
                record->postgres.type != column->type ||
                record->postgres.typmod != column->typmod ||
                record->postgres.collation != column->collation)
                return false;
            required |= QI_SELECT_TRANSPORT_DATUM;
            if (contexts & QI_SELECT_TEXT)
                required |= QI_SELECT_TRANSPORT_TEXT_CODEC;
            if (contexts & QI_SELECT_BINARY)
                required |= QI_SELECT_TRANSPORT_BINARY_CODEC;
        }
        if ((record->direction != QI_SELECT_TRANSPORT_VALUE && record->external_parameter != 0) ||
            (record->facts & required) != required || !OidIsValid(record->postgres.type) ||
            !OidIsValid(record->mapped_type) || record->engine_type == 0)
            return false;
    }
    return qi_select_transport_covers_parameters(manifest, parameters);
}

static bool
qi_select_route_vote(const QiSelectCandidate *candidate, void *argument)
{
    QiSelectProposal *proposal = argument;
    QiSelectExecution *execution = proposal->execution;
    const QiSelectRequest *request = proposal->request;
    const QiBenefitWindow *profile;
    QiBenefitResult cost;
    QiV2Decision decision;
    uint32 required_context = qi_select_required_context(request);

    execution->reason = "provider_contract";
    if (proposal->voted)
    {
        proposal->approved = false;
        return false;
    }
    proposal->voted = true;
    if (candidate == NULL || candidate->provider != execution->provider ||
        candidate->request != request || candidate->plan_token == NULL ||
        candidate->plan_fingerprint == 0 ||
        (candidate->delivery != QI_SELECT_MATERIALIZED && candidate->delivery != QI_SELECT_STREAMING))
        return false;
    if (qi_select_budget_reached(proposal))
    {
        execution->reason = "provider_budget";
        execution->benefit = QI_GATE_VETO;
        return false;
    }

    execution->reason = "capture";
    if (!qi_pgss_execution_matches(execution) || !qi_pgss_calibration_matches(execution->calibration))
        return false;
    execution->reason = "calibration";
    if (!qi_select_calibration_current(execution->calibration))
        return false;
    execution->reason = "attestation";
    if (!qi_select_operation_modules_match(candidate, execution->calibration))
        return false;
    execution->reason = "capability";
    if ((candidate->proofs & QI_SELECT_REQUIRED_PROOFS) != QI_SELECT_REQUIRED_PROOFS ||
        (candidate->contexts & required_context) != required_context ||
        ((candidate->delivery == QI_SELECT_STREAMING ||
          (request->context & (QI_SELECT_SCROLL | QI_SELECT_HOLD))) &&
         execution->provider->begin_run == NULL) ||
        ((candidate->contexts & QI_SELECT_SCROLL) && execution->provider->rewind == NULL) ||
        !qi_select_same_snapshot(request))
        return false;
    if (candidate->delivery == QI_SELECT_STREAMING &&
        !(request->context & QI_SELECT_PORTAL) && !(candidate->contexts & QI_SELECT_PARTIAL))
        return false;
    execution->eligible = true;

    execution->reason = "descriptor";
    if (!qi_select_descriptor_matches(candidate, execution->slot->tts_tupleDescriptor))
        return false;

    execution->reason = "plan_evidence";
    if (!qi_select_plan_matches(candidate))
        return false;

    execution->reason = "transport";
    if (!qi_select_transport_matches(candidate, execution->external_parameters))
        return false;

    execution->reason = "resource";
    if (!qi_select_within_grant(&candidate->resources, &proposal->grant))
        return false;
    execution->safe = true;

    execution->reason = "benefit";
    if (!qi_select_measure_workload(proposal, candidate))
        return false;
    if (candidate->delivery == QI_SELECT_MATERIALIZED && qi_select_recent_capacity_failure(execution, candidate))
    {
        execution->reason = "resource_recent";
        return false;
    }
    cost = qi_benefit_model_evaluate_windows(execution->calibration->windows,
                                             execution->calibration->window_count,
                                             &execution->workload, &profile);
    execution->benefit_evidence = profile != NULL ? profile->evidence_id : NULL;
    if (qi_stage_current != NULL)
        qi_stage_candidate(execution, candidate, profile);
    execution->benefit = cost.state == QI_BENEFIT_PASS ? QI_GATE_PASS :
        cost.state == QI_BENEFIT_VETO ? QI_GATE_VETO : QI_GATE_UNKNOWN;
    if (execution->benefit != QI_GATE_PASS)
        execution->reason = qi_benefit_reason_name(cost.reason);
    decision = qi_v2_evaluate(QI_GATE_PASS, QI_GATE_PASS,
                              execution->benefit, QI_V2_ACTIVATION_OPEN,
                              QI_DECISION_V2_RULE_VERSION, QI_DECISION_V2_MODEL_VERSION,
                              QI_DECISION_V2_CERTIFICATE_VERSION);
    if (!qi_select_calibration_current(execution->calibration) || !qi_select_same_snapshot(request))
    {
        execution->reason = "calibration";
        execution->benefit = QI_GATE_UNKNOWN;
        return false;
    }
    if (!qi_pgss_execution_matches(execution) || !qi_pgss_calibration_matches(execution->calibration))
    {
        execution->reason = "capture";
        execution->benefit = QI_GATE_UNKNOWN;
        return false;
    }
    if (decision.recommendation == QI_V2_WOULD_DELEGATE)
    {
        const char *feedback = qi_select_feedback_check(execution, request, candidate, profile);

        if (feedback == NULL)
        {
            if (!qi_select_budget_admit(proposal, profile, candidate->delivery))
            {
                execution->benefit = QI_GATE_VETO;
                return false;
            }
            feedback = qi_select_feedback_admitted(execution);
        }
        if (feedback != NULL)
        {
            execution->reason = feedback;
            execution->benefit = QI_GATE_VETO;
            execution->plan_fingerprint = candidate->plan_fingerprint;
            execution->feedback_veto = true;
            return false;
        }
    }
    proposal->approved = decision.recommendation == QI_V2_WOULD_DELEGATE;
    if (proposal->approved)
    {
        /* An error while the provider runs the approved candidate is recorded after this decision. */
        execution->reason = "selected";
        execution->plan_token = candidate->plan_token;
        execution->plan_fingerprint = candidate->plan_fingerprint;
        execution->delivery = candidate->delivery;
        execution->contexts = candidate->contexts;
        execution->rewindable = (request->context & QI_SELECT_SCROLL) != 0;
        execution->resumable = (required_context & QI_SELECT_PARTIAL) != 0 ||
            !(request->context & QI_SELECT_PORTAL);
    }
    return proposal->approved;
}

/* An approved materialization that the provider discarded before it exposed any row. */
static bool
qi_select_completion_refusal(QiSelectRefusal refusal)
{
    return refusal == QI_SELECT_REFUSAL_RESOURCE_COMPLETION ||
        refusal == QI_SELECT_REFUSAL_SOURCE_COMPLETION ||
        refusal == QI_SELECT_REFUSAL_TIME_COMPLETION;
}

static void
qi_select_propose(QiSelectExecution *execution, const QiSelectRequest *request,
                  const QiSelectProvider *provider, const QiSelectCalibration *site)
{
    QiSelectProposal proposal = {.execution = execution, .request = request};
    QiSelectSiteRefusal refusal = QI_SELECT_SITE_CAPACITY;
    const QiSelectBudgetProvider *budget_provider;
    const QiSelectBudget budget = {qi_select_budget_poll, &proposal};
    ResourceOwner owner = CurrentResourceOwner;
    int nest_level = GetCurrentTransactionNestLevel();
    bool completion_refusal;

    /* A prior approved zero-scan refusal may leave a recovery trial pending. */
    qi_select_feedback_finish(execution, false);
    execution->provider = provider;
    execution->plan_token = NULL;
    execution->plan_fingerprint = 0;
    execution->workload_measured = false;
    execution->workload = (QiBenefitWorkload) {0};
    execution->benefit_evidence = NULL;
    execution->eligible = false;
    execution->safe = false;
    execution->benefit = QI_GATE_NOT_EVALUATED;
    execution->feedback_veto = false;
    execution->receipt = (QiSelectProviderReceipt) {0};
    execution->calibration = site;
    if (qi_stage_current != NULL)
        qi_stage_proposal(execution);

    if (!qi_pgss_execution_matches(execution) || !qi_pgss_calibration_matches(site))
    {
        execution->reason = "capture";
        return;
    }
    budget_provider = qi_select_budget_provider(provider);
    if (budget_provider == NULL)
    {
        execution->reason = "budget_contract";
        execution->benefit = QI_GATE_VETO;
        qi_select_audit_proposal(execution);
        return;
    }
    CHECK_FOR_INTERRUPTS();
    if (!qi_select_budget_start(&proposal) || !qi_select_budget_prepare(&proposal))
    {
        execution->benefit = QI_GATE_VETO;
        goto decline;
    }
    CHECK_FOR_INTERRUPTS();
    if (!qi_select_budget_proposal_start(&proposal))
    {
        execution->benefit = QI_GATE_VETO;
        goto decline;
    }
    execution->attempts++;
    execution->reason = "capacity";
    execution->lease = execution->calibration->reserve(request, &proposal.grant, &refusal);
    if (execution->lease == NULL)
    {
        execution->reason = qi_select_site_refusal_name(refusal);
        goto decline;
    }
    if (!qi_select_budget_prepare(&proposal))
    {
        execution->benefit = QI_GATE_VETO;
        goto decline;
    }
    if (!qi_pgss_execution_matches(execution) || !qi_pgss_calibration_matches(site))
    {
        execution->reason = "capture";
        goto decline;
    }
    if (qi_select_budget_reached(&proposal))
    {
        execution->reason = "provider_budget";
        execution->benefit = QI_GATE_VETO;
        goto decline;
    }

    CHECK_FOR_INTERRUPTS();
    execution->reason = "provider";
    execution->proposals++;
    if (qi_stage_current != NULL)
        qi_stage_attempt_begin(execution->desc);
    execution->cursor = budget_provider->adopt(request, &proposal.grant, &budget,
                                              qi_select_route_vote, &proposal, &execution->receipt);
    if (qi_stage_current != NULL)
        qi_stage_attempt_end(execution->desc);
    CHECK_FOR_INTERRUPTS();
    completion_refusal = qi_select_completion_refusal(execution->receipt.refusal);
    if (!qi_select_same_snapshot(request) || CurrentResourceOwner != owner ||
        GetCurrentTransactionNestLevel() != nest_level ||
        execution->receipt.committed != (execution->cursor != NULL) ||
        (execution->receipt.committed && (!proposal.approved ||
         proposal.budget_polled_expired || execution->receipt.plan_token != execution->plan_token)) ||
        (execution->receipt.refusal == QI_SELECT_REFUSAL_TIME &&
         (proposal.approved || !proposal.budget_polled_expired ||
          execution->receipt.plan_token != NULL)) ||
        (execution->receipt.refusal == QI_SELECT_REFUSAL_TIME_COMPLETION &&
         !proposal.budget_polled_expired) ||
        (completion_refusal && (execution->receipt.committed || !proposal.approved ||
         execution->delivery != QI_SELECT_MATERIALIZED ||
         execution->receipt.plan_token != execution->plan_token)) ||
        (!completion_refusal && !execution->receipt.committed && execution->receipt.initialized_scans != 0))
        elog(ERROR, "SELECT provider %s did not honor the decision", provider->name);

    if (!qi_pgss_execution_matches(execution) || !qi_pgss_calibration_matches(site))
    {
        if (execution->receipt.committed)
            ereport(ERROR, (errcode(ERRCODE_INVALID_CURSOR_STATE),
                            errmsg("SELECT provider monitor context changed")));
        execution->reason = "capture";
        goto decline;
    }
    if (execution->cursor != NULL)
    {
        execution->reason = "selected";
        qi_select_audit_proposal(execution);
        return;
    }
    else
    {
        if (!proposal.voted || proposal.approved)
            execution->reason = qi_select_refusal_name(execution->receipt.refusal);
        if (execution->receipt.refusal == QI_SELECT_REFUSAL_RESOURCE_COMPLETION)
            qi_select_note_capacity_failure(execution);
    }

decline:
    if (execution->lease != NULL)
        qi_select_release(execution);
    CHECK_FOR_INTERRUPTS();
    if (!qi_select_same_snapshot(request) || CurrentResourceOwner != owner ||
        GetCurrentTransactionNestLevel() != nest_level)
        elog(ERROR, "SELECT provider %s changed the native execution context", provider->name);
    if (qi_stage_current != NULL && qi_select_completion_refusal(execution->receipt.refusal))
        qi_stage_fallback_ready(execution->desc, qi_select_refusal_name(execution->receipt.refusal));
    if (qi_select_budget_reached(&proposal) && !proposal.approved)
    {
        execution->reason = "provider_budget";
        execution->benefit = QI_GATE_VETO;
    }
    qi_select_audit_proposal(execution);
}

static void
qi_select_calibrated_proposals(QiSelectExecution *execution, const QiSelectRequest *request,
                               const QiSelectProvider *provider, MemoryContext proposal_memory)
{
    const QiSelectCalibration *site = *find_rendezvous_variable(QI_SELECT_CALIBRATIONS_SLOT);

    /* A later provider without a calibration keeps an earlier attempt's reason and provider. */
    if (execution->attempts == 0 && strcmp(execution->reason, "budget_contract") != 0)
        execution->reason = "calibration";
    if (!qi_select_site_builds_named())
        return;
    for (; site != NULL; site = site->next_calibration)
    {
        if (site->size < offsetof(QiSelectCalibration, postgres_version))
            break;
        if (site->version != QI_SELECT_CALIBRATION_VERSION || site->size != sizeof(*site))
            continue;
        if (!qi_select_calibration_matches(site, provider))
            continue;
        qi_select_propose(execution, request, provider, site);
        if (execution->cursor != NULL || execution->budget_terminal || execution->feedback_veto ||
            qi_select_completion_refusal(execution->receipt.refusal))
            return;
        MemoryContextReset(proposal_memory);
        /* A definitive veto applies to this provider's current candidate. */
        if (execution->benefit == QI_GATE_VETO || strcmp(execution->reason, "resource") == 0 ||
            strcmp(execution->reason, "resource_recent") == 0)
            return;
    }
}

static bool
qi_select_record_parameters(Node *node, void *context)
{
    List **parameters = context;

    if (node == NULL)
        return false;
    if (IsA(node, Param))
    {
        Param *parameter = (Param *) node;

        if (parameter->paramkind == PARAM_EXTERN)
            *parameters = lappend(*parameters, parameter);
        return false;
    }
    if (IsA(node, Query))
        return query_tree_walker((Query *) node, qi_select_record_parameters, context, 0);
    return expression_tree_walker(node, qi_select_record_parameters, context);
}

static bool
qi_select_function_volatile(Oid function)
{
    return OidIsValid(function) && func_volatile(function) == PROVOLATILE_VOLATILE;
}

static bool
qi_select_operator_volatile(Oid operator)
{
    Oid function;

    if (!OidIsValid(operator))
        return false;
    function = get_opcode(operator);
    return !OidIsValid(function) || func_volatile(function) == PROVOLATILE_VOLATILE;
}

static bool
qi_select_operators_volatile(const Oid *operators, int count)
{
    for (int i = 0; i < count; i++)
        if (qi_select_operator_volatile(operators[i]))
            return true;
    return false;
}

/* An aggregate's own pg_proc entry is never volatile; its support functions can be. */
static bool
qi_select_aggregate_volatile(Oid aggregate)
{
    HeapTuple tuple = SearchSysCache1(AGGFNOID, ObjectIdGetDatum(aggregate));
    Form_pg_aggregate form;
    bool volatile_support;

    if (!HeapTupleIsValid(tuple))
        return true;
    form = (Form_pg_aggregate) GETSTRUCT(tuple);
    volatile_support = qi_select_function_volatile(form->aggtransfn) ||
        qi_select_function_volatile(form->aggfinalfn) || qi_select_function_volatile(form->aggcombinefn) ||
        qi_select_function_volatile(form->aggserialfn) || qi_select_function_volatile(form->aggdeserialfn) ||
        qi_select_function_volatile(form->aggmtransfn) || qi_select_function_volatile(form->aggminvtransfn) ||
        qi_select_function_volatile(form->aggmfinalfn) || qi_select_operator_volatile(form->aggsortop);
    ReleaseSysCache(tuple);
    return volatile_support;
}

static bool
qi_select_domain_volatile(Oid domain)
{
#if PG_VERSION_NUM >= 190000
    bool has_volatile = false;

    return DomainHasConstraints(domain, &has_volatile) && has_volatile;
#else
    DomainConstraintRef *constraints;
    ListCell *cell;

    if (!DomainHasConstraints(domain))
        return false;
    /* The reference registers a reset callback in this context, so it must live there. */
    constraints = palloc(sizeof(*constraints));
    InitDomainConstraintRef(domain, constraints, CurrentMemoryContext, false);
    foreach(cell, constraints->constraints)
    {
        const DomainConstraintState *constraint = lfirst(cell);

        if (constraint->constrainttype == DOM_CONSTRAINT_CHECK &&
            contain_volatile_functions((Node *) constraint->check_expr))
            return true;
    }
    return false;
#endif
}

static bool
qi_select_clauses_volatile(const List *clauses)
{
    const ListCell *cell;

    foreach(cell, clauses)
    {
        const SortGroupClause *clause = lfirst_node(SortGroupClause, cell);

        if (qi_select_operator_volatile(clause->eqop) || qi_select_operator_volatile(clause->sortop))
            return true;
    }
    return false;
}

/* Volatility that contain_volatile_functions does not see. */
static bool
qi_select_hidden_volatility(Node *node, void *context)
{
    if (node == NULL)
        return false;
    if (IsA(node, Aggref) && qi_select_aggregate_volatile(((Aggref *) node)->aggfnoid))
        return true;
    if (IsA(node, WindowFunc) && ((WindowFunc *) node)->winagg &&
        qi_select_aggregate_volatile(((WindowFunc *) node)->winfnoid))
        return true;
    if (IsA(node, SortGroupClause))
        return qi_select_clauses_volatile(list_make1(node));
    if (IsA(node, CoerceToDomain) && qi_select_domain_volatile(((CoerceToDomain *) node)->resulttype))
        return true;
    if (IsA(node, Query))
    {
        const Query *query = (const Query *) node;
        ListCell *cell;

        if (qi_select_clauses_volatile(query->sortClause) || qi_select_clauses_volatile(query->groupClause) ||
            qi_select_clauses_volatile(query->distinctClause))
            return true;
        foreach(cell, query->windowClause)
        {
            const WindowClause *window = lfirst_node(WindowClause, cell);

            if (qi_select_clauses_volatile(window->partitionClause) ||
                qi_select_clauses_volatile(window->orderClause))
                return true;
        }
        return query_tree_walker((Query *) node, qi_select_hidden_volatility, context, 0);
    }
    return expression_tree_walker(node, qi_select_hidden_volatility, context);
}

static bool
qi_select_inspect_expression(Node *node, List **parameters)
{
    if (contain_volatile_functions(node) || qi_select_hidden_volatility(node, NULL))
        return true;
    if (parameters != NULL)
        qi_select_record_parameters(node, parameters);
    return false;
}

static bool
qi_select_plan_payload_volatile(const Plan *plan, List **parameters)
{
    /* Plan stores some executor expressions and operators outside targetlist and qual. */
#define QI_VOLATILE(node, field) qi_select_inspect_expression((Node *) ((const node *) plan)->field, parameters)
#define QI_OPERATORS(node, field, count) \
    qi_select_operators_volatile(((const node *) plan)->field, ((const node *) plan)->count)
    switch (nodeTag(plan))
    {
        case T_Sort:
        case T_IncrementalSort:
            return QI_OPERATORS(Sort, sortOperators, numCols);
        case T_Group:
            return QI_OPERATORS(Group, grpOperators, numCols);
        case T_Agg:
            return QI_OPERATORS(Agg, grpOperators, numCols);
        case T_Unique:
            return QI_OPERATORS(Unique, uniqOperators, numCols);
#if PG_VERSION_NUM >= 180000
        case T_SetOp:
            return QI_OPERATORS(SetOp, cmpOperators, numCols);
#else
        case T_SetOp:
            return QI_OPERATORS(SetOp, dupOperators, numCols);
#endif
        case T_RecursiveUnion:
            return QI_OPERATORS(RecursiveUnion, dupOperators, numCols);
        case T_MergeAppend:
            return QI_OPERATORS(MergeAppend, sortOperators, numCols);
        case T_GatherMerge:
            return QI_OPERATORS(GatherMerge, sortOperators, numCols);
        case T_Result:
            return QI_VOLATILE(Result, resconstantqual);
        case T_SampleScan:
            return QI_VOLATILE(SampleScan, tablesample);
        case T_IndexScan:
            return QI_VOLATILE(IndexScan, indexqual) || QI_VOLATILE(IndexScan, indexorderby);
        case T_IndexOnlyScan:
            return QI_VOLATILE(IndexOnlyScan, indexqual) || QI_VOLATILE(IndexOnlyScan, recheckqual) ||
                QI_VOLATILE(IndexOnlyScan, indexorderby);
        case T_BitmapIndexScan:
            return QI_VOLATILE(BitmapIndexScan, indexqual);
        case T_BitmapHeapScan:
            return QI_VOLATILE(BitmapHeapScan, bitmapqualorig);
        case T_TidScan:
            return QI_VOLATILE(TidScan, tidquals);
        case T_TidRangeScan:
            return QI_VOLATILE(TidRangeScan, tidrangequals);
        case T_FunctionScan:
            return QI_VOLATILE(FunctionScan, functions);
        case T_TableFuncScan:
            return QI_VOLATILE(TableFuncScan, tablefunc);
        case T_ValuesScan:
            return QI_VOLATILE(ValuesScan, values_lists);
        case T_ForeignScan:
            return QI_VOLATILE(ForeignScan, fdw_exprs) || QI_VOLATILE(ForeignScan, fdw_recheck_quals);
        case T_CustomScan:
            return QI_VOLATILE(CustomScan, custom_exprs);
        case T_NestLoop:
            return QI_VOLATILE(Join, joinqual);
        case T_MergeJoin:
            return QI_VOLATILE(Join, joinqual) || QI_VOLATILE(MergeJoin, mergeclauses);
        case T_HashJoin:
            return QI_VOLATILE(Join, joinqual) || QI_VOLATILE(HashJoin, hashclauses) ||
                QI_VOLATILE(HashJoin, hashkeys);
        case T_Memoize:
            return QI_VOLATILE(Memoize, param_exprs) || QI_OPERATORS(Memoize, hashOperators, numKeys);
        case T_WindowAgg:
            return QI_VOLATILE(WindowAgg, startOffset) || QI_VOLATILE(WindowAgg, endOffset) ||
                QI_VOLATILE(WindowAgg, runCondition) || QI_OPERATORS(WindowAgg, partOperators, partNumCols) ||
                QI_OPERATORS(WindowAgg, ordOperators, ordNumCols);
        case T_Limit:
            return QI_VOLATILE(Limit, limitOffset) || QI_VOLATILE(Limit, limitCount) ||
                QI_OPERATORS(Limit, uniqOperators, uniqNumCols);
        default:
            return false;
    }
#undef QI_OPERATORS
#undef QI_VOLATILE
}

static bool
qi_select_plan_expr_volatile(PlanState *state, void *context)
{
    List **parameters = context;

    return qi_select_inspect_expression((Node *) state->plan->targetlist, parameters) ||
        qi_select_inspect_expression((Node *) state->plan->qual, parameters) ||
        qi_select_inspect_expression((Node *) state->plan->initPlan, parameters) ||
        qi_select_plan_payload_volatile(state->plan, parameters) ||
        planstate_tree_walker(state, qi_select_plan_expr_volatile, context);
}

void
qi_select_choose(QiSelectExecution *execution, const QiSelectRequest *request)
{
    const QiSelectProvider *provider;
    MemoryContext query_memory = execution->desc->estate->es_query_cxt;
    MemoryContext proposal_memory;
    MemoryContext previous;

    execution->reason = "context";
    execution->benefit = QI_GATE_NOT_EVALUATED;
    if (!qi_pgss_execution_matches(execution))
    {
        execution->reason = "capture";
        return;
    }
    /*
     * WHERE CURRENT OF needs the current relation and tuple of a scan node.
     * The installed provider state exposes neither, whatever a provider
     * declares, so an execution that it can reach stays native.
     */
    if (IsParallelWorker() || IsInParallelMode() || !qi_select_route_enabled() ||
        (request->context & QI_SELECT_POSITIONED) ||
        execution->startup_role != request->role ||
        execution->startup_session_role != request->session_role ||
        execution->desc->instrument_options != 0 ||
        (execution->flags & EXEC_FLAG_EXPLAIN_ONLY) != 0 ||
        execution->desc->plannedstmt->hasModifyingCTE ||
        execution->desc->plannedstmt->rowMarks != NIL || !qi_select_same_snapshot(request))
        return;

    execution->reason = "volatile";
    previous = MemoryContextSwitchTo(query_memory);
    if (qi_select_inspect_expression((Node *) execution->query, &execution->external_parameters) ||
        qi_select_plan_expr_volatile(execution->desc->planstate,
                                     execution->query == NULL ? &execution->external_parameters : NULL))
    {
        MemoryContextSwitchTo(previous);
        return;
    }

    execution->reason = "provider";
    execution->slot = ExecInitExtraTupleSlot(execution->desc->estate,
                                            execution->desc->tupDesc,
                                            &TTSOpsVirtual);
    execution->row_memory = AllocSetContextCreate(query_memory, "SELECT provider row",
                                                   ALLOCSET_DEFAULT_SIZES);
    proposal_memory = AllocSetContextCreate(TopMemoryContext, "SELECT provider proposal",
                                             ALLOCSET_DEFAULT_SIZES);
    MemoryContextSwitchTo(proposal_memory);
    qi_select_provider_depth++;
    PG_TRY();
    {
        provider = *find_rendezvous_variable(QI_SELECT_PROVIDERS_SLOT);
        for (; provider != NULL; provider = provider->next_provider)
        {
            if (provider->size < offsetof(QiSelectProvider, postgres_version))
                break;
            if (!qi_select_provider_current(provider) || !qi_pgss_provider_matches(provider) ||
                !qi_select_planner_attested(execution, provider))
                continue;
            qi_select_calibrated_proposals(execution, request, provider, proposal_memory);
            if (execution->cursor != NULL || execution->budget_terminal || execution->feedback_veto ||
                qi_select_completion_refusal(execution->receipt.refusal))
                break;
        }
    }
    PG_FINALLY();
    {
        qi_select_provider_depth--;
        MemoryContextSwitchTo(previous);
        execution->proposal_memory = proposal_memory;
        if (execution->cursor == NULL)
            qi_select_release(execution);
    }
    PG_END_TRY();
}
