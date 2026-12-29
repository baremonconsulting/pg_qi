/* PQ-88: the server configurations that the measured site admits. */

#define SITE_MAX_CONNECTIONS 5
#define SITE_WORK_MEM 4096
#define SITE_RLIMIT_AS 3221225472ULL

#include "site_scope.h"

#include <sched.h>
#include <stdio.h>

/* Substitute only the adapter's system call in this standalone fixture. */
static cpu_set_t test_mask;
static int test_status;
static unsigned int test_calls;
static bool test_args_valid;

static int
test_sched_getaffinity(pid_t pid, size_t cpusetsize, cpu_set_t *cpus)
{
    test_calls++;
    test_args_valid = pid == 0 && cpusetsize == sizeof(*cpus);
    if (!test_args_valid || test_status != 0)
        return -1;
    *cpus = test_mask;
    return 0;
}

#define sched_getaffinity test_sched_getaffinity
#include "site_affinity.h"
#undef sched_getaffinity

typedef struct ScopeCase
{
    const char *name;
    bool read_only;
    int max_connections;
    int work_mem_kb;
    bool address_limit_known;
    unsigned long long address_limit;
    bool admitted;
} ScopeCase;

int
main(void)
{
    static const ScopeCase cases[] = {
        /* The QIB-06 runner starts each cell with max_connections = clients + 1. */
        {"four-session server", true, 5, 4096, true, 3221225472ULL, true},
        {"one-session server", true, 2, 4096, true, 3221225472ULL, true},
        {"fewer slots than any measurement needed", true, 1, 4096, true, 3221225472ULL, true},
        {"more connection slots than measured", true, 6, 4096, true, 3221225472ULL, false},
        {"read-write transaction", false, 2, 4096, true, 3221225472ULL, false},
        {"other work_mem", true, 2, 8192, true, 3221225472ULL, false},
        {"unknown address-space limit", true, 2, 4096, false, 0, false},
        {"other address-space limit", true, 2, 4096, true, 4294967296ULL, false},
    };

    for (size_t i = 0; i < sizeof(cases) / sizeof(cases[0]); i++)
    {
        const ScopeCase *test = &cases[i];
        bool admitted = site_configuration_in_scope(test->read_only, test->max_connections, test->work_mem_kb,
                                                    test->address_limit_known, test->address_limit);

        if (admitted != test->admitted)
        {
            printf("scope case %zu (%s): admitted=%d, expected %d\n", i + 1, test->name, admitted, test->admitted);
            return (int) i + 1;
        }
    }
    /* PQ-91: no delegation while the client sessions occupy every CPU the server may use. */
    static const struct
    {
        const char *name;
        int connected;
        int available_cpus;
        bool spare;
    } loads[] = {
        {"one session on four CPUs", 1, 4, true},
        {"three sessions on four CPUs", 3, 4, true},
        {"four sessions on four CPUs", 4, 4, false},
        {"five sessions on four CPUs", 5, 4, false},
        {"four sessions on six CPUs", 4, 6, true},
        {"one session on one CPU", 1, 1, false},
        {"unknown CPU count", 1, 0, false},
        {"no client session", 0, 4, false},
    };

    for (size_t i = 0; i < sizeof(loads) / sizeof(loads[0]); i++)
    {
        bool spare = site_has_spare_cpu(loads[i].connected, loads[i].available_cpus);

        if (spare != loads[i].spare)
        {
            printf("load case %zu (%s): spare=%d, expected %d\n", i + 1, loads[i].name, spare, loads[i].spare);
            return 100 + (int) i + 1;
        }
    }
    /* Exercise the actual affinity adapter with a known mask and an unavailable mask. */
    static const struct
    {
        const char *name;
        int status;
        size_t mask_cpus;
        int connected;
        int expected_cpus;
        bool spare;
    } affinities[] = {
        {"known mask with spare CPU", 0, 4, 3, 4, true},
        {"known full mask", 0, 4, 4, 4, false},
        {"one CPU", 0, 1, 1, 1, false},
        {"empty mask", 0, 0, 1, 0, false},
        {"unavailable affinity", -1, 4, 1, 0, false},
    };

    for (size_t i = 0; i < sizeof(affinities) / sizeof(affinities[0]); i++)
    {
        int available;
        bool spare;
        cpu_set_t observed;

        CPU_ZERO(&test_mask);
        for (size_t cpu = 0; cpu < affinities[i].mask_cpus; cpu++)
            CPU_SET(cpu * 2, &test_mask);
        test_status = affinities[i].status;
        test_calls = 0;
        test_args_valid = false;

        available = site_observe_affinity(&observed);
        spare = site_has_spare_cpu(affinities[i].connected, available);
        if (test_calls != 1 || !test_args_valid ||
            available != affinities[i].expected_cpus || spare != affinities[i].spare)
        {
            printf("affinity case %zu (%s): CPUs=%d, expected %d; spare=%d, expected %d\n",
                   i + 1, affinities[i].name, available, affinities[i].expected_cpus,
                   spare, affinities[i].spare);
            return 200 + (int) i + 1;
        }
    }
    static const int expected[] = {0, 2, 4, 6};
    static const int other[] = {0, 2, 4, 7};
    static const int duplicate[] = {0, 2, 2, 6};
    static const int invalid[] = {-1, 2, 4, 6};
    static const int out_of_range[] = {0, 2, 4, CPU_SETSIZE};
    cpu_set_t observed;

    CPU_ZERO(&observed);
    for (size_t i = 0; i < sizeof(expected) / sizeof(expected[0]); ++i)
        CPU_SET(expected[i], &observed);
    if (!site_matches_affinity(&observed, 4, expected, 4) ||
        site_matches_affinity(&observed, 4, other, 4) ||
        site_matches_affinity(&observed, 4, duplicate, 4) ||
        site_matches_affinity(&observed, 4, invalid, 4) ||
        site_matches_affinity(&observed, 4, out_of_range, 4) ||
        site_matches_affinity(&observed, 0, expected, 4) ||
        site_matches_affinity(&observed, 4, expected, 3))
    {
        printf("exact affinity match failed\n");
        return 301;
    }
    puts("PQ-88 site scope contract PASS");
    puts("PQ-91 CPU affinity adapter contract PASS");
    return 0;
}
