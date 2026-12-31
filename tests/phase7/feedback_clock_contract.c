/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 *
 * Link the actual feedback, clock, budget and calibration code. Only the
 * external clock reads and fixed PostgreSQL timing/timeout state are
 * substituted.
 */
#include "postgres.h"

#include "pg_qi/qi_select_route_budget_internal.h"
#include "pg_qi/qi_select_route_feedback_internal.h"
#include "pg_qi/qi_select_route_site_internal.h"
#include "pg_qi/qi_stage_timing.h"
#include "portability/instr_time.h"
#include "utils/timeout.h"
#include "utils/timestamp.h"

#undef fprintf
#undef printf
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>

#define SECOND UINT64CONST(1000000000)

#ifdef PG_INSTR_SYSTEM_CLOCK
/* Standalone PostgreSQL 19 instrumentation state for linked stage code. */
uint64		ticks_per_ns_scaled = 0;
uint64		max_ticks_no_overflow = 0;
bool		timing_initialized = true;
bool		timing_tsc_enabled = false;
#endif

static struct timespec clock_value;
static bool clock_missing;
static TimestampTz wall_time;

static const QiSelectProvider provider_a = {.build = "build-a"};
static const QiSelectProvider provider_b = {.build = "build-b"};
static const QiBenefitWindow window_a = {
	.version = QI_BENEFIT_WORKLOAD_VERSION,
	.evidence_id = "sealed-window-a",
	.intervals = {.completion = {.duckdb_high_ns = SECOND,.postgres_high_ns = 3 * SECOND}}
};
static const QiBenefitWindow window_b = {
	.version = QI_BENEFIT_WORKLOAD_VERSION,
	.evidence_id = "sealed-window-b",
	.intervals = {.completion = {.duckdb_high_ns = SECOND,.postgres_high_ns = 3 * SECOND}}
};
static const QiSelectCalibration calibration_a = {
	.valid_from = 0,.expires_at = 110000000,
	.windows = &window_a,.window_count = 1
};
static const QiSelectCalibration calibration_b = {
	.valid_from = 0,.expires_at = 200000000,
	.windows = &window_b,.window_count = 1
};

static DestReceiver destination =
{
	.mydest = DestRemote
};
static QueryDesc query =
{
	.dest = &destination
};
static const QiSelectRequest request = {
	.executor = &query,
	.context = QI_SELECT_TOP_LEVEL | QI_SELECT_READ_ONLY | QI_SELECT_TEXT,
	.direction = ForwardScanDirection,
	.invocation = QI_SELECT_INVOKE_SIMPLE,
	.role = 10,.session_role = 10
};

typedef struct FeedbackCase
{
	const QiSelectProvider *provider;
	const QiSelectCalibration *calibration;
	const QiBenefitWindow *window;
	uint64		runtime_identity;
	uint64		plan;
} FeedbackCase;

static const FeedbackCase key_a = {&provider_a, &calibration_a, &window_a, 101, 42};
static const FeedbackCase key_b = {&provider_b, &calibration_b, &window_b, 202, 43};

typedef struct Attempt
{
	QiSelectExecution execution;
	QiSelectProposal proposal;
	QiSelectCandidate candidate;
	const FeedbackCase *key;
} Attempt;

static void
require(bool condition, const char *label)
{
	if (!condition)
	{
		fprintf(stderr, "FAIL: %s\n", label);
		exit(1);
	}
}

static void
expect_reason(const char *actual, const char *expected, const char *label)
{
	if ((actual == NULL) != (expected == NULL) ||
		(actual != NULL && strcmp(actual, expected) != 0))
	{
		fprintf(stderr, "FAIL: %s: expected %s, observed %s\n", label,
				expected == NULL ? "allowed" : expected,
				actual == NULL ? "allowed" : actual);
		exit(1);
	}
}

/* The Linux linker wraps only this test executable's clock_gettime calls. */
int			__wrap_clock_gettime(clockid_t clockid, struct timespec *result);
int
__wrap_clock_gettime(clockid_t clockid, struct timespec *result)
{
	require(clockid == CLOCK_MONOTONIC, "qualified sampler uses the monotonic clock");
	if (clock_missing)
	{
		errno = EIO;
		return -1;
	}
	*result = clock_value;
	return 0;
}

