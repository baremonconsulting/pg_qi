/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: Apache-2.0
 *
 * Linux CPU-affinity adapter for the measured site (PQ-91).
 */
#ifndef PG_QI_SITE_AFFINITY_H
#define PG_QI_SITE_AFFINITY_H

#include <sched.h>
#include <stdbool.h>
#include <stddef.h>

/* An unverified affinity mask cannot establish spare CPU capacity. */
static inline int
site_observe_affinity(cpu_set_t *cpus)
{
	CPU_ZERO(cpus);
	if (sched_getaffinity(0, sizeof(*cpus), cpus) != 0)
		return 0;

	return CPU_COUNT(cpus);
}

/* A confirmed window admits only the exact affinity used to fit it. */
static inline bool
site_matches_affinity(const cpu_set_t *actual, int count,
					  const int *expected, size_t expected_count)
{
	if (count <= 0 || (size_t) count != expected_count)
		return false;

	for (size_t i = 0; i < expected_count; i++)
	{
		int cpu = expected[i];

		if (cpu < 0 || cpu >= CPU_SETSIZE || (i > 0 && cpu <= expected[i - 1]) ||
			!CPU_ISSET(cpu, actual))
			return false;
	}
	return true;
}

#endif /* PG_QI_SITE_AFFINITY_H */
