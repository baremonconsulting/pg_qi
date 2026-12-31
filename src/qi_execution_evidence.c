/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#include "postgres.h"

#include "common/hashfn.h"
#include "pg_qi/qi_stage_timing_internal.h"
#include "utils/timestamp.h"

void
qi_stage_clear_candidate(QiStageDecision *decision)
{
	decision->candidate_observed = false;
	decision->profile_observed = false;
	decision->cache_ppm = QI_STAGE_MISSING;
	decision->concurrency = QI_STAGE_MISSING;
	decision->workers = QI_STAGE_MISSING;
	decision->stats_confident = "na";
	decision->limits_verified = "na";
}


/* Hash bounded, already-attested registration labels, never SQL or values. */
static bool
qi_stage_hash_label(const char *label, uint64 *hash)
{
	size_t		length;

	if (label == NULL)
		label = "";
	length = strnlen(label, 257);
	if (length > 256)
		return false;
	*hash = hash_bytes_extended((const unsigned char *) label, (int) length, *hash);
	return true;
}

void
qi_stage_proposal(const QiSelectExecution *execution)
{
	QiStageRun *run = qi_stage_match(execution->desc);
	const QiSelectCalibration *site = execution->calibration;
	uint64		identity = 0;
	const char *labels[] = {site->postgres_build, site->pg_qi_build, site->provider_name,
		site->provider_build, site->engine_build, site->attestation,
	site->pgss_build};

	if (run == NULL)
		return;
	qi_stage_clear_candidate(&run->decision);
	run->decision.stack_observed = true;
	for (int i = 0; i < lengthof(labels); i++)
		if (!qi_stage_hash_label(labels[i], &identity))
		{
			run->decision.stack_observed = false;
			break;
		}
	run->decision.calibration_stack_id = identity;
	run->decision.valid_from = site->valid_from >= 0 && !TIMESTAMP_NOT_FINITE(site->valid_from) ?
		(uint64) site->valid_from : QI_STAGE_MISSING;
	run->decision.expires_at = site->expires_at >= 0 && !TIMESTAMP_NOT_FINITE(site->expires_at) ?
		(uint64) site->expires_at : QI_STAGE_MISSING;
	run->decision.monitor = site->monitor_profile;
}

void
qi_stage_candidate(const QiSelectExecution *execution, const QiSelectCandidate *candidate,
				   const QiBenefitWindow *profile)
{
	QiStageRun *run = qi_stage_match(execution->desc);
	const QiBenefitWorkload *workload = &execution->workload;

	if (run == NULL)
		return;
	run->decision.candidate_observed = true;
	run->decision.plan_fingerprint = candidate->plan_fingerprint;
	run->decision.native_structure = workload->axis[QI_BENEFIT_NATIVE_STRUCTURE];
	run->decision.provider_structure = workload->axis[QI_BENEFIT_PROVIDER_STRUCTURE];
	run->decision.runtime_identity = workload->axis[QI_BENEFIT_RUNTIME_IDENTITY];
	run->decision.profile_id = 0;
	run->decision.profile_observed = profile != NULL && qi_stage_hash_label(profile->evidence_id, &run->decision.profile_id);
	run->decision.cache_ppm = workload->axis[QI_BENEFIT_CACHE_RESIDENT_PPM];
	run->decision.concurrency = workload->axis[QI_BENEFIT_CONCURRENT_QUERIES];
	run->decision.workers = workload->axis[QI_BENEFIT_PROVIDER_WORKERS];
	run->decision.stats_confident = workload->stats_confident ? "on" : "off";
	run->decision.limits_verified = workload->limits_verified ? "on" : "off";
}


