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
        .margin_confidence_ppm = 950000,
        .first_row_margin = {64, 64},
        .completion_margin = {64, 64},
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

/* A calibrated region whose intervals meet the margin, with held-out pairs for every measure. */
static QiBenefitWindow
margin_window(const char *name)
{
    QiBenefitWindow window = {
        .version = QI_BENEFIT_WORKLOAD_VERSION,
        .evidence_id = name,
        .training_samples = 12,
        .validation_samples = 18,
        .minimum_coverage_ppm = 800000,
        .confidence_ppm = 900000,
        .intervals = {
            .first_row = {3000, 4000, 900, 1200},
            .completion = {8000, 9000, 2000, 5000},
            .partial = {4500, 5000, 1300, 2000},
            .absolute_margin_ns = 100,
            .margin_ppm = 100000,
        },
        .margin_confidence_ppm = 950000,
        .first_row_margin = {18, 18},
        .completion_margin = {18, 18},
        .partial_margin = {18, 18},
    };

    for (size_t axis = 0; axis < QI_BENEFIT_AXIS_COUNT; axis++)
    {
        window.upper[axis] = UINT64_MAX;
        if (qi_benefit_axis_is_categorical(axis))
            window.lower[axis] = window.upper[axis] = 1;
    }
    window.upper[QI_BENEFIT_CONCURRENT_QUERIES] = 1;
    window.lower[QI_BENEFIT_CACHE_RESIDENT_PPM] = 900000;
    window.upper[QI_BENEFIT_CACHE_RESIDENT_PPM] = 1000000;
    window.upper[QI_BENEFIT_SPILL_BYTES] = 0;
    return window;
}

static QiBenefitWorkload
margin_workload(void)
{
    QiBenefitWorkload workload = {.stats_confident = true, .limits_verified = true};

    for (size_t axis = 0; axis < QI_BENEFIT_AXIS_COUNT; axis++)
        if (qi_benefit_axis_is_categorical(axis))
            workload.axis[axis] = 1;
    workload.axis[QI_BENEFIT_CONCURRENT_QUERIES] = 1;
    workload.axis[QI_BENEFIT_CACHE_RESIDENT_PPM] = 990000;
    return workload;
}

typedef struct MarginCase
{
    const char *name;
    QiBenefitHeldOut first_row;
    QiBenefitHeldOut completion;
    QiBenefitHeldOut partial;
    uint32_t confidence_ppm;
    bool has_partial;
    uint64_t fetch_rows;
    QiBenefitState state;
    QiBenefitReason reason;
} MarginCase;

/*
 * Exact one-sided sign test: whether more than half of the held-out pairs meet
 * the saving, with the confidence the window declares. Integer arithmetic keeps
 * the reference independent of the model's own computation.
 */
static bool
reference_majority_confirmed(uint64_t pairs, uint64_t wins, uint32_t confidence_ppm)
{
    uint64_t tail = 0;
    uint64_t choose = 1;

    if (pairs == 0 || wins > pairs)
        return false;
    for (uint64_t k = 0; k <= pairs; k++)
    {
        if (k >= wins)
            tail += choose;
        choose = choose * (pairs - k) / (k + 1);
    }
    return tail * QI_BENEFIT_PPM < (QI_BENEFIT_PPM - confidence_ppm) * (UINT64_C(1) << pairs);
}

/*
 * PQ-87: the benefit gate passes only when independent held-out pairs confirm
 * the saving for every latency measure the read needs. Returns 0, or the
 * number of the first case that failed.
 */
