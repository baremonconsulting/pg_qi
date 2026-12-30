/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 *
 * The server configuration a measured site admits. It depends only on its
 * arguments and on the SITE_* limits that windows.h defines, so a unit test
 * can check it without a server.
 */
#ifndef PG_QI_SITE_SCOPE_H
#define PG_QI_SITE_SCOPE_H

#include <stdbool.h>

/*
 * The connection limit is an upper bound: a server that allows no more
 * connections than the measured one is inside the scope. The load itself is
 * not taken from the setting; for each request the site attests the client
 * connections of the whole server on the concurrency axis, and a confirmed
 * window must hold that value.
 */
static inline bool
site_configuration_in_scope(bool read_only, int max_connections, int work_mem_kb,
                            bool address_limit_known, unsigned long long address_limit)
{
    return read_only && max_connections <= SITE_MAX_CONNECTIONS && work_mem_kb == SITE_WORK_MEM &&
        address_limit_known && address_limit == SITE_RLIMIT_AS;
}

/*
 * PQ-91: a delegated read runs as one long in-memory CPU burst. When the client
 * sessions already occupy every CPU the server may use, that burst holds a CPU
 * that the other sessions' short reads need, so the site keeps the native plan.
 * Delegation stays possible while at least one CPU is left over. An unknown CPU
 * count or a server without a client session never has a spare CPU.
 */
static inline bool
site_has_spare_cpu(int connected, int available_cpus)
{
    return connected >= 1 && available_cpus >= 1 && connected < available_cpus;
}

#endif /* PG_QI_SITE_SCOPE_H */
