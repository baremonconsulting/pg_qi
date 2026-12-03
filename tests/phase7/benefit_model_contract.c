/* Deterministic contract and boundary harness for PQ7-11. */

#include "pg_qi/qi_benefit_model.h"

#include <limits.h>
#include <stdio.h>
#include <string.h>

static uint64_t random_state = UINT64_C(0x6a09e667f3bcc909);

static uint64_t
next_random(void)
{
    random_state ^= random_state << 7;
    random_state ^= random_state >> 9;
    return random_state;
}

static QiBenefitModelInput
base_input(void)
{
    QiBenefitModelInput input = {0};

    input.postgres_cost_floor = 10000;
    input.relpages = 100;
    input.block_kb = 8;
    input.scan_rows_ceil = 1000;
    input.scan_width = 8;
    input.reltuples_ceil = 1000;
    input.output_rows_ceil = 1;
    input.output_width = 8;
    input.fixed_overhead_us = 1000;
    input.postgres_ns_per_cost = 1000;
    input.scan_ns_per_kb = 100;
    input.conversion_ns_per_row = 10;
    input.output_ns_per_byte = 1;
    input.p95_dispersion_us = 500;
    input.threads = 4;
    input.concurrency = 2;
    input.margin_ppm = 100000;
    input.stats_confident = true;
    input.limits_verified = true;
    return input;
}

