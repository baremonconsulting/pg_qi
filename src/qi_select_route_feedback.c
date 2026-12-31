/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#include "postgres.h"

#include "pg_qi/qi_select_route_feedback_internal.h"
#include "pg_qi/qi_stage_timing.h"

#define QI_FEEDBACK_SLOTS 16
#define QI_FEEDBACK_STRIKE_NS UINT64CONST(60000000000)
#define QI_FEEDBACK_COOLDOWN_NS UINT64CONST(30000000000)
#define QI_FEEDBACK_MAX_PROBES 4
#define QI_FEEDBACK_HEALTHY_PROBES 2

typedef struct QiSelectFeedbackEntry
{
	QiSelectFeedbackKey key;
	uint64		first_slow_ns;
	uint64		retry_from_ns;
	unsigned int probes;
	unsigned int healthy;
	bool		used;
	bool		suppressed;
} QiSelectFeedbackEntry;

static QiSelectFeedbackEntry feedback_entries[QI_FEEDBACK_SLOTS];
static uint64 feedback_generation;
static uint64 feedback_last_ns;
static bool feedback_clock_invalid;

static bool
same_bounds(const QiBenefitLatencyBounds *a, const QiBenefitLatencyBounds *b)
{
	return a->postgres_low_ns == b->postgres_low_ns &&
		a->postgres_high_ns == b->postgres_high_ns &&
		a->duckdb_low_ns == b->duckdb_low_ns &&
		a->duckdb_high_ns == b->duckdb_high_ns;
}

static bool
same_holdout(const QiBenefitHeldOut *a, const QiBenefitHeldOut *b)
{
	return a->pairs == b->pairs && a->wins == b->wins;
}

/*
 * Registrations and their evidence strings are immutable. Compare the numeric
 * evidence by value as well, so a changed region cannot reuse feedback even
 * in a site that constructs a window in place. Do not compare struct padding.
 */
static bool
same_profile(const QiBenefitWindow *a, const QiBenefitWindow *b)
{
	const QiBenefitEnvelope *x = &a->intervals;
	const QiBenefitEnvelope *y = &b->intervals;

	return a->version == b->version && a->evidence_id == b->evidence_id &&
		memcmp(a->lower, b->lower, sizeof(a->lower)) == 0 &&
		memcmp(a->upper, b->upper, sizeof(a->upper)) == 0 &&
		a->training_samples == b->training_samples &&
		a->validation_samples == b->validation_samples &&
		a->validation_misses == b->validation_misses &&
		a->minimum_coverage_ppm == b->minimum_coverage_ppm &&
		a->confidence_ppm == b->confidence_ppm &&
		same_bounds(&x->first_row, &y->first_row) &&
		same_bounds(&x->completion, &y->completion) &&
		x->absolute_margin_ns == y->absolute_margin_ns &&
		x->margin_ppm == y->margin_ppm && x->has_partial == y->has_partial &&
		a->margin_confidence_ppm == b->margin_confidence_ppm &&
		same_holdout(&a->first_row_margin, &b->first_row_margin) &&
		same_holdout(&a->completion_margin, &b->completion_margin) &&
		(!x->has_partial || (same_bounds(&x->partial, &y->partial) &&
							 same_holdout(&a->partial_margin, &b->partial_margin)));
}

static bool
same_key(const QiSelectFeedbackKey *a, const QiSelectFeedbackKey *b)
{
	return a->provider == b->provider && a->calibration == b->calibration &&
		a->window == b->window && a->valid_from == b->valid_from &&
		a->expires_at == b->expires_at &&
		a->plan_fingerprint == b->plan_fingerprint &&
		a->native_structure == b->native_structure &&
		a->provider_structure == b->provider_structure &&
		a->runtime_identity == b->runtime_identity &&
		a->execution_class == b->execution_class &&
		a->role == b->role && a->session_role == b->session_role &&
		a->context == b->context && a->isolation_level == b->isolation_level &&
		a->invocation == b->invocation && a->monitor_profile == b->monitor_profile &&
		same_profile(&a->profile, &b->profile);
}

static bool
elapsed_at_least(uint64 now, uint64 from, uint64 interval)
{
	return now >= from && now - from >= interval;
}

