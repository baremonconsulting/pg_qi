/* PQ-88: the server configurations that the measured site admits. */

#define SITE_MAX_CONNECTIONS 5
#define SITE_WORK_MEM 4096
#define SITE_RLIMIT_AS 3221225472ULL

#include "site_scope.h"

#include <stdio.h>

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
    puts("PQ-88 site scope contract PASS");
    return 0;
}