static bool
check_calibrated_windows(void)
{
    QiBenefitWindow windows[2] = {{
        .version = QI_BENEFIT_WORKLOAD_VERSION,
        .evidence_id = "warm-idle",
        .training_samples = 64,
        .validation_samples = 64,
        .minimum_coverage_ppm = 900000,
        .confidence_ppm = 950000,
        .intervals = {
            .first_row = {3000, 4000, 900, 1200},
            .completion = {8000, 9000, 2000, 5000},
            .absolute_margin_ns = 100,
            .margin_ppm = 100000
        },
    }};
    QiBenefitWorkload workload = {.stats_confident = true, .limits_verified = true};
    const QiBenefitWindow *evidence = NULL;

    for (size_t axis = 0; axis < QI_BENEFIT_AXIS_COUNT; axis++)
        windows[0].upper[axis] = UINT64_MAX;
    for (size_t axis = 0; axis < QI_BENEFIT_AXIS_COUNT; axis++)
        if (qi_benefit_axis_is_categorical(axis))
        {
            workload.axis[axis] = 1;
            windows[0].lower[axis] = windows[0].upper[axis] = 1;
        }
    windows[0].lower[QI_BENEFIT_CACHE_RESIDENT_PPM] = 900000;
    windows[0].upper[QI_BENEFIT_CONCURRENT_QUERIES] = 1;
    windows[0].upper[QI_BENEFIT_RESULT_BYTES] = 16384;
    windows[1] = windows[0];
    windows[1].evidence_id = "warm-contended";
    windows[1].lower[QI_BENEFIT_CONCURRENT_QUERIES] = 2;
    windows[1].upper[QI_BENEFIT_CONCURRENT_QUERIES] = 4;
    windows[1].intervals.completion.duckdb_low_ns = 8500;
    windows[1].intervals.completion.duckdb_high_ns = 11000;
    workload.axis[QI_BENEFIT_CACHE_RESIDENT_PPM] = 990000;
    workload.axis[QI_BENEFIT_CONCURRENT_QUERIES] = 1;
    workload.axis[QI_BENEFIT_RESULT_BYTES] = 8192;
    if (qi_benefit_model_evaluate_windows(windows, 2, &workload, &evidence).state != QI_BENEFIT_PASS ||
        evidence == NULL || strcmp(evidence->evidence_id, "warm-idle") != 0)
        return false;
    windows[0].upper[QI_BENEFIT_PROVIDER_STRUCTURE] = 2;
    if (qi_benefit_model_evaluate_windows(windows, 2, &workload, &evidence).reason != QI_BENEFIT_PROFILE_UNKNOWN ||
        evidence != NULL)
        return false;
    windows[0].upper[QI_BENEFIT_PROVIDER_STRUCTURE] = 1;
    workload.axis[QI_BENEFIT_PROVIDER_EXECUTION_CLASS] = 0;
    if (qi_benefit_model_evaluate_windows(windows, 2, &workload, &evidence).reason != QI_BENEFIT_INPUT_INVALID)
        return false;
    workload.axis[QI_BENEFIT_PROVIDER_EXECUTION_CLASS] = 2;
    if (qi_benefit_model_evaluate_windows(windows, 2, &workload, &evidence).reason != QI_BENEFIT_PROFILE_UNKNOWN)
        return false;
    windows[0].lower[QI_BENEFIT_PROVIDER_EXECUTION_CLASS] = 2;
    windows[0].upper[QI_BENEFIT_PROVIDER_EXECUTION_CLASS] = 2;
    if (qi_benefit_model_evaluate_windows(windows, 2, &workload, &evidence).state != QI_BENEFIT_PASS ||
        evidence != &windows[0])
        return false;
    windows[0].lower[QI_BENEFIT_PROVIDER_EXECUTION_CLASS] = 1;
    windows[0].upper[QI_BENEFIT_PROVIDER_EXECUTION_CLASS] = 1;
    workload.axis[QI_BENEFIT_PROVIDER_EXECUTION_CLASS] = 1;
    windows[0].upper[QI_BENEFIT_INVOCATION] = 3;
    workload.axis[QI_BENEFIT_INVOCATION] = 2;
    if (qi_benefit_model_evaluate_windows(windows, 2, &workload, &evidence).reason != QI_BENEFIT_PROFILE_UNKNOWN)
        return false;
    windows[0].upper[QI_BENEFIT_INVOCATION] = 1;
    workload.axis[QI_BENEFIT_INVOCATION] = 1;
    workload.axis[QI_BENEFIT_NATIVE_STRUCTURE] = 2;
    if (qi_benefit_model_evaluate_windows(windows, 2, &workload, &evidence).reason != QI_BENEFIT_PROFILE_UNKNOWN)
        return false;
    workload.axis[QI_BENEFIT_NATIVE_STRUCTURE] = 1;
    workload.axis[QI_BENEFIT_CONCURRENT_QUERIES] = 4;
    if (qi_benefit_model_evaluate_windows(windows, 2, &workload, &evidence).state != QI_BENEFIT_VETO ||
        evidence == NULL || strcmp(evidence->evidence_id, "warm-contended") != 0)
        return false;
    workload.axis[QI_BENEFIT_CONCURRENT_QUERIES] = 1;
    workload.axis[QI_BENEFIT_CACHE_RESIDENT_PPM] = 500000;
    if (qi_benefit_model_evaluate_windows(windows, 2, &workload, &evidence).reason != QI_BENEFIT_PROFILE_UNKNOWN ||
        evidence != NULL)
        return false;
    workload.axis[QI_BENEFIT_CACHE_RESIDENT_PPM] = 990000;
    workload.axis[QI_BENEFIT_FETCH_ROWS] = 10;
    if (qi_benefit_model_evaluate_windows(windows, 2, &workload, &evidence).reason != QI_BENEFIT_PROFILE_UNKNOWN)
        return false;
    workload.axis[QI_BENEFIT_FETCH_ROWS] = 0;
    windows[0].validation_misses = 10;
    if (qi_benefit_model_evaluate_windows(windows, 2, &workload, &evidence).reason != QI_BENEFIT_PROFILE_UNKNOWN)
        return false;
    windows[0].validation_misses = 0;
    windows[0].validation_samples = 1;
    if (qi_benefit_model_evaluate_windows(windows, 2, &workload, &evidence).reason != QI_BENEFIT_PROFILE_UNKNOWN)
        return false;
    windows[0].validation_samples = 64;
    windows[0].confidence_ppm = 500000;
    if (qi_benefit_model_evaluate_windows(windows, 2, &workload, &evidence).reason != QI_BENEFIT_PROFILE_UNKNOWN)
        return false;
    windows[0].confidence_ppm = 950000;
    workload.stats_confident = false;
    return qi_benefit_model_evaluate_windows(windows, 2, &workload, &evidence).reason ==
        QI_BENEFIT_STATS_UNCONFIDENT;
}

