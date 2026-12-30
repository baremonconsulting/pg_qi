/*
 * Copyright 2026 Baremon s.r.o.
 * SPDX-License-Identifier: AGPL-3.0-only
 */

#include "pg_qi/qi_benefit_model.h"

#include <limits.h>
#include <math.h>
#include <stddef.h>

static bool
qi_add(uint64_t a, uint64_t b, uint64_t *out)
{
    if (a > UINT64_MAX - b)
        return false;
    *out = a + b;
    return true;
}

static bool
qi_mul(uint64_t a, uint64_t b, uint64_t *out)
{
    if (a != 0 && b > UINT64_MAX / a)
        return false;
    *out = a * b;
    return true;
}

static bool
qi_ceil_div(uint64_t numerator, uint64_t denominator, uint64_t *out)
{
    uint64_t adjusted;

    if (denominator == 0 ||
        !qi_add(numerator, denominator - 1U, &adjusted))
        return false;
    *out = adjusted / denominator;
    return true;
}

static QiBenefitResult
qi_unknown(QiBenefitReason reason)
{
    QiBenefitResult result = {0};

    result.state = QI_BENEFIT_UNKNOWN;
    result.reason = reason;
    return result;
}

static QiBenefitResult
qi_computed_unknown(QiBenefitResult result, QiBenefitReason reason)
{
    result.state = QI_BENEFIT_UNKNOWN;
    result.reason = reason;
    return result;
}

static bool
qi_saving_exceeds_margin(uint64_t postgres_ns, uint64_t duckdb_ns,
                         uint64_t absolute_margin_ns, uint32_t margin_ppm,
                         bool *sufficient)
{
    uint64_t left;
    uint64_t right;

    if (!qi_add(duckdb_ns, absolute_margin_ns, &left) ||
        !qi_mul(left, QI_BENEFIT_PPM, &left) ||
        !qi_mul(postgres_ns, QI_BENEFIT_PPM - margin_ppm, &right))
        return false;
    *sufficient = left < right;
    return true;
}

QiBenefitResult
qi_benefit_model_evaluate_envelope(const QiBenefitEnvelope *envelope)
{
    const QiBenefitLatencyBounds *metrics[3];
    QiBenefitResult result = {0};
    bool proven = true;
    size_t metric;
    size_t metric_count;

    if (envelope == NULL || envelope->margin_ppm == 0 ||
        envelope->margin_ppm > QI_BENEFIT_PPM)
        return qi_unknown(QI_BENEFIT_INPUT_INVALID);
    if (!envelope->calibrated)
        return qi_unknown(QI_BENEFIT_PROFILE_UNKNOWN);
    if (!envelope->stats_confident)
        return qi_unknown(QI_BENEFIT_STATS_UNCONFIDENT);
    if (envelope->first_row.postgres_low_ns > envelope->completion.postgres_high_ns ||
        envelope->first_row.duckdb_low_ns > envelope->completion.duckdb_high_ns)
        return qi_unknown(QI_BENEFIT_INPUT_INVALID);

    result.postgres_ns_low = envelope->completion.postgres_low_ns;
    result.duckdb_ns_high = envelope->completion.duckdb_high_ns;
    result.absolute_margin_ns = envelope->absolute_margin_ns;
    metrics[0] = &envelope->first_row;
    metrics[1] = &envelope->completion;
    metrics[2] = &envelope->partial;
    metric_count = envelope->has_partial ? 3 : 2;
    if (envelope->has_partial &&
        (envelope->first_row.postgres_low_ns > envelope->partial.postgres_high_ns ||
         envelope->first_row.duckdb_low_ns > envelope->partial.duckdb_high_ns ||
         envelope->partial.postgres_low_ns > envelope->completion.postgres_high_ns ||
         envelope->partial.duckdb_low_ns > envelope->completion.duckdb_high_ns))
        return qi_computed_unknown(result, QI_BENEFIT_INPUT_INVALID);
    for (metric = 0; metric < metric_count; metric++)
    {
        const QiBenefitLatencyBounds *bounds = metrics[metric];

        if (bounds->postgres_low_ns > bounds->postgres_high_ns ||
            bounds->duckdb_low_ns > bounds->duckdb_high_ns)
            return qi_computed_unknown(result, QI_BENEFIT_INPUT_INVALID);
    }
    for (metric = 0; metric < metric_count; metric++)
    {
        const QiBenefitLatencyBounds *bounds = metrics[metric];
        bool possible;
        bool assured;

        if (!qi_saving_exceeds_margin(bounds->postgres_high_ns, bounds->duckdb_low_ns,
                                      envelope->absolute_margin_ns, envelope->margin_ppm,
                                      &possible))
            return qi_computed_unknown(result, QI_BENEFIT_ARITHMETIC_OVERFLOW);
        if (!possible)
        {
            result.state = QI_BENEFIT_VETO;
            result.reason = QI_BENEFIT_UNFAVOURABLE;
            return result;
        }
        if (!qi_saving_exceeds_margin(bounds->postgres_low_ns, bounds->duckdb_high_ns,
                                      envelope->absolute_margin_ns, envelope->margin_ppm,
                                      &assured))
            return qi_computed_unknown(result, QI_BENEFIT_ARITHMETIC_OVERFLOW);
        proven = proven && assured;
    }
    if (!envelope->limits_verified)
        return qi_computed_unknown(result, QI_BENEFIT_LIMITS_UNVERIFIED);
    if (!proven)
        return qi_computed_unknown(result, QI_BENEFIT_WITHIN_MARGIN);
    result.state = QI_BENEFIT_PASS;
    result.reason = QI_BENEFIT_FAVOURABLE;
    return result;
}