/*
 * A reversible wall-clock expiry must not erase a strike or suppression.
 * Only monotonic strike age, completed recovery or a deliberate reset may
 * retire feedback history. Calibration validity is a separate routing gate.
 */
static QiSelectFeedbackEntry *
find_entry(const QiSelectFeedbackKey *key, uint64 now,
		   QiSelectFeedbackEntry **available)
{
	*available = NULL;
	for (unsigned int i = 0; i < lengthof(feedback_entries); i++)
	{
		QiSelectFeedbackEntry *entry = &feedback_entries[i];

		if (entry->used && !entry->suppressed &&
			elapsed_at_least(now, entry->first_slow_ns, QI_FEEDBACK_STRIKE_NS))
			entry->used = false;
		if (!entry->used)
		{
			if (*available == NULL)
				*available = entry;
		}
		else if (same_key(&entry->key, key))
			return entry;
	}
	return NULL;
}

static bool
in_scope(const QiSelectRequest *request, const QiSelectCandidate *candidate)
{
	const DestReceiver *dest = request->executor->dest;
	const uint32 excluded = QI_SELECT_NESTED | QI_SELECT_UTILITY | QI_SELECT_PARTIAL |
		QI_SELECT_SCROLL | QI_SELECT_HOLD | QI_SELECT_POSITIONED | QI_SELECT_BINARY;
	const uint32 required = QI_SELECT_TOP_LEVEL | QI_SELECT_READ_ONLY | QI_SELECT_TEXT;

	return candidate->delivery == QI_SELECT_MATERIALIZED &&
		(request->context & required) == required && !(request->context & excluded) &&
		request->fetch_count == 0 && ScanDirectionIsForward(request->direction) &&
		(request->invocation == QI_SELECT_INVOKE_SIMPLE ||
		 request->invocation == QI_SELECT_INVOKE_CUSTOM_BIND) &&
		dest != NULL && (dest->mydest == DestRemote || dest->mydest == DestRemoteExecute);
}

/*
 * The monotonic timebase is shared by every feedback key in this backend.
 * Once a sample cannot be trusted, suppress in-scope delegation until an
 * explicit identity reset rather than deriving recovery from broken time.
 */
static bool
feedback_sample(QiSelectExecution *execution, uint64 *now)
{
	if (feedback_clock_invalid)
		return false;
	if (!execution->budget_started || execution->budget_started_ns == 0 ||
		!qi_stage_clock_try_ns(now) || *now < feedback_last_ns ||
		*now < execution->budget_started_ns ||
		*now - execution->budget_started_ns < execution->budget_elapsed_ns)
	{
		feedback_clock_invalid = true;
		return false;
	}
	feedback_last_ns = *now;
	return true;
}

/* Called only after the existing model, semantic and runtime proofs pass. */
const char *
qi_select_feedback_check(QiSelectExecution *execution, const QiSelectRequest *request,
						 const QiSelectCandidate *candidate, const QiBenefitWindow *profile)
{
	QiSelectFeedbackObservation *observation = &execution->feedback;
	QiSelectFeedbackKey *key = &observation->key;
	const uint64 *axis = execution->workload.axis;
	QiSelectFeedbackEntry *entry;
	QiSelectFeedbackEntry *available;
	uint64		now;

	observation->candidate = false;
	observation->active = false;
	observation->probe = false;
	if (!in_scope(request, candidate))
		return NULL;

	/* The provider and calibration have just passed exact build checks. */
	key->provider = execution->provider;
	key->calibration = execution->calibration;
	key->window = profile;
	key->valid_from = execution->calibration->valid_from;
	key->expires_at = execution->calibration->expires_at;
	key->profile = *profile;
	key->plan_fingerprint = candidate->plan_fingerprint;
	key->native_structure = axis[QI_BENEFIT_NATIVE_STRUCTURE];
	key->provider_structure = axis[QI_BENEFIT_PROVIDER_STRUCTURE];
	key->runtime_identity = axis[QI_BENEFIT_RUNTIME_IDENTITY];
	key->execution_class = axis[QI_BENEFIT_PROVIDER_EXECUTION_CLASS];
	key->role = request->role;
	key->session_role = request->session_role;
	key->context = request->context;
	key->isolation_level = request->isolation_level;
	key->invocation = request->invocation;
	key->monitor_profile = execution->monitor_profile;
	observation->generation = feedback_generation;
	if (!feedback_sample(execution, &now))
		return "slow_clock_invalid";
	/* Preserve this pre-vote sample in the shared preparation budget. */
	execution->budget_elapsed_ns = now - execution->budget_started_ns;
	entry = find_entry(&observation->key, now, &available);
	if (entry == NULL && available == NULL)
		return "slow_state_full";
	if (entry != NULL && entry->suppressed)
	{
		if (entry->probes >= QI_FEEDBACK_MAX_PROBES)
			return "slow_requalification";
		if (!elapsed_at_least(now, entry->retry_from_ns, QI_FEEDBACK_COOLDOWN_NS))
			return "slow_recent";
		observation->probe = true;
	}
	observation->candidate = true;
	return NULL;
}