TimestampTz
GetCurrentTimestamp(void)
{
	return wall_time;
}

bool
get_timeout_active(TimeoutId id)
{
	return false;
}

TimestampTz
get_timeout_finish_time(TimeoutId id)
{
	abort();
}

void
ExceptionalCondition(const char *condition, const char *file, int line)
{
	fprintf(stderr, "%s:%d: %s\n", file, line, condition);
	abort();
}

static void
set_clock(uint64 stamp)
{
	clock_missing = false;
	clock_value.tv_sec = (time_t) (stamp / SECOND);
	clock_value.tv_nsec = (long) (stamp % SECOND);
}

static uint64
stamp(void)
{
	return (uint64) clock_value.tv_sec * SECOND + (uint64) clock_value.tv_nsec;
}

static void
reset_at(uint64 now)
{
	qi_select_feedback_reset();
	wall_time = 100000000;
	set_clock(now);
}

static void
initialize(Attempt *attempt, const FeedbackCase *key)
{
	memset(attempt, 0, sizeof(*attempt));
	attempt->key = key;
	attempt->execution.provider = key->provider;
	attempt->execution.calibration = key->calibration;
	attempt->execution.workload.axis[QI_BENEFIT_RUNTIME_IDENTITY] = key->runtime_identity;
	attempt->proposal.execution = &attempt->execution;
	attempt->candidate.delivery = QI_SELECT_MATERIALIZED;
	attempt->candidate.plan_fingerprint = key->plan;
}

static const char *
check(Attempt *attempt, const FeedbackCase *key)
{
	initialize(attempt, key);
	require(qi_select_calibration_current(key->calibration), "independent wall-clock calibration gate");
	require(qi_select_budget_start(&attempt->proposal), "preparation budget starts");
	require(qi_select_budget_proposal_start(&attempt->proposal), "proposal clock starts");
	require(qi_select_budget_proposal_elapsed(&attempt->proposal,
											  &attempt->execution.workload.axis[QI_BENEFIT_PROPOSAL_NS]),
			"proposal duration uses the checked budget clock");
	return qi_select_feedback_check(&attempt->execution, &request,
									&attempt->candidate, key->window);
}

static void
admit(Attempt *attempt)
{
	require(qi_select_budget_admit(&attempt->proposal, attempt->key->window,
								   QI_SELECT_MATERIALIZED), "unchanged private budget admits");
	expect_reason(qi_select_feedback_admitted(&attempt->execution), NULL, "feedback admission");
}

static void
complete(Attempt *attempt, uint64 elapsed, bool success)
{
	set_clock(attempt->execution.budget_started_ns + elapsed);
	qi_select_feedback_finish(&attempt->execution, success);
}

static void
run(const FeedbackCase *key, uint64 elapsed, bool success)
{
	Attempt		attempt;

	expect_reason(check(&attempt, key), NULL, "ordinary or recovery decision");
	admit(&attempt);
	complete(&attempt, elapsed, success);
}

static void
veto(const FeedbackCase *key, const char *reason, const char *label)
{
	Attempt		attempt;

	expect_reason(check(&attempt, key), reason, label);
}

static void
trigger(void)
{
	run(&key_a, 2 * SECOND, true);
	run(&key_a, 2 * SECOND, true);
	veto(&key_a, "slow_recent", "two slow successes suppress the same key");
}

