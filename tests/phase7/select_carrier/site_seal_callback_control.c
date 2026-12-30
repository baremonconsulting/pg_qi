/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 *
 * Test-only translation unit. Interpose a controlled visibility-map outcome
 * on the measured site, leaving its production source and normal build intact.
 */
#include "postgres.h"

#include "access/visibilitymap.h"

static void control_visibilitymap_count(Relation table, BlockNumber *visible,
										BlockNumber *frozen);

#define visibilitymap_count control_visibilitymap_count
#include "qi_measured_site_original.c"
#undef visibilitymap_count

static void
control_visibilitymap_count(Relation table, BlockNumber *visible,
							BlockNumber *frozen)
{
	static bool controlled;
	const char *mode;
	TimestampTz deadline;

	visibilitymap_count(table, visible, frozen);
	if (!MyProc->isRegularBackend || controlled ||
		strcmp(GetConfigOption("application_name", false, false), "pg_qi_seal_reservation_control") != 0)
		return;
	controlled = true;
	if (capacity.held || pg_atomic_read_u32(cluster_capacity) != 0)
		elog(ERROR, "seal control ran after capacity acquisition");
	mode = getenv("PG_QI_SEAL_CONTROL_MODE");
	if (mode != NULL && strcmp(mode, "error") == 0)
	{
		elog(LOG, "measured seal reservation control: injected error");
		ereport(ERROR,
				(errcode(ERRCODE_QUERY_CANCELED),
				 errmsg("controlled measured seal reservation error")));
	}
	if (mode != NULL && strcmp(mode, "revoke") == 0)
		elog(LOG, "measured seal reservation control: waiting for revocation");
	else if (mode != NULL && strcmp(mode, "terminate") == 0)
		elog(LOG, "measured seal reservation control: waiting for backend termination");
	else
		elog(ERROR, "unknown measured seal reservation control");

	/* A separate lab client stops the guard or this isolated test backend. */
	deadline = TimestampTzPlusMilliseconds(GetCurrentTimestamp(), 15000);
	while (seal_is_ready())
	{
		if (GetCurrentTimestamp() >= deadline)
			elog(ERROR, "measured seal reservation control did not observe revocation");
		(void) WaitLatch(MyLatch, WL_LATCH_SET | WL_TIMEOUT | WL_EXIT_ON_PM_DEATH,
						 50L, PG_WAIT_EXTENSION);
		ResetLatch(MyLatch);
		CHECK_FOR_INTERRUPTS();
	}
}
