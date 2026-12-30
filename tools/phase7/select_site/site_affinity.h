/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 *
 * Linux CPU-affinity adapter for the measured site (PQ-91).
 */
#ifndef PG_QI_SITE_AFFINITY_H
#define PG_QI_SITE_AFFINITY_H

#include <sched.h>

/* An unverified affinity mask cannot establish spare CPU capacity. */
static inline int
site_available_cpus(void)
{
	cpu_set_t	cpus;

	if (sched_getaffinity(0, sizeof(cpus), &cpus) != 0)
		return 0;

	return CPU_COUNT(&cpus);
}

#endif /* PG_QI_SITE_AFFINITY_H */
