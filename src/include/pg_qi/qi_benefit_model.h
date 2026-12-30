/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#ifndef PG_QI_QI_BENEFIT_MODEL_H
#define PG_QI_QI_BENEFIT_MODEL_H

#include <stdbool.h>
#include <stdint.h>

#define QI_BENEFIT_PPM UINT64_C(1000000)

typedef enum QiBenefitState
{
    QI_BENEFIT_NOT_EVALUATED = 0,
    QI_BENEFIT_UNKNOWN,
    QI_BENEFIT_PASS,
    QI_BENEFIT_VETO
} QiBenefitState;

typedef enum QiBenefitReason
{
    QI_BENEFIT_NOT_OBSERVED = 0,
    QI_BENEFIT_PLAN_UNKNOWN,
    QI_BENEFIT_PROFILE_UNKNOWN,
    QI_BENEFIT_INPUT_INVALID,
    QI_BENEFIT_ARITHMETIC_OVERFLOW,
    QI_BENEFIT_STATS_UNCONFIDENT,
    QI_BENEFIT_LIMITS_UNVERIFIED,
    QI_BENEFIT_WITHIN_MARGIN,
    QI_BENEFIT_FAVOURABLE,
    QI_BENEFIT_UNFAVOURABLE,
    QI_BENEFIT_SPILL_ESTIMATE_UNKNOWN,
    QI_BENEFIT_SPILL_RESOURCES_UNVERIFIED,
    QI_BENEFIT_MARGIN_UNVALIDATED,
    QI_BENEFIT_PROFILE_AMBIGUOUS
} QiBenefitReason;

typedef struct QiBenefitModelInput
{
    uint64_t postgres_cost_floor;
    uint64_t relpages;
    uint64_t block_kb;
    uint64_t scan_rows_ceil;
    uint64_t scan_width;
    uint64_t reltuples_ceil;
    uint64_t output_rows_ceil;
    uint64_t output_width;
    uint64_t fixed_overhead_us;
    uint64_t postgres_ns_per_cost;
    uint64_t scan_ns_per_kb;
    uint64_t conversion_ns_per_row;
    uint64_t output_ns_per_byte;
    uint64_t p95_dispersion_us;
    uint32_t threads;
    uint32_t concurrency;
    uint32_t margin_ppm;
    bool stats_confident;
    bool limits_verified;
} QiBenefitModelInput;

typedef struct QiBenefitResult
{
    QiBenefitState state;
    QiBenefitReason reason;
    uint64_t postgres_ns_low;
    uint64_t duckdb_ns_high;
    uint64_t absolute_margin_ns;
} QiBenefitResult;

typedef struct QiBenefitLatencyBounds
{
    uint64_t postgres_low_ns;
    uint64_t postgres_high_ns;
    uint64_t duckdb_low_ns;
    uint64_t duckdb_high_ns;
} QiBenefitLatencyBounds;

/*
 * One verified workload and profile envelope supplies the latency bounds. The
 * caller incorporates proposal, Bind, execution and conversion in the bounds.
 * Limits describe the live resource guarantee needed for a pass. A veto may
 * use independently calibrated bounds before obtaining that guarantee.
 */
typedef struct QiBenefitEnvelope
{
    QiBenefitLatencyBounds first_row;
    QiBenefitLatencyBounds completion;
    uint64_t absolute_margin_ns;
    uint32_t margin_ppm;
    bool calibrated;
    bool stats_confident;
    bool limits_verified;
    bool has_partial;
    QiBenefitLatencyBounds partial;
} QiBenefitEnvelope;

#define QI_BENEFIT_WORKLOAD_VERSION 5U
#define QI_BENEFIT_MIN_COVERAGE_PPM 800000U
#define QI_BENEFIT_MIN_CONFIDENCE_PPM 900000U
#define QI_BENEFIT_MIN_MARGIN_CONFIDENCE_PPM 950000U

/*
 * Independent paired evidence for one latency measure. Each pair ran the native
 * plan and the provider on the same input, outside the fitting sample. A win is
 * a pair whose provider latency plus the absolute margin is below the native
 * latency less the relative margin, with the margins of the window's intervals.
 */