/* Called at publication of the receipt, before a logging hook can run. */
void
qi_stage_receipt(const QiSelectExecution *execution, uint64 sequence,
				 const char *invocation, const char *protocol)
{
	QiStageRun *run = qi_stage_match(execution->desc);
	QiStageDecision *decision;

	if (run == NULL)
		return;
	run->legacy_receipt_sequence = sequence;
	decision = &run->decision;

	/*
	 * A portalled decision can be reported to the client for the first time
	 * after it was evaluated by a nested or earlier run. Its V1 sequence is
	 * fresh, but its decision and scans have no fresh ExecutorRun provenance.
	 */
	if (sequence == 0 || strcmp(decision->state, "continuation") == 0)
		return;
	decision->state = "decision";
	decision->receipt_sequence = sequence;
	decision->engine = qi_stage_engine(execution->receipt.committed ?
									   execution->provider->engine : execution->native_engine);
	decision->reason = execution->reason;
	decision->eligible = execution->eligible ? "pass" : "unknown";
	decision->safe = execution->safe ? "pass" : "unknown";
	decision->beneficial = execution->benefit == QI_GATE_PASS ? "pass" :
		execution->benefit == QI_GATE_VETO ? "veto" :
		execution->benefit == QI_GATE_UNKNOWN ? "unknown" : "not_evaluated";
	decision->scans = execution->receipt.initialized_scans;
	decision->proposals = execution->proposals;
	decision->receipt_plan = execution->plan_fingerprint;
	decision->invocation = invocation;
	decision->protocol = protocol;
	decision->delivery = !execution->receipt.committed ? "native" :
		execution->delivery == QI_SELECT_STREAMING ? "streaming" : "materialized";
}

void
qi_stage_failure(const QueryDesc *desc, const char *reason)
{
	QiStageRun *run = qi_stage_match(desc);

	if (run != NULL)
		run->failure_reason = reason;
}

/* The actual-run namespace has its own lazily initialized incarnation. A
 * random-source failure cannot change the shadow snapshot store's lifetime. */
static const char *
qi_stage_incarnation(void)
{
	static char incarnation[33];
	static bool attempted;
	static const char digits[] = "0123456789abcdef";
	unsigned char bytes[16];

	if (!attempted)
	{
		attempted = true;
		if (pg_strong_random(bytes, sizeof(bytes)))
			for (int i = 0; i < lengthof(bytes); i++)
			{
				incarnation[i * 2] = digits[bytes[i] >> 4];
				incarnation[i * 2 + 1] = digits[bytes[i] & 15];
			}
	}
	return incarnation[0] != '\0' ? incarnation : NULL;
}

static const char *
qi_stage_identity_value(uint64 value, bool observed, char buffer[32])
{
	if (!observed)
		return "na";
	snprintf(buffer, 32, UINT64_FORMAT, value);
	return buffer;
}