/*
 * One-sided exact binomial test of a claimed success rate: whether, at that
 * rate, at most `failures` failures in `trials` independent trials would be
 * less likely than the significance level that `confidence_ppm` leaves.
 */
static bool
qi_binomial_claim_verified(uint64_t trials, uint64_t failures, uint32_t claim_ppm, uint32_t confidence_ppm)
{
    long double success;
    long double significance;
    long double log_odds;
    long double log_term;
    long double probability = 0;
    uint64_t k;

    if (trials == 0 || failures > trials || claim_ppm == 0 || claim_ppm >= QI_BENEFIT_PPM ||
        confidence_ppm >= QI_BENEFIT_PPM || (trials - failures) * QI_BENEFIT_PPM < trials * claim_ppm)
        return false;

    success = (long double) claim_ppm / QI_BENEFIT_PPM;
    significance = (long double) (QI_BENEFIT_PPM - confidence_ppm) / QI_BENEFIT_PPM;
    log_odds = logl((1 - success) / success);
    log_term = trials * logl(success);
    for (k = 0; k <= failures; k++)
    {
        probability += expl(log_term);
        if (probability >= significance)
            return false;
        if (k < failures)
            log_term += logl((long double) (trials - k) / (k + 1)) + log_odds;
    }
    return true;
}

static bool
qi_window_coverage_verified(const QiBenefitWindow *window)
{
    return window->minimum_coverage_ppm >= QI_BENEFIT_MIN_COVERAGE_PPM &&
        window->confidence_ppm >= QI_BENEFIT_MIN_CONFIDENCE_PPM &&
        qi_binomial_claim_verified(window->validation_samples, window->validation_misses,
                                   window->minimum_coverage_ppm, window->confidence_ppm);
}

/*
 * The held-out pairs of one measure confirm the margin when a one-sided exact
 * sign test shows that more than half of such pairs win. Too few pairs to
 * reach the confidence, or none, leave the margin unvalidated.
 */
static QiBenefitReason
qi_heldout_margin(const QiBenefitHeldOut *heldout, uint32_t confidence_ppm)
{
    const uint32_t majority_ppm = QI_BENEFIT_PPM / 2;

    if (heldout->wins > heldout->pairs)
        return QI_BENEFIT_INPUT_INVALID;
    if (confidence_ppm < QI_BENEFIT_MIN_MARGIN_CONFIDENCE_PPM ||
        !qi_binomial_claim_verified(heldout->pairs, 0, majority_ppm, confidence_ppm))
        return QI_BENEFIT_MARGIN_UNVALIDATED;
    if (!qi_binomial_claim_verified(heldout->pairs, heldout->pairs - heldout->wins, majority_ppm, confidence_ppm))
        return QI_BENEFIT_WITHIN_MARGIN;
    return QI_BENEFIT_FAVOURABLE;
}

/* Every measure that the envelope compares needs its own confirmation. */
static QiBenefitReason
qi_window_margin_confirmed(const QiBenefitWindow *window)
{
    const QiBenefitHeldOut *measures[3] = {
        &window->first_row_margin, &window->completion_margin, &window->partial_margin
    };
    size_t count = window->intervals.has_partial ? 3 : 2;
    QiBenefitReason outcome = QI_BENEFIT_FAVOURABLE;
    size_t i;

    for (i = 0; i < count; i++)
    {
        QiBenefitReason reason = qi_heldout_margin(measures[i], window->margin_confidence_ppm);

        if (reason == QI_BENEFIT_INPUT_INVALID)
            return reason;
        if (reason == QI_BENEFIT_MARGIN_UNVALIDATED ||
            (reason == QI_BENEFIT_WITHIN_MARGIN && outcome == QI_BENEFIT_FAVOURABLE))
            outcome = reason;
    }
    return outcome;
}