typedef struct QiBenefitHeldOut
{
    uint32_t pairs;
    uint32_t wins;
} QiBenefitHeldOut;

typedef enum QiBenefitWorkloadAxis
{
    QI_BENEFIT_NATIVE_STARTUP_MILLICOST,
    QI_BENEFIT_NATIVE_TOTAL_MILLICOST,
    QI_BENEFIT_NATIVE_ROWS,
    QI_BENEFIT_PROVIDER_ROWS,
    QI_BENEFIT_SOURCE_ROWS,
    QI_BENEFIT_SOURCE_BYTES,
    QI_BENEFIT_RESULT_BYTES,
    QI_BENEFIT_PROVIDER_OPERATORS,
    QI_BENEFIT_CACHE_RESIDENT_PPM,
    QI_BENEFIT_CONCURRENT_QUERIES,
    QI_BENEFIT_MEMORY_BYTES,
    QI_BENEFIT_SPILL_BYTES,
    QI_BENEFIT_PROVIDER_WORKERS,
    QI_BENEFIT_FETCH_ROWS,
    QI_BENEFIT_DELIVERY,
    QI_BENEFIT_INVOCATION,
    QI_BENEFIT_PROPOSAL_NS,
    QI_BENEFIT_NATIVE_STRUCTURE,
    QI_BENEFIT_PROVIDER_STRUCTURE,
    QI_BENEFIT_RUNTIME_IDENTITY,
    QI_BENEFIT_OUTPUT_FORMATS,
    QI_BENEFIT_PROVIDER_EXECUTION_CLASS,
    QI_BENEFIT_AXIS_COUNT
} QiBenefitWorkloadAxis;

static inline bool
qi_benefit_axis_is_categorical(unsigned int axis)
{
    return axis == QI_BENEFIT_DELIVERY || axis == QI_BENEFIT_INVOCATION ||
        (axis >= QI_BENEFIT_NATIVE_STRUCTURE && axis <= QI_BENEFIT_PROVIDER_EXECUTION_CLASS);
}

typedef struct QiBenefitWorkload
{
    uint64_t axis[QI_BENEFIT_AXIS_COUNT];
    /* Independently proven applicability of the calibration's data and statistics. */
    bool stats_confident;
    bool limits_verified;
} QiBenefitWorkload;

/*
 * Latency intervals cover the whole measured workload region, including
 * proposal and transport. Validation uses independent held-out observations:
 * their coverage of the intervals and, for every measure that the envelope
 * compares (first row, completion and, when calibrated, the partial fetch),
 * how many held-out pairs met the intervals' saving. A pass needs more than
 * half of the pairs of each measure to win, by a one-sided exact sign test at
 * the margin confidence.
 * The enclosing site registration binds this evidence to deployed binaries.
 */
typedef struct QiBenefitWindow
{
    unsigned int version;
    const char *evidence_id;
    uint64_t lower[QI_BENEFIT_AXIS_COUNT];
    uint64_t upper[QI_BENEFIT_AXIS_COUNT];
    uint32_t training_samples;
    uint32_t validation_samples;
    uint32_t validation_misses;
    uint32_t minimum_coverage_ppm;
    uint32_t confidence_ppm;
    QiBenefitEnvelope intervals;
    uint32_t margin_confidence_ppm;
    QiBenefitHeldOut first_row_margin;
    QiBenefitHeldOut completion_margin;
    QiBenefitHeldOut partial_margin;
} QiBenefitWindow;

extern QiBenefitResult qi_benefit_model_evaluate(
    const QiBenefitModelInput *input);
extern QiBenefitResult qi_benefit_model_evaluate_envelope(
    const QiBenefitEnvelope *envelope);
extern QiBenefitResult qi_benefit_model_evaluate_windows(
    const QiBenefitWindow *windows, unsigned int window_count,
    const QiBenefitWorkload *workload, const QiBenefitWindow **evidence);
extern const char *qi_benefit_reason_name(QiBenefitReason reason);

#endif /* PG_QI_QI_BENEFIT_MODEL_H */
