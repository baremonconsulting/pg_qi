/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#include "postgres.h"

#if defined(__linux__) && defined(__ELF__)
#include <dlfcn.h>
#endif

#include "fmgr.h"
#include "pg_qi/qi_loaded_build_id.h"
#include "pg_qi/qi_select_route_budget_internal.h"
#include "pg_qi/qi_stage_timing.h"
#include "utils/timeout.h"
#include "utils/timestamp.h"

/* Policy v1: preparation, materialised attempt, and cleanup time in ns. */
#define QI_SELECT_PREPARATION_NS UINT64CONST(1000000000)
#define QI_SELECT_MAX_ATTEMPT_NS UINT64CONST(5000000000)
#define QI_SELECT_CLEANUP_NS UINT64CONST(100000000)

const QiSelectBudgetProvider *
qi_select_budget_registration(const QiSelectProvider *provider)
{
	const QiSelectBudgetProvider *entry = *find_rendezvous_variable(QI_SELECT_BUDGET_PROVIDERS_SLOT);
	const QiSelectBudgetProvider *found = NULL;

	if (provider == NULL)
		return NULL;
	for (; entry != NULL; entry = entry->next_provider)
	{
		if (entry->size < offsetof(QiSelectBudgetProvider, provider))
			return NULL;
		if (entry->version != QI_SELECT_BUDGET_PROVIDER_VERSION ||
			entry->size != sizeof(*entry) || entry->provider != provider)
			continue;
		if (found != NULL || entry->adopt == NULL)
			return NULL;
		found = entry;
	}
	return found;
}

const QiSelectBudgetProvider *
qi_select_budget_provider(const QiSelectProvider *provider)
{
	const QiSelectBudgetProvider *entry = qi_select_budget_registration(provider);

#if defined(__linux__) && defined(__ELF__)
	Dl_info		original;
	Dl_info		callback;
	Dl_info		registration;
	char		build[QI_BUILD_ID_CAPACITY];

	/*
	 * A calibration of the provider does not attest a different module's
	 * callback.
	 */
	if (entry != NULL && provider->adopt != NULL && provider->build != NULL &&
		dladdr((const void *) provider->adopt, &original) != 0 &&
		dladdr((const void *) entry->adopt, &callback) != 0 &&
		dladdr((const void *) entry, &registration) != 0 &&
		callback.dli_fbase == original.dli_fbase &&
		registration.dli_fbase == original.dli_fbase &&
		qi_loaded_build_id((const void *) entry->adopt, build) &&
		strcmp(build, provider->build) == 0)
		return entry;
#else
	(void) entry;
#endif
	return NULL;
}

void
qi_select_budget_record_elapsed(QiSelectExecution *execution)
{
	uint64		now;
	uint64		elapsed;

	if (!execution->budget_started || execution->budget_elapsed_ns == PG_UINT64_MAX)
		return;
	if (!qi_stage_clock_try_ns(&now) || now < execution->budget_started_ns)
	{
		execution->budget_elapsed_ns = PG_UINT64_MAX;
		return;
	}
	elapsed = now - execution->budget_started_ns;
	/* An invalid sample cannot restore a spent or untrusted allowance. */
	execution->budget_elapsed_ns = elapsed >= execution->budget_elapsed_ns ?
		elapsed : PG_UINT64_MAX;
}

bool
qi_select_budget_reached(QiSelectProposal *proposal)
{
	QiSelectExecution *execution = proposal->execution;

	if (execution->budget_expired)
		return true;
	if (!proposal->budget_active)
		return false;
	qi_select_budget_record_elapsed(execution);
	if (execution->budget_elapsed_ns < execution->budget_limit_ns)
		return false;
	execution->budget_expired = true;
	execution->budget_terminal = true;
	return true;
}

/* This is the borrowed, nonthrowing provider callback. */
bool
qi_select_budget_poll(void *argument)
{
	QiSelectProposal *proposal = argument;

	if (!qi_select_budget_reached(proposal))
		return false;
	proposal->budget_polled_expired = true;
	return true;
}

static bool
qi_select_budget_veto(QiSelectExecution *execution, const char *reason)
{
	execution->budget_terminal = true;
	execution->reason = reason;
	return false;
}

bool
qi_select_budget_start(QiSelectProposal *proposal)
{
	QiSelectExecution *execution = proposal->execution;

	if (execution->budget_terminal)
		return false;
	if (!execution->budget_started)
	{
		if (!qi_stage_clock_try_ns(&execution->budget_started_ns))
			return qi_select_budget_veto(execution, "provider_budget");
		execution->budget_preparation_ns = QI_SELECT_PREPARATION_NS;
		execution->budget_limit_ns = execution->budget_preparation_ns;
		execution->budget_started = true;
	}
	proposal->budget_active = true;
	/* A previous proposal may already have tightened preparation time. */
	if (qi_select_budget_reached(proposal))
		return qi_select_budget_veto(execution, "provider_budget");
	/* A declined approved attempt may have had a different total allowance. */
	if (execution->budget_limit_ns != execution->budget_preparation_ns)
	{
		execution->budget_limit_ns = execution->budget_preparation_ns;
		if (qi_select_budget_reached(proposal))
			return qi_select_budget_veto(execution, "provider_budget");
	}
	return true;
}

/*
 * The fitted proposal-duration axis uses two samples of the same checked
 * preparation clock. Missing or regressed samples end the attempt before
 * the model can use an optimistic elapsed value.
 */