static void
check_clock_source(void)
{
	uint64		actual;

	set_clock(10 * SECOND + 99);
	require(qi_stage_clock_try_ns(&actual) && actual == 10 * SECOND + 99,
			"valid sample has exact nanosecond value");
#ifdef PG_INSTR_SYSTEM_CLOCK
#if PG_INSTR_TSC_CLOCK
	/* The checked system clock must be independent of optional TSC use. */
	timing_tsc_enabled = true;
	require(qi_stage_clock_try_ns(&actual) && actual == 10 * SECOND + 99,
			"checked clock stays on system time when TSC is selected");
	timing_tsc_enabled = false;
	puts("PG19 checked clock independent of TSC PASS");
#endif
#endif
	clock_missing = true;
	require(!qi_stage_clock_try_ns(&actual) && actual == 0, "missing clock read");
	set_clock(0);
	require(!qi_stage_clock_try_ns(&actual) && actual == 0, "zero clock sample");
	clock_value.tv_sec = -1;
	require(!qi_stage_clock_try_ns(&actual), "negative clock seconds");
	set_clock(SECOND);
	clock_value.tv_nsec = -1;
	require(!qi_stage_clock_try_ns(&actual), "negative clock nanoseconds");
	clock_value.tv_nsec = 1000000000L;
	require(!qi_stage_clock_try_ns(&actual), "out-of-range clock nanoseconds");
	set_clock(PG_INT64_MAX);
	require(qi_stage_clock_try_ns(&actual) && actual == PG_INT64_MAX,
			"last signed-representable nanosecond");
	set_clock((uint64) PG_INT64_MAX + 1);
	require(!qi_stage_clock_try_ns(&actual), "unrepresentable clock sample");
	puts("checked monotonic source PASS");
}

static void
check_wall_independence(void)
{
	uint64		suppressed_at;

	reset_at(100 * SECOND);
	run(&key_a, 2 * SECOND, true);
	wall_time = 120000000;
	require(!qi_select_calibration_current(&calibration_a), "forward wall expiry still refuses A");
	run(&key_b, SECOND / 10, true);
	wall_time = 100000000;
	run(&key_a, 2 * SECOND, true);
	suppressed_at = stamp();
	veto(&key_a, "slow_recent", "first strike survives reversible wall expiry");

	wall_time = 120000000;
	run(&key_b, SECOND / 10, true);
	wall_time = 100000000;
	veto(&key_a, "slow_recent", "live suppression survives wall expiry and revival");
	set_clock(suppressed_at + 30 * SECOND - 1);
	wall_time = 109000000;
	veto(&key_a, "slow_recent", "forward wall shift cannot shorten cooldown");
	wall_time = 1;
	veto(&key_a, "slow_recent", "backward wall shift cannot shorten cooldown");
	set_clock(suppressed_at + 30 * SECOND);
	run(&key_a, SECOND / 10, true);
	veto(&key_a, "slow_recent", "one healthy trial preserves suppression");
	set_clock(stamp() + 30 * SECOND);
	run(&key_a, SECOND / 10, true);
	run(&key_a, SECOND / 10, true);
	reset_at(100 * SECOND);
	run(&key_a, 2 * SECOND, true);
	set_clock(stamp() + 60 * SECOND);
	wall_time = 1;
	run(&key_a, 2 * SECOND, true);
	run(&key_a, 2 * SECOND, true);
	veto(&key_a, "slow_recent", "first strike ages at the monotonic boundary");
	puts("first strike, reversible expiry, exact cooldown and recovery PASS");
}

static void
check_fractional_headroom(void)
{
	QiBenefitWindow window = window_a;
	QiSelectCalibration calibration = calibration_a;
	FeedbackCase key = key_a;
	const uint64 healthy = 9 * SECOND / 10;

	window.intervals.completion.duckdb_high_ns = SECOND + 1;
	calibration.windows = &window;
	key.calibration = &calibration;
	key.window = &window;
	reset_at(150 * SECOND);
	run(&key, 2 * SECOND, true);
	run(&key, 2 * SECOND, true);
	veto(&key, "slow_recent", "fractional headroom candidate is suppressed");

	/* The first probe exceeds exact ninety-percent headroom by one ns. */
	set_clock(stamp() + 30 * SECOND);
	run(&key, healthy + 1, true);
	set_clock(stamp() + 30 * SECOND);
	run(&key, healthy, true);
	veto(&key, "slow_recent", "fractional headroom does not credit the first probe");
	set_clock(stamp() + 30 * SECOND);
	run(&key, healthy, true);
	run(&key, SECOND / 10, true);
	puts("exact fractional recovery headroom PASS");
}

