/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#ifndef PG_QI_STAGE_TIMING_INTERNAL_H
#define PG_QI_STAGE_TIMING_INTERNAL_H

#include "pg_qi/qi_stage_timing.h"
#include "pg_qi/qi_select_route_internal.h"

/* A value projection of the router's actual evidence. Never retain a plan,
 * provider, calibration, or proposal-memory pointer in the published record. */
typedef struct QiStageDecision
{
	const char *state;
	const char *engine;
	const char *reason;
	const char *delivery;
	const char *eligible;
	const char *safe;
	const char *beneficial;
	uint64		receipt_sequence;
	uint64		scans;
	uint64		proposals;
	uint64		receipt_plan;
	const char *invocation;
	const char *protocol;
	uint64		plan_fingerprint;
	uint64		native_structure;
	uint64		provider_structure;
	uint64		runtime_identity;
	uint64		calibration_stack_id;
	bool		stack_observed;
	bool		candidate_observed;
	bool		profile_observed;
	uint64		profile_id;
	uint64		valid_from;
	uint64		expires_at;
	uint64		cache_ppm;
	uint64		concurrency;
	uint64		workers;
	uint64		monitor;
	const char *stats_confident;
	const char *limits_verified;
} QiStageDecision;

struct QiStageRun
{
	DestReceiver wrapper;
	QueryDesc  *desc;
	DestReceiver *original;
	Oid			role;
	Oid			session_role;
	uint64		generation;
	uint64		run_id;
	uint64		query_id;
	uint64		legacy_receipt_sequence;
	bool		native_plan_present;
	TimestampTz wall_start;
	uint64		started_ns;
	uint64		last_stamp;
	uint64		plan_ns;
	uint64		decision_ns;
	uint64		route_ns;
	uint64		qualification_ns;
	uint64		executor_start_ns;
	uint64		executor_end_ns;
	uint64		restore_start_ns;
	uint64		first_row_ns;
	uint64		delivery_ns;
	uint64		provider[QI_SELECT_STAGE_COUNT];
	bool		provider_seen[QI_SELECT_STAGE_COUNT];
	uint64		adopt_calls;
	uint64		adopt_start_ns;
	uint64		adopt_end_ns;
	uint64		adopt_total_ns;
	uint64		cleanup_calls;
	uint64		cleanup_start_ns;
	uint64		cleanup_end_ns;
	uint64		cleanup_total_ns;
	uint64		failed_attempt_ns;
	QiStageDecision decision;
	bool		clock_valid;
	bool		delivery_seen;
	bool		adopt_incomplete;
	bool		cleanup_incomplete;
	bool		wrapped;
	const char *fallback_reason;
	bool		executor_started;
	bool		executor_completed;
	bool		finished;
	const char *failure_reason;
};


extern QiStageRun *qi_stage_match(const QueryDesc *desc) QI_SELECT_ROUTE_PRIVATE;
extern const char *qi_stage_engine(const char *engine) QI_SELECT_ROUTE_PRIVATE;
extern const char *qi_stage_value(uint64 value, char buffer[32]) QI_SELECT_ROUTE_PRIVATE;
extern void qi_stage_clear_candidate(QiStageDecision *decision) QI_SELECT_ROUTE_PRIVATE;
extern bool qi_stage_render(QiStageRun *run, int sqlstate, uint64 elapsed,
							char *destination, Size size) QI_SELECT_ROUTE_PRIVATE;

#endif