static bool
qi_workload_in_window(const QiBenefitWindow *window, const QiBenefitWorkload *workload)
{
    size_t axis;

    for (axis = 0; axis < QI_BENEFIT_AXIS_COUNT; axis++)
        if ((qi_benefit_axis_is_categorical(axis) && window->lower[axis] != window->upper[axis]) ||
            workload->axis[axis] < window->lower[axis] || workload->axis[axis] > window->upper[axis])
            return false;
    return true;
}

QiBenefitResult
qi_benefit_model_evaluate_windows(const QiBenefitWindow *windows, unsigned int window_count,
                                  const QiBenefitWorkload *workload, const QiBenefitWindow **evidence)
{
    const QiBenefitWindow *matched = NULL;
    QiBenefitEnvelope intervals;
    QiBenefitResult result;
    QiBenefitReason margin;
    unsigned int i;

    *evidence = NULL;
    if (windows == NULL || workload == NULL ||
        workload->axis[QI_BENEFIT_CONCURRENT_QUERIES] == 0 ||
        workload->axis[QI_BENEFIT_NATIVE_STRUCTURE] == 0 ||
        workload->axis[QI_BENEFIT_PROVIDER_STRUCTURE] == 0 ||
        workload->axis[QI_BENEFIT_PROVIDER_EXECUTION_CLASS] == 0 ||
        workload->axis[QI_BENEFIT_RUNTIME_IDENTITY] == 0 ||
        workload->axis[QI_BENEFIT_CACHE_RESIDENT_PPM] > QI_BENEFIT_PPM)
        return qi_unknown(QI_BENEFIT_INPUT_INVALID);
    if (!workload->stats_confident)
        return qi_unknown(QI_BENEFIT_STATS_UNCONFIDENT);
    for (i = 0; i < window_count; i++)
    {
        const QiBenefitWindow *window = &windows[i];
        if (window->version != QI_BENEFIT_WORKLOAD_VERSION ||
            window->evidence_id == NULL || *window->evidence_id == '\0' ||
            window->training_samples == 0 ||
            (workload->axis[QI_BENEFIT_FETCH_ROWS] != 0 && !window->intervals.has_partial) ||
            !qi_workload_in_window(window, workload) ||
            !qi_window_coverage_verified(window))
            continue;
        if (matched != NULL)
            return qi_unknown(QI_BENEFIT_PROFILE_AMBIGUOUS);
        matched = window;
    }
    if (matched == NULL)
        return qi_unknown(QI_BENEFIT_PROFILE_UNKNOWN);
    *evidence = matched;
    intervals = matched->intervals;
    intervals.calibrated = true;
    intervals.stats_confident = workload->stats_confident;
    intervals.limits_verified = workload->limits_verified;
    result = qi_benefit_model_evaluate_envelope(&intervals);
    if (result.state != QI_BENEFIT_PASS)
        return result;
    /* Intervals alone are fitted on the training pairs; the saving must also hold on independent pairs. */
    margin = qi_window_margin_confirmed(matched);
    if (margin != QI_BENEFIT_FAVOURABLE)
        return qi_computed_unknown(result, margin);
    return result;
}