static bool
check_calibrated_envelope(void)
{
    QiBenefitEnvelope envelope = {
        .first_row = {3000, 4000, 900, 1200},
        .completion = {8000, 9000, 2000, 5000},
        .absolute_margin_ns = 100,
        .margin_ppm = 100000,
        .calibrated = true,
        .stats_confident = true,
        .limits_verified = true
    };
    QiBenefitResult result = qi_benefit_model_evaluate_envelope(&envelope);

    if (result.state != QI_BENEFIT_PASS || result.reason != QI_BENEFIT_FAVOURABLE ||
        result.postgres_ns_low != 8000 || result.duckdb_ns_high != 5000)
        return false;
    envelope.has_partial = true;
    envelope.partial = (QiBenefitLatencyBounds) {4500, 5000, 4600, 4900};
    result = qi_benefit_model_evaluate_envelope(&envelope);
    if (result.state != QI_BENEFIT_VETO || result.reason != QI_BENEFIT_UNFAVOURABLE)
        return false;
    envelope.partial = (QiBenefitLatencyBounds) {4500, 5000, 1300, 2000};
    result = qi_benefit_model_evaluate_envelope(&envelope);
    if (result.state != QI_BENEFIT_PASS)
        return false;
    envelope.has_partial = false;
    envelope.stats_confident = false;
    result = qi_benefit_model_evaluate_envelope(&envelope);
    if (result.state != QI_BENEFIT_UNKNOWN || result.reason != QI_BENEFIT_STATS_UNCONFIDENT)
        return false;
    envelope.stats_confident = true;
    envelope.limits_verified = false;
    result = qi_benefit_model_evaluate_envelope(&envelope);
    if (result.state != QI_BENEFIT_UNKNOWN || result.reason != QI_BENEFIT_LIMITS_UNVERIFIED)
        return false;
    envelope.completion.duckdb_low_ns = 8200;
    envelope.completion.duckdb_high_ns = 9100;
    result = qi_benefit_model_evaluate_envelope(&envelope);
    if (result.state != QI_BENEFIT_VETO || result.reason != QI_BENEFIT_UNFAVOURABLE)
        return false;
    envelope.completion.duckdb_low_ns = 2000;
    envelope.completion.duckdb_high_ns = 5000;
    envelope.first_row.duckdb_low_ns = 3500;
    envelope.first_row.duckdb_high_ns = 5000;
    result = qi_benefit_model_evaluate_envelope(&envelope);
    if (result.state != QI_BENEFIT_VETO || result.reason != QI_BENEFIT_UNFAVOURABLE)
        return false;
    envelope.limits_verified = true;
    envelope.first_row.duckdb_low_ns = 1300;
    result = qi_benefit_model_evaluate_envelope(&envelope);
    if (result.state != QI_BENEFIT_UNKNOWN || result.reason != QI_BENEFIT_WITHIN_MARGIN)
        return false;
    envelope.calibrated = false;
    result = qi_benefit_model_evaluate_envelope(&envelope);
    if (result.state != QI_BENEFIT_UNKNOWN || result.reason != QI_BENEFIT_PROFILE_UNKNOWN)
        return false;
    envelope.calibrated = true;
    envelope.first_row.duckdb_high_ns = UINT64_MAX;
    result = qi_benefit_model_evaluate_envelope(&envelope);
    if (result.state != QI_BENEFIT_UNKNOWN || result.reason != QI_BENEFIT_ARITHMETIC_OVERFLOW)
        return false;
    envelope.first_row.duckdb_high_ns = 0;
    result = qi_benefit_model_evaluate_envelope(&envelope);
    if (result.state != QI_BENEFIT_UNKNOWN || result.reason != QI_BENEFIT_INPUT_INVALID)
        return false;
    envelope.first_row = (QiBenefitLatencyBounds) {10000, 15000, 900, 1200};
    result = qi_benefit_model_evaluate_envelope(&envelope);
    return result.state == QI_BENEFIT_UNKNOWN && result.reason == QI_BENEFIT_INPUT_INVALID;
}

