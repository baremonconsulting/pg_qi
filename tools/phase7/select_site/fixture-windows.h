#define SITE_COLLECTING 1
#define SITE_MAX_CONNECTIONS 5
#define SITE_WORK_MEM 4096
#define SITE_RLIMIT_AS 3221225472ULL
#define SITE_SPILL_BYTES 536870912ULL

/* Permit both lanes while collecting independent fit and validation pairs. */
static QiBenefitWindow site_windows[] = {{
    .version = QI_BENEFIT_WORKLOAD_VERSION,
    .evidence_id = "measurement-fixture",
    .lower[QI_BENEFIT_CACHE_RESIDENT_PPM] = 900000,
    .upper = {[0 ... QI_BENEFIT_AXIS_COUNT - 1] = PG_UINT64_MAX},
    .training_samples = 64,
    .validation_samples = 64,
    .minimum_coverage_ppm = 900000,
    .confidence_ppm = 950000,
    .intervals = {
        .first_row = {4000000000ULL, 6000000000ULL, 0, 1200000000ULL},
        .completion = {4000000000ULL, 6000000000ULL, 0, 1200000000ULL},
        .absolute_margin_ns = 50000000,
        .margin_ppm = 200000,
    },
    /* Synthetic held-out pairs; fit.py replaces them with the measured ones. */
    .margin_confidence_ppm = 950000,
    .first_row_margin = {64, 64},
    .completion_margin = {64, 64},
}};