static int
check_validated_margin(void)
{
    static const MarginCase cases[] = {
        {"clear gain", {18, 18}, {18, 18}, {0, 0}, 950000, false, 0, QI_BENEFIT_PASS, QI_BENEFIT_FAVOURABLE},
        {"smallest confirmed majority", {18, 18}, {18, 13}, {0, 0}, 950000, false, 0,
         QI_BENEFIT_PASS, QI_BENEFIT_FAVOURABLE},
        {"near tie", {18, 18}, {18, 12}, {0, 0}, 950000, false, 0, QI_BENEFIT_UNKNOWN, QI_BENEFIT_WITHIN_MARGIN},
        {"noisy holdout", {18, 18}, {18, 9}, {0, 0}, 950000, false, 0, QI_BENEFIT_UNKNOWN, QI_BENEFIT_WITHIN_MARGIN},
        {"no held-out pairs", {18, 18}, {0, 0}, {0, 0}, 950000, false, 0,
         QI_BENEFIT_UNKNOWN, QI_BENEFIT_MARGIN_UNVALIDATED},
        {"too few pairs to confirm", {4, 4}, {4, 4}, {0, 0}, 950000, false, 0,
         QI_BENEFIT_UNKNOWN, QI_BENEFIT_MARGIN_UNVALIDATED},
        {"fewest pairs that can confirm", {5, 5}, {5, 5}, {0, 0}, 950000, false, 0,
         QI_BENEFIT_PASS, QI_BENEFIT_FAVOURABLE},
        {"more wins than pairs", {18, 18}, {18, 19}, {0, 0}, 950000, false, 0,
         QI_BENEFIT_UNKNOWN, QI_BENEFIT_INPUT_INVALID},
        {"confidence below the product minimum", {18, 18}, {18, 18}, {0, 0}, 900000, false, 0,
         QI_BENEFIT_UNKNOWN, QI_BENEFIT_MARGIN_UNVALIDATED},
        {"first-row demand near tie", {18, 12}, {18, 18}, {0, 0}, 950000, false, 0,
         QI_BENEFIT_UNKNOWN, QI_BENEFIT_WITHIN_MARGIN},
        {"partial demand without held-out pairs", {18, 18}, {18, 18}, {0, 0}, 950000, true, 10,
         QI_BENEFIT_UNKNOWN, QI_BENEFIT_MARGIN_UNVALIDATED},
        {"partial demand near tie", {18, 18}, {18, 18}, {18, 12}, 950000, true, 10,
         QI_BENEFIT_UNKNOWN, QI_BENEFIT_WITHIN_MARGIN},
        {"partial demand confirmed", {18, 18}, {18, 18}, {18, 18}, 950000, true, 10,
         QI_BENEFIT_PASS, QI_BENEFIT_FAVOURABLE},
        {"partial measure calibrated, complete demand", {18, 18}, {18, 18}, {0, 0}, 950000, true, 0,
         QI_BENEFIT_UNKNOWN, QI_BENEFIT_MARGIN_UNVALIDATED},
    };
    QiBenefitWindow windows[2];
    QiBenefitWorkload workload;
    const QiBenefitWindow *evidence;
    QiBenefitResult result;
    size_t i;

    for (i = 0; i < sizeof(cases) / sizeof(cases[0]); i++)
    {
        const MarginCase *test = &cases[i];

        windows[0] = margin_window(test->name);
        windows[0].first_row_margin = test->first_row;
        windows[0].completion_margin = test->completion;
        windows[0].partial_margin = test->partial;
        windows[0].margin_confidence_ppm = test->confidence_ppm;
        windows[0].intervals.has_partial = test->has_partial;
        workload = margin_workload();
        workload.axis[QI_BENEFIT_FETCH_ROWS] = test->fetch_rows;
        result = qi_benefit_model_evaluate_windows(windows, 1, &workload, &evidence);
        if (result.state != test->state || result.reason != test->reason || evidence != &windows[0])
        {
            printf("margin case %zu (%s): state %d reason %s\n", i + 1, test->name, (int) result.state,
                   qi_benefit_reason_name(result.reason));
            return (int) i + 1;
        }
    }

    /* Statistics, capacity and spill keep their vetoes whatever the held-out pairs show. */
    windows[0] = margin_window("vetoes");
    workload = margin_workload();
    workload.stats_confident = false;
    result = qi_benefit_model_evaluate_windows(windows, 1, &workload, &evidence);
    if (result.state != QI_BENEFIT_UNKNOWN || result.reason != QI_BENEFIT_STATS_UNCONFIDENT)
        return 101;
    workload = margin_workload();
    workload.limits_verified = false;
    result = qi_benefit_model_evaluate_windows(windows, 1, &workload, &evidence);
    if (result.state != QI_BENEFIT_UNKNOWN || result.reason != QI_BENEFIT_LIMITS_UNVERIFIED)
        return 102;
    workload = margin_workload();
    workload.axis[QI_BENEFIT_SPILL_BYTES] = 1;
    result = qi_benefit_model_evaluate_windows(windows, 1, &workload, &evidence);
    if (result.reason != QI_BENEFIT_PROFILE_UNKNOWN || evidence != NULL)
        return 103;

    /* Confirmed pairs do not override intervals that only the optimistic comparison meets. */
    workload = margin_workload();
    windows[0].intervals.completion.duckdb_high_ns = 7200;
    result = qi_benefit_model_evaluate_windows(windows, 1, &workload, &evidence);
    if (result.state != QI_BENEFIT_UNKNOWN || result.reason != QI_BENEFIT_WITHIN_MARGIN)
        return 104;
    windows[0].intervals.completion.duckdb_low_ns = 8200;
    windows[0].intervals.completion.duckdb_high_ns = 9100;
    result = qi_benefit_model_evaluate_windows(windows, 1, &workload, &evidence);
    if (result.state != QI_BENEFIT_VETO || result.reason != QI_BENEFIT_UNFAVOURABLE)
        return 105;

    /* Two regions holding the same workload are reported as ambiguous, with no evidence. */
    windows[0] = margin_window("first");
    windows[1] = margin_window("second");
    result = qi_benefit_model_evaluate_windows(windows, 2, &workload, &evidence);
    if (result.state != QI_BENEFIT_UNKNOWN || result.reason != QI_BENEFIT_PROFILE_AMBIGUOUS || evidence != NULL)
        return 106;

    /* Every small held-out sample agrees with the exact sign test, at the minimum and a stricter confidence. */
    for (uint32_t confidence = 950000; confidence <= 990000; confidence += 40000)
        for (uint32_t pairs = 0; pairs <= 40; pairs++)
            for (uint32_t wins = 0; wins <= pairs; wins++)
            {
                bool expected = reference_majority_confirmed(pairs, wins, confidence);

                windows[0] = margin_window("sign test");
                windows[0].margin_confidence_ppm = confidence;
                windows[0].completion_margin = (QiBenefitHeldOut) {pairs, wins};
                result = qi_benefit_model_evaluate_windows(windows, 1, &workload, &evidence);
                if ((result.state == QI_BENEFIT_PASS) != expected)
                {
                    printf("sign test: confidence %u pairs %u wins %u state %d reason %s\n", confidence, pairs,
                           wins, (int) result.state, qi_benefit_reason_name(result.reason));
                    return 107;
                }
                if (!expected && result.reason != QI_BENEFIT_WITHIN_MARGIN &&
                    result.reason != QI_BENEFIT_MARGIN_UNVALIDATED)
                    return 108;
            }
    return 0;
}

int
main(void)
{
    QiBenefitModelInput input = base_input();
    int margin_failure;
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
    margin_failure = check_validated_margin();
    if (margin_failure != 0)
    {
        printf("validated margin check failed: %d\n", margin_failure);
        return 16;
    }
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