/* Only this fixed-size, value-only projection survives the hook. */
bool
qi_stage_render(QiStageRun *run, int sqlstate, uint64 elapsed, char *destination, Size size)
{
	QiStageDecision *decision = &run->decision;
	const char *incarnation = qi_stage_incarnation();
	char		values[36][32];
	const char *rerun = run->fallback_reason == NULL ? "no" : !run->executor_started ?
		"not_started" : run->executor_completed && sqlstate == 0 ? "completed" : "incomplete";
	int			length;

	if (incarnation == NULL)
		return false;
	if (sqlstate != 0)
	{
		decision->state = "failed";
		decision->reason = run->failure_reason != NULL ? run->failure_reason : "na";
		decision->receipt_sequence = 0;
		decision->engine = "na";
		decision->delivery = "na";
		decision->eligible = "na";
		decision->safe = "na";
		decision->beneficial = "na";
		decision->scans = QI_STAGE_MISSING;
		decision->receipt_plan = 0;
		decision->invocation = "na";
		decision->protocol = "na";
	}
	/* Sample absence and a real zero-duration phase are different facts. */
#define QI_ID(v, observed, i) qi_stage_identity_value((v), (observed), values[i])
#define QI_VALUE(v, i) qi_stage_value((v), values[i])
#define QI_TIME(v, i) QI_VALUE(run->clock_valid ? (v) : QI_STAGE_MISSING, i)
	length = snprintf(destination, size,
					  "version=2;cid=%s;g=" UINT64_FORMAT ";run=" UINT64_FORMAT
					  ";source=executor_run;state=%s;sqlstate=%s;receipt_sequence=" UINT64_FORMAT
					  ";engine=%s;reason=%s;delivery=%s;eligible=%s;safe=%s;beneficial=%s;provider_scans=%s;proposals=%s;invocation=%s;protocol=%s;receipt_plan=%s"
					  ";query_id=%s;native_plan=%s;provider_plan=%s;plan_fingerprint=%s;native_structure=%s;provider_structure=%s"
					  ";runtime_identity=%s;calibration_stack_id=%s;profile_id=%s;valid_from_us=%s;expires_at_us=%s;monitor=%s"
					  ";cache_ppm=%s;concurrency=%s;workers=%s;stats_confident=%s;limits_verified=%s"
					  ";wall_start_us=" INT64_FORMAT ";clock=%s;planner_ns=%s;decision_ns=%s;route_end_ns=%s"
					  ";executor_start_ns=%s;executor_end_ns=%s;restore_start_ns=%s;first_row_ns=%s;run_ns=%s"
					  ";adopt_calls=" UINT64_FORMAT ";adopt_start_ns=%s;adopt_end_ns=%s;adopt_total_ns=%s"
					  ";cleanup_calls=" UINT64_FORMAT ";cleanup_start_ns=%s;cleanup_end_ns=%s;cleanup_total_ns=%s"
					  ";failed_attempt_ns=%s;fallback_reason=%s;native_rerun=%s;provider_ns=%s;transport_ns=%s;materialise_ns=%s;delivery_ns=%s",
					  incarnation, run->generation, run->run_id, decision->state,
					  sqlstate == 0 ? "00000" : unpack_sql_state(sqlstate), decision->receipt_sequence,
					  decision->engine, decision->reason, decision->delivery, decision->eligible, decision->safe,
					  decision->beneficial, QI_VALUE(decision->scans, 0), QI_VALUE(decision->proposals, 1),
					  decision->invocation, decision->protocol, QI_ID(decision->receipt_plan, decision->receipt_plan != 0, 34),
					  QI_ID(run->query_id, run->query_id != 0, 2),
					  run->native_plan_present ? "redacted" : "na", decision->candidate_observed ? "redacted" : "na",
					  QI_ID(decision->plan_fingerprint, decision->candidate_observed, 3), QI_ID(decision->native_structure, decision->candidate_observed, 4),
					  QI_ID(decision->provider_structure, decision->candidate_observed, 5), QI_ID(decision->runtime_identity, decision->candidate_observed, 6),
					  QI_ID(decision->calibration_stack_id, decision->stack_observed, 7), QI_ID(decision->profile_id, decision->profile_observed, 8),
					  QI_VALUE(decision->valid_from, 9), QI_VALUE(decision->expires_at, 10), QI_VALUE(decision->monitor, 11),
					  QI_VALUE(decision->cache_ppm, 12), QI_VALUE(decision->concurrency, 13), QI_VALUE(decision->workers, 14),
					  decision->stats_confident, decision->limits_verified, (int64) run->wall_start,
					  run->clock_valid ? "monotonic" : "unavailable", QI_TIME(run->plan_ns, 15),
					  QI_TIME(run->decision_ns, 16), QI_TIME(run->route_ns, 17), QI_TIME(run->executor_start_ns, 18),
					  QI_TIME(run->executor_end_ns, 19), QI_TIME(run->restore_start_ns, 20), QI_TIME(run->first_row_ns, 21),
					  QI_TIME(elapsed, 22), run->adopt_calls, QI_TIME(run->adopt_start_ns, 23),
					  QI_TIME(run->adopt_end_ns, 24), QI_TIME(!run->adopt_incomplete && run->adopt_end_ns != QI_STAGE_MISSING ? run->adopt_total_ns : QI_STAGE_MISSING, 25),
					  run->cleanup_calls, QI_TIME(run->cleanup_start_ns, 26), QI_TIME(run->cleanup_end_ns, 27),
					  QI_TIME(!run->cleanup_incomplete && run->cleanup_end_ns != QI_STAGE_MISSING ? run->cleanup_total_ns : QI_STAGE_MISSING, 28),
					  QI_TIME(run->failed_attempt_ns, 29), run->fallback_reason != NULL ? run->fallback_reason : "na", rerun,
					  QI_TIME(run->provider_seen[QI_SELECT_STAGE_PROVIDER] ? run->provider[QI_SELECT_STAGE_PROVIDER] : QI_STAGE_MISSING, 30),
					  QI_TIME(run->provider_seen[QI_SELECT_STAGE_TRANSPORT] ? run->provider[QI_SELECT_STAGE_TRANSPORT] : QI_STAGE_MISSING, 31),
					  QI_TIME(run->provider_seen[QI_SELECT_STAGE_MATERIALISE] ? run->provider[QI_SELECT_STAGE_MATERIALISE] : QI_STAGE_MISSING, 32),
					  QI_TIME(run->delivery_seen ? run->delivery_ns : QI_STAGE_MISSING, 33));
#undef QI_TIME
#undef QI_VALUE
#undef QI_ID
	return length >= 0 && (Size) length < size;
}