static void
check_latch_and_identity(void)
{
	FeedbackCase changed_seal = key_a;

	reset_at(200 * SECOND);
	trigger();
	for (unsigned int i = 0; i < 4; i++)
	{
		set_clock(stamp() + 30 * SECOND);
		run(&key_a, SECOND / 10, false);
	}
	veto(&key_a, "slow_requalification", "four failed trials latch suppression");
	wall_time = 120000000;
	run(&key_b, SECOND / 10, true);
	wall_time = 100000000;
	set_clock(stamp() + 60 * SECOND);
	veto(&key_a, "slow_requalification", "wall correction cannot erase exhausted trials");
	changed_seal.runtime_identity = 303;
	run(&changed_seal, SECOND / 10, true);
	veto(&key_a, "slow_requalification", "changed independent identity leaves the old key latched");
	qi_select_feedback_reset();
	run(&key_a, SECOND / 10, true);
	puts("exhaustion, independent build/seal and reset PASS");
}

static void
check_full_history(void)
{
	FeedbackCase key = key_a;

	reset_at(200 * SECOND);
	for (unsigned int i = 0; i < 16; i++)
	{
		key.plan = 100 + i;
		run(&key, 2 * SECOND, true);
		run(&key, 2 * SECOND, true);
	}
	wall_time = 120000000;
	veto(&key_b, "slow_state_full", "temporary expiry cannot evict suppressed entries");
	qi_select_feedback_reset();
	run(&key_b, SECOND / 10, true);
	puts("bounded history across reversible expiry PASS");
}

static void
check_invalid_feedback(void)
{
	Attempt		attempt;

	reset_at(300 * SECOND);
	initialize(&attempt, &key_a);
	require(qi_select_budget_start(&attempt.proposal), "valid budget before missing observation");
	clock_missing = true;
	expect_reason(qi_select_feedback_check(&attempt.execution, &request, &attempt.candidate, key_a.window),
				  "slow_clock_invalid", "missing feedback check sample refuses");
	set_clock(301 * SECOND);
	veto(&key_a, "slow_clock_invalid", "untrusted clock remains refused after restoration");

	reset_at(400 * SECOND);
	trigger();
	set_clock(stamp() + 30 * SECOND);
	expect_reason(check(&attempt, &key_a), NULL, "cooldown-qualified trial check");
	require(qi_select_budget_admit(&attempt.proposal, key_a.window, QI_SELECT_MATERIALIZED), "budget before invalid admission");
	clock_missing = true;
	expect_reason(qi_select_feedback_admitted(&attempt.execution), "slow_clock_invalid", "missing admission sample refuses");
	require(!attempt.execution.feedback.active, "invalid admission cannot start observation");
	set_clock(500 * SECOND);
	veto(&key_a, "slow_clock_invalid", "invalid admission cannot grant recovery credit");

	reset_at(600 * SECOND);
	trigger();
	set_clock(stamp() + 30 * SECOND);
	run(&key_a, SECOND / 10, true);
	set_clock(stamp() + 30 * SECOND);
	expect_reason(check(&attempt, &key_a), NULL, "second recovery candidate");
	set_clock(stamp() + SECOND / 100);
	admit(&attempt);
	set_clock(attempt.execution.budget_started_ns + SECOND / 200);
	qi_select_feedback_finish(&attempt.execution, true);
	set_clock(700 * SECOND);
	veto(&key_a, "slow_clock_invalid", "terminal regression above budget start cannot grant credit");
	veto(&key_b, "slow_clock_invalid", "backend clock validity applies to distinct contexts");

	reset_at(750 * SECOND);
	expect_reason(check(&attempt, &key_a), NULL, "ordinary candidate before missing completion");
	admit(&attempt);
	clock_missing = true;
	qi_select_feedback_finish(&attempt.execution, true);
	set_clock(751 * SECOND);
	veto(&key_a, "slow_clock_invalid", "missing ordinary completion also latches refusal");

	reset_at(775 * SECOND);
	expect_reason(check(&attempt, &key_a), NULL, "candidate before generation reset");
	require(qi_select_budget_admit(&attempt.proposal, key_a.window, QI_SELECT_MATERIALIZED), "budget before generation reset");
	qi_select_feedback_reset();
	expect_reason(qi_select_feedback_admitted(&attempt.execution), "slow_clock_invalid", "stale vote cannot admit after reset");
	run(&key_a, SECOND / 10, true);

	reset_at(800 * SECOND);
	expect_reason(check(&attempt, &key_a), NULL, "ordinary candidate before reset");
	admit(&attempt);
	qi_select_feedback_reset();
	clock_missing = true;
	qi_select_feedback_finish(&attempt.execution, true);
	set_clock(801 * SECOND);
	run(&key_a, SECOND / 10, true);
	puts("invalid check/admission/completion and stale generation PASS");
}