bool
qi_select_budget_proposal_start(QiSelectProposal *proposal)
{
	if (qi_select_budget_reached(proposal))
		return qi_select_budget_veto(proposal->execution, "provider_budget");
	proposal->started_elapsed_ns = proposal->execution->budget_elapsed_ns;
	return true;
}

bool
qi_select_budget_proposal_elapsed(QiSelectProposal *proposal, uint64 *elapsed)
{
	QiSelectExecution *execution = proposal->execution;

	if (qi_select_budget_reached(proposal))
		return qi_select_budget_veto(execution, "provider_budget");
	if (execution->budget_elapsed_ns < proposal->started_elapsed_ns)
	{
		execution->budget_elapsed_ns = PG_UINT64_MAX;
		return qi_select_budget_veto(execution, "provider_budget");
	}
	*elapsed = execution->budget_elapsed_ns - proposal->started_elapsed_ns;
	return true;
}

/*
 * PostgreSQL's timeouts use wall timestamps. Take their earliest active,
 * finite finish time and convert only a positive difference. The caller
 * accounts conservatively for time spent reading it using the monotonic
 * clock. PostgreSQL's own processing of interrupt flags is independent.
 */
static bool
qi_select_pg_time_left(bool *active, uint64 *available)
{
	TimestampTz deadline = 0;
	TimestampTz now;
	uint64		usecs;

	*active = get_timeout_active(STATEMENT_TIMEOUT);
	if (*active)
	{
		deadline = get_timeout_finish_time(STATEMENT_TIMEOUT);
		if (TIMESTAMP_NOT_FINITE(deadline))
			return false;
	}
#if PG_VERSION_NUM >= 170000
	if (get_timeout_active(TRANSACTION_TIMEOUT))
	{
		TimestampTz transaction = get_timeout_finish_time(TRANSACTION_TIMEOUT);

		if (TIMESTAMP_NOT_FINITE(transaction))
			return false;
		deadline = *active ? Min(deadline, transaction) : transaction;
		*active = true;
	}
#endif
	if (!*active)
		return true;

	now = GetCurrentTimestamp();
	if (deadline <= now)
	{
		*available = 0;
		return true;
	}
	usecs = (uint64) deadline - (uint64) now;
	*available = usecs > PG_UINT64_MAX / 1000 ? PG_UINT64_MAX : usecs * 1000;
	return true;
}

/*
 * A preliminary proposal may use less than its full preparation allowance.
 * For an approved materialisation, the entire remaining fitted provider
 * allowance and native reserve must fit. Never extend an already expired
 * preparation deadline, including across providers or during the vote.
 */
static bool
qi_select_budget_limit(QiSelectProposal *proposal, uint64 limit, uint64 native,
					   bool require_full)
{
	QiSelectExecution *execution = proposal->execution;
	uint64		before;
	uint64		elapsed;
	uint64		available = 0;
	uint64		reserve;
	uint64		sampling;
	bool		active;

	if (qi_select_budget_reached(proposal))
		return qi_select_budget_veto(execution, "provider_budget");
	if (limit == 0 || native == 0 || native > PG_UINT64_MAX - QI_SELECT_CLEANUP_NS)
		return qi_select_budget_veto(execution, "provider_budget");
	reserve = native + QI_SELECT_CLEANUP_NS;
	execution->budget_reserve_ns = reserve;
	before = execution->budget_elapsed_ns;
	if (!qi_select_pg_time_left(&active, &available))
		return qi_select_budget_veto(execution, "deadline");
	if (qi_select_budget_reached(proposal))
		return qi_select_budget_veto(execution, "provider_budget");
	elapsed = execution->budget_elapsed_ns;
	if (elapsed >= limit)
		return qi_select_budget_veto(execution, "provider_budget");
	if (active)
	{
		sampling = elapsed - before;
		if (!qi_select_budget_deadline_limit(available, sampling, reserve, elapsed,
											 limit, require_full, &limit))
			return qi_select_budget_veto(execution, "deadline");
	}
	execution->budget_limit_ns = limit;
	return true;
}

bool
qi_select_budget_prepare(QiSelectProposal *proposal)
{
	QiSelectExecution *execution = proposal->execution;
	const QiSelectCalibration *site = execution->calibration;
	uint64		native = 0;

	/* At this point any of the site's windows may turn out to apply. */
	for (unsigned int i = 0; i < site->window_count; i++)
		native = Max(native, site->windows[i].intervals.completion.postgres_high_ns);
	if (!qi_select_budget_limit(proposal, execution->budget_preparation_ns, native, false))
		return false;
	execution->budget_preparation_ns = execution->budget_limit_ns;
	return true;
}

bool
qi_select_budget_admit(QiSelectProposal *proposal, const QiBenefitWindow *profile,
					   QiSelectDelivery delivery)
{
	QiSelectExecution *execution = proposal->execution;
	const QiBenefitLatencyBounds *bounds;

	if (qi_select_budget_reached(proposal))
		return qi_select_budget_veto(execution, "provider_budget");
	if (delivery == QI_SELECT_STREAMING)
	{
		/* Commitment to streaming permits no native retry. */
		proposal->budget_active = false;
		return true;
	}
	Assert(profile != NULL);
	bounds = &profile->intervals.completion;
	if (bounds->duckdb_high_ns > QI_SELECT_MAX_ATTEMPT_NS)
		return qi_select_budget_veto(execution, "provider_budget");
	return qi_select_budget_limit(proposal, bounds->duckdb_high_ns,
								  bounds->postgres_high_ns, true);
}