/* An attempted recovery needs the existing budget as well as all other gates. */
const char *
qi_select_feedback_admitted(QiSelectExecution *execution)
{
	QiSelectFeedbackObservation *observation = &execution->feedback;
	uint64		now;

	if (!observation->candidate)
		return NULL;
	if (observation->generation != feedback_generation ||
		!feedback_sample(execution, &now))
		return "slow_clock_invalid";
	/* The final sample cannot extend the already admitted allowance. */
	execution->budget_elapsed_ns = now - execution->budget_started_ns;
	if (execution->budget_elapsed_ns >= execution->budget_limit_ns)
	{
		execution->budget_expired = true;
		execution->budget_terminal = true;
		return "provider_budget";
	}
	if (observation->probe)
	{
		QiSelectFeedbackEntry *available;
		QiSelectFeedbackEntry *entry = find_entry(&observation->key, now, &available);

		if (entry == NULL || !entry->suppressed)
		{
			feedback_clock_invalid = true;
			return "slow_clock_invalid";
		}
		if (entry->probes >= QI_FEEDBACK_MAX_PROBES)
			return "slow_requalification";
		if (!elapsed_at_least(now, entry->retry_from_ns, QI_FEEDBACK_COOLDOWN_NS))
			return "slow_recent";
		entry->probes++;
		entry->retry_from_ns = now;

		/* A refusal, error or incomplete execution supplies no credit. */
		observation->prior_healthy = entry->healthy;
		entry->healthy = 0;
	}
	observation->active = true;
	return NULL;
}

/*
 * Record only the first complete, successful materialized run. The server
 * duration starts with the existing preparation budget and is a lower bound
 * on the fitted client completion. It cannot establish current native benefit.
 */
void
qi_select_feedback_finish(QiSelectExecution *execution, bool complete)
{
	QiSelectFeedbackObservation *observation = &execution->feedback;
	QiSelectFeedbackEntry *entry;
	QiSelectFeedbackEntry *available;
	uint64		now;
	uint64		elapsed;
	uint64		high;

	if (!observation->active)
		return;
	observation->active = false;
	if (observation->generation != feedback_generation ||
		!feedback_sample(execution, &now))
		return;
	elapsed = now - execution->budget_started_ns;
	high = observation->key.profile.intervals.completion.duckdb_high_ns;
	if (!observation->probe && (!complete || elapsed <= high))
		return;
	entry = find_entry(&observation->key, now, &available);
	if (observation->probe)
	{
		if (entry != NULL && entry->suppressed)
		{
			entry->retry_from_ns = now;

			/*
			 * Require headroom and two consecutive healthy, fully checked
			 * probes.
			 */
			/* Round the 90-percent limit down without overflowing. */
			if (complete && elapsed <= high - (high / 10 + (high % 10 != 0)))
			{
				entry->healthy = observation->prior_healthy + 1;
				if (entry->healthy >= QI_FEEDBACK_HEALTHY_PROBES)
					entry->used = false;
			}
		}
		return;
	}
	if (entry == NULL)
	{
		if (available != NULL)
		{
			MemSet(available, 0, sizeof(*available));
			available->key = observation->key;
			available->first_slow_ns = now;
			available->used = true;
		}
	}
	else if (!entry->suppressed)
	{
		entry->suppressed = true;
		entry->retry_from_ns = now;
	}
}

void
qi_select_feedback_reset(void)
{
	MemSet(feedback_entries, 0, sizeof(feedback_entries));
	feedback_last_ns = 0;
	feedback_clock_invalid = false;
	feedback_generation++;
}