QiBenefitResult
qi_benefit_model_evaluate(const QiBenefitModelInput *input)
{
    QiBenefitResult result = {0};
    uint64_t page_kb;
    uint64_t tuple_bytes;
    uint64_t tuple_kb;
    uint64_t scan_kb;
    uint64_t conversion_rows;
    uint64_t scan_ns;
    uint64_t conversion_ns;
    uint64_t parallel_ns;
    uint64_t fixed_ns;
    uint64_t contention_factor;
    uint64_t output_bytes;
    uint64_t output_ns;
    bool sufficient;

    if (input == NULL || input->block_kb == 0 || input->threads == 0 ||
        input->concurrency == 0 || input->postgres_ns_per_cost == 0 ||
        input->margin_ppm == 0 || input->margin_ppm > QI_BENEFIT_PPM)
        return qi_unknown(QI_BENEFIT_INPUT_INVALID);
    if (!qi_mul(input->postgres_cost_floor,
                input->postgres_ns_per_cost, &result.postgres_ns_low) ||
        !qi_mul(input->relpages, input->block_kb, &page_kb) ||
        !qi_mul(input->scan_rows_ceil, input->scan_width, &tuple_bytes) ||
        !qi_ceil_div(tuple_bytes, 1024U, &tuple_kb))
        return qi_unknown(QI_BENEFIT_ARITHMETIC_OVERFLOW);
    scan_kb = page_kb > tuple_kb ? page_kb : tuple_kb;
    conversion_rows = input->scan_rows_ceil > input->reltuples_ceil
        ? input->scan_rows_ceil : input->reltuples_ceil;
    if (!qi_add(conversion_rows, input->output_rows_ceil,
                &conversion_rows) ||
        !qi_mul(scan_kb, input->scan_ns_per_kb, &scan_ns) ||
        !qi_mul(conversion_rows, input->conversion_ns_per_row,
                &conversion_ns) ||
        !qi_mul(input->output_rows_ceil, input->output_width,
                &output_bytes) ||
        !qi_mul(output_bytes, input->output_ns_per_byte, &output_ns) ||
        !qi_add(scan_ns, conversion_ns, &parallel_ns) ||
        !qi_add(parallel_ns, output_ns, &parallel_ns))
        return qi_unknown(QI_BENEFIT_ARITHMETIC_OVERFLOW);
    if (!qi_ceil_div(input->concurrency, input->threads,
                     &contention_factor) ||
        !qi_mul(parallel_ns, contention_factor, &output_ns) ||
        !qi_mul(input->fixed_overhead_us, 1000U, &fixed_ns) ||
        !qi_add(fixed_ns, output_ns, &result.duckdb_ns_high))
        return qi_unknown(QI_BENEFIT_ARITHMETIC_OVERFLOW);
    result.absolute_margin_ns = input->fixed_overhead_us >
        input->p95_dispersion_us ? input->fixed_overhead_us :
        input->p95_dispersion_us;
    if (!qi_add(result.absolute_margin_ns, 1U,
                &result.absolute_margin_ns) ||
        !qi_mul(result.absolute_margin_ns, 1000U,
                &result.absolute_margin_ns))
        return qi_unknown(QI_BENEFIT_ARITHMETIC_OVERFLOW);
    if (!input->stats_confident)
        return qi_computed_unknown(result, QI_BENEFIT_STATS_UNCONFIDENT);
    if (!input->limits_verified)
        return qi_computed_unknown(result, QI_BENEFIT_LIMITS_UNVERIFIED);
    if (result.duckdb_ns_high >= result.postgres_ns_low)
        return qi_computed_unknown(result, QI_BENEFIT_UNFAVOURABLE);
    if (!qi_saving_exceeds_margin(result.postgres_ns_low, result.duckdb_ns_high,
                                  result.absolute_margin_ns, input->margin_ppm,
                                  &sufficient))
        return qi_computed_unknown(result, QI_BENEFIT_ARITHMETIC_OVERFLOW);
    if (sufficient)
    {
        result.state = QI_BENEFIT_PASS;
        result.reason = QI_BENEFIT_FAVOURABLE;
    }
    else
    {
        result.state = QI_BENEFIT_UNKNOWN;
        result.reason = QI_BENEFIT_WITHIN_MARGIN;
    }
    return result;
}

const char *
qi_benefit_reason_name(QiBenefitReason reason)
{
    switch (reason)
    {
        case QI_BENEFIT_NOT_OBSERVED: return "not_observed";
        case QI_BENEFIT_PLAN_UNKNOWN: return "plan_unknown";
        case QI_BENEFIT_PROFILE_UNKNOWN: return "profile_unknown";
        case QI_BENEFIT_INPUT_INVALID: return "input_invalid";
        case QI_BENEFIT_ARITHMETIC_OVERFLOW: return "arithmetic_overflow";
        case QI_BENEFIT_STATS_UNCONFIDENT: return "stats_unconfident";
        case QI_BENEFIT_LIMITS_UNVERIFIED: return "limits_unverified";
        case QI_BENEFIT_WITHIN_MARGIN: return "within_margin";
        case QI_BENEFIT_FAVOURABLE: return "favourable";
        case QI_BENEFIT_UNFAVOURABLE: return "unfavourable";
        case QI_BENEFIT_SPILL_ESTIMATE_UNKNOWN: return "spill_estimate_unknown";
        case QI_BENEFIT_SPILL_RESOURCES_UNVERIFIED: return "spill_resources_unverified";
        case QI_BENEFIT_MARGIN_UNVALIDATED: return "margin_unvalidated";
        case QI_BENEFIT_PROFILE_AMBIGUOUS: return "profile_ambiguous";
    }
    return "invalid";
}