static void
check_budget_clock(void)
{
	Attempt		attempt;
	uint64		observed;

	reset_at(900 * SECOND);
	initialize(&attempt, &key_a);
	clock_missing = true;
	require(!qi_select_budget_start(&attempt.proposal), "missing budget start refuses");
	expect_reason(attempt.execution.reason, "provider_budget", "missing budget start reason");
	set_clock(901 * SECOND);
	initialize(&attempt, &key_a);
	require(qi_select_budget_start(&attempt.proposal), "valid budget starts");
	set_clock(stamp() + SECOND / 2);
	qi_select_budget_record_elapsed(&attempt.execution);
	require(attempt.execution.budget_elapsed_ns == SECOND / 2, "valid elapsed budget");
	set_clock(attempt.execution.budget_started_ns + SECOND / 4);
	qi_select_budget_record_elapsed(&attempt.execution);
	require(attempt.execution.budget_elapsed_ns == PG_UINT64_MAX, "regression above start invalidates budget");
	set_clock(attempt.execution.budget_started_ns + 3 * SECOND / 4);
	require(qi_select_budget_reached(&attempt.proposal), "later sample cannot restore invalid budget");

	reset_at(950 * SECOND);
	initialize(&attempt, &key_a);
	require(qi_select_budget_start(&attempt.proposal), "proposal measure budget starts");
	set_clock(stamp() + SECOND / 10);
	require(qi_select_budget_proposal_start(&attempt.proposal), "proposal start after preparation");
	set_clock(stamp() + SECOND / 5);
	require(qi_select_budget_proposal_elapsed(&attempt.proposal, &observed) && observed == SECOND / 5,
			"proposal axis excludes time before reservation");
	clock_missing = true;
	require(!qi_select_budget_proposal_elapsed(&attempt.proposal, &observed), "invalid proposal end refuses");
	expect_reason(attempt.execution.reason, "provider_budget", "proposal clock failure reason");
	set_clock(951 * SECOND);
	require(attempt.execution.budget_terminal && !qi_select_budget_proposal_start(&attempt.proposal),
			"later proposal cannot restore the invalid clock budget");

	reset_at(1000 * SECOND);
	expect_reason(check(&attempt, &key_a), NULL, "valid pre-vote check");
	require(qi_select_budget_admit(&attempt.proposal, key_a.window, QI_SELECT_MATERIALIZED), "budget before final feedback sample");
	set_clock(attempt.execution.budget_started_ns + SECOND);
	expect_reason(qi_select_feedback_admitted(&attempt.execution), "provider_budget", "last sample cannot extend approved budget");
	require(attempt.execution.budget_terminal && !attempt.execution.feedback.active, "expired admission stays native");
	puts("checked budget start, sticky elapsed and last admission bound PASS");
}

int
main(void)
{
	check_clock_source();
	check_wall_independence();
	check_fractional_headroom();
	check_latch_and_identity();
	check_full_history();
	check_invalid_feedback();
	check_budget_clock();
	reset_at((uint64) PG_INT64_MAX - 100 * SECOND);
	trigger();
	set_clock(stamp() + 30 * SECOND - 1);
	veto(&key_a, "slow_recent", "near-limit cooldown does not overflow");
	set_clock(stamp() + 1);
	run(&key_a, SECOND / 10, true);
	puts("feedback clock contract PASS");
	return 0;
}