int
main(void)
{
    QiBenefitModelInput input = base_input();
    QiBenefitResult result = qi_benefit_model_evaluate(&input);
    uint64_t two_threads;
    unsigned int iteration;

    if (result.state != QI_BENEFIT_PASS ||
        result.reason != QI_BENEFIT_FAVOURABLE)
        return 1;
    two_threads = result.duckdb_ns_high;
    input.concurrency = 4;
    result = qi_benefit_model_evaluate(&input);
    if (result.state != QI_BENEFIT_PASS ||
        result.duckdb_ns_high != two_threads)
        return 2;
    input = base_input();
    input.postgres_cost_floor = 100;
    result = qi_benefit_model_evaluate(&input);
    if (result.state != QI_BENEFIT_UNKNOWN ||
        result.reason != QI_BENEFIT_UNFAVOURABLE)
        return 3;
    input = base_input();
    input.stats_confident = false;
    result = qi_benefit_model_evaluate(&input);
    if (result.state != QI_BENEFIT_UNKNOWN ||
        result.reason != QI_BENEFIT_STATS_UNCONFIDENT)
        return 4;
    input = base_input();
    input.limits_verified = false;
    result = qi_benefit_model_evaluate(&input);
    if (result.state != QI_BENEFIT_UNKNOWN ||
        result.reason != QI_BENEFIT_LIMITS_UNVERIFIED)
        return 5;
    input = base_input();
    input.relpages = UINT64_MAX;
    result = qi_benefit_model_evaluate(&input);
    if (result.state != QI_BENEFIT_UNKNOWN ||
        result.reason != QI_BENEFIT_ARITHMETIC_OVERFLOW)
        return 6;
    input = base_input();
    input.threads = 0;
    result = qi_benefit_model_evaluate(&input);
    if (result.state != QI_BENEFIT_UNKNOWN ||
        result.reason != QI_BENEFIT_INPUT_INVALID)
        return 7;
    input = base_input();
    input.postgres_cost_floor = 2500;
    input.margin_ppm = 500000;
    result = qi_benefit_model_evaluate(&input);
    if (result.state != QI_BENEFIT_UNKNOWN ||
        result.reason != QI_BENEFIT_WITHIN_MARGIN)
        return 8;
    input = base_input();
    input.margin_ppm = 1000001;
    result = qi_benefit_model_evaluate(&input);
    if (result.state != QI_BENEFIT_UNKNOWN ||
        result.reason != QI_BENEFIT_INPUT_INVALID)
        return 9;
    input = base_input();
    input.margin_ppm = 1000000;
    result = qi_benefit_model_evaluate(&input);
    if (result.state == QI_BENEFIT_PASS)
        return 10;
    input = base_input();
    input.concurrency = 8;
    result = qi_benefit_model_evaluate(&input);
    if (result.duckdb_ns_high <= two_threads)
        return 11;
    if (!check_calibrated_envelope() || !check_calibrated_windows())
        return 15;
    for (iteration = 0; iteration < 100000U; iteration++)
    {
        QiBenefitModelInput random_input = base_input();
        QiBenefitResult first;
        QiBenefitResult second;

        random_input.postgres_cost_floor = next_random();
        random_input.relpages = next_random();
        random_input.scan_rows_ceil = next_random();
        random_input.scan_width = next_random();
        random_input.reltuples_ceil = next_random();
        random_input.output_rows_ceil = next_random();
        random_input.output_width = next_random();
        random_input.fixed_overhead_us = next_random();
        random_input.postgres_ns_per_cost = next_random();
        random_input.scan_ns_per_kb = next_random();
        random_input.conversion_ns_per_row = next_random();
        random_input.output_ns_per_byte = next_random();
        random_input.p95_dispersion_us = next_random();
        random_input.threads = (uint32_t) next_random();
        random_input.concurrency = (uint32_t) next_random();
        random_input.margin_ppm = (uint32_t) next_random();
        random_input.stats_confident = (next_random() & 1U) != 0;
        random_input.limits_verified = (next_random() & 1U) != 0;
        first = qi_benefit_model_evaluate(&random_input);
        second = qi_benefit_model_evaluate(&random_input);
        if (memcmp(&first, &second, sizeof(first)) != 0)
            return 12;
        if ((!random_input.stats_confident ||
             !random_input.limits_verified) &&
            first.state == QI_BENEFIT_PASS)
            return 13;
        if (first.state == QI_BENEFIT_VETO)
            return 14;
    }
    puts("PQ-40 benefit model contract PASS");
    return 0;
}
