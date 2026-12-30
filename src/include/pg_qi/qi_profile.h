/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#ifndef PG_QI_QI_PROFILE_H
#define PG_QI_QI_PROFILE_H

#include "postgres.h"

#include "fmgr.h"
#include "pg_qi/qi_profile_parser.h"
#include "datatype/timestamp.h"

typedef enum QiProfileReason
{
    QI_PROFILE_NOT_OBSERVED = 0,
    QI_PROFILE_MISSING,
    QI_PROFILE_OVERSIZE,
    QI_PROFILE_MALFORMED,
    QI_PROFILE_UNSUPPORTED_FORMAT,
    QI_PROFILE_CHECKSUM_MISMATCH,
    QI_PROFILE_INVALID_INTERVAL,
    QI_PROFILE_INVALID_LIMIT,
    QI_PROFILE_WRONG_POSTGRES_BUILD,
    QI_PROFILE_WRONG_PG_QI_BUILD,
    QI_PROFILE_WRONG_PROVIDER_BUILD,
    QI_PROFILE_WRONG_SITE_BUILD,
    QI_PROFILE_WRONG_VERSIONS,
    QI_PROFILE_NOT_YET_VALID,
    QI_PROFILE_EXPIRED,
    QI_PROFILE_PRESENT
} QiProfileReason;

typedef struct QiProfileEvidence
{
    QiProfileReason reason;
    bool profile_present;
    bool limits_verified;
    bool envelope_hypothetical;
    uint64 generation;
    uint64 install_sequence;
    uint64 expires_at_unix;
    uint32 fingerprint;
} QiProfileEvidence;

typedef struct QiProfileModel
{
    bool valid;
    uint64 install_sequence;
    uint32 fingerprint;
    uint64 memory_bytes;
    uint64 temp_bytes;
    uint32 threads;
    uint32 concurrency;
    uint64 fixed_overhead_us;
    uint64 postgres_ns_per_cost;
    uint64 scan_ns_per_kb;
    uint64 conversion_ns_per_row;
    uint64 output_ns_per_byte;
    uint64 p95_dispersion_us;
    uint32 margin_ppm;
} QiProfileModel;

extern void qi_profile_init_gucs(void);
extern QiProfileEvidence qi_profile_not_observed(void);
extern QiProfileEvidence qi_profile_observe(TimestampTz now);
extern QiProfileEvidence qi_profile_observe_model(TimestampTz now,
                                                  QiProfileModel *model);
extern const char *qi_profile_reason_name(QiProfileReason reason);

#if PG_QI_TESTING
extern PGDLLEXPORT Datum qi_test_profile_contract(PG_FUNCTION_ARGS);
extern PGDLLEXPORT Datum qi_test_profile_parse(PG_FUNCTION_ARGS);
#endif

#endif /* PG_QI_QI_PROFILE_H */
