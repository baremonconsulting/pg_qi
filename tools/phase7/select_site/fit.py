"""Fit instance-specific workload windows and check independent pairs."""
import hashlib
import json
import sys
from math import comb
from pathlib import Path

from margin_evidence import MARGIN_CONFIDENCE, confirmed, heldout_margin, stage_summary, stage_times
from measurement_plan import (FORMS, GROUPED_COHORTS, INSTANCES, PROFILE_SCHEMA, group_name, grouped_descriptor,
                              measurement_profiles, phase_inputs, sample_affinity, sample_family, sample_profile)
from seal_binding import binding_family, read_binding, sample_binding


def workload(row):
    observed = dict(field.split("=", 1) for field in row["witness"].split(";"))
    return tuple(map(int, observed["workload"].split(",")))


def numbers(values):
    return "{" + ", ".join(f"{value}ULL" for value in values) + "}"


root = Path(sys.argv[1])
training_source = (root / "training-samples.json").read_bytes()
validation_source = (root / "validation-samples.json").read_bytes()
rows = json.loads(training_source)
validation_rows = json.loads(validation_source)
# Old unbound measurements can still be analysed with this tool; the current
# measured site cannot admit their fitted windows without a real seal.
seal_id = sample_binding(rows)
binding = read_binding(root) if (root / "seal-binding.json").is_file() else None
expected_seal = binding["binding_sha256"] if binding is not None else None
if seal_id != expected_seal or sample_binding(validation_rows) != expected_seal:
    raise ValueError("training and validation data seals differ from the measurement binding")
affinity = sample_affinity(rows)
if sample_affinity(validation_rows) != affinity:
    raise ValueError("training and validation samples use different backend CPU affinity")
family = sample_family(rows)
if sample_family(validation_rows) != family:
    raise ValueError("training and validation samples use different SQL families")
if binding is not None and binding_family(binding) != family:
    raise ValueError("measured family differs from its data seal")
if family == "grouped":
    if binding is None:
        raise ValueError("grouped measurement requires an independent data seal")
    descriptor = grouped_descriptor(rows)
    if grouped_descriptor(validation_rows) != descriptor:
        raise ValueError("training and validation result descriptors differ")
    for phase, samples in (("training", rows), ("validation", validation_rows)):
        if {row["input"] for row in samples} != set(phase_inputs(family, phase)):
            raise ValueError(f"{phase} grouped samples differ from the frozen input set")
groups = measurement_profiles(affinity, family)
expected_groups = set(groups)
for phase, samples in (("training", rows), ("validation", validation_rows)):
    if {sample_profile(row, family) for row in samples} != expected_groups:
        raise ValueError(f"{phase} sample groups do not match the backend CPU affinity")
evidence = hashlib.sha256(training_source + validation_source).hexdigest()
metrics = ("first_row_ms", "completion_ms")
features = ("native_startup_cost", "native_total_cost", "native_rows", "provider_rows",
            "source_rows", "source_bytes", "result_bytes", "physical_operators",
            "cache_resident_ppm", "concurrent_queries", "memory_bytes", "spill_bytes",
            "provider_workers", "fetch_rows", "delivery", "invocation", "proposal_ns",
            "native_structure", "provider_structure", "runtime_identity", "output_formats",
            "provider_execution_class")
# The fitted windows keep the site scope that the measurements ran under.
scope = tuple(f"#define {name} " for name in
              ("SITE_MAX_CONNECTIONS", "SITE_WORK_MEM", "SITE_RLIMIT_AS", "SITE_SPILL_BYTES"))
caps = tuple(line for line in (root / "fixture-windows.h").read_text().splitlines() if line.startswith(scope))
assert len(caps) == len(scope), caps
windows = []
violations = []
# Every latency the fit uses must carry the stage report of its own run.
for row in rows + validation_rows:
    stage_times(row)
report = {
    "schema": PROFILE_SCHEMA,
    "sample_sha256": evidence,
    "training_sha256": hashlib.sha256(training_source).hexdigest(),
    "validation_sha256": hashlib.sha256(validation_source).hexdigest(),
    "axes": features,
    # Confirmation must use other inputs than these.
    "calibration_inputs": sorted({row["input"] for row in rows + validation_rows}),
    "margin_confidence": MARGIN_CONFIDENCE,
    "windows": {},
}
if affinity is not None:
    report["cpu_affinity"] = list(affinity)
    caps += ("#define SITE_CPU_AFFINITY {" + ", ".join(str(cpu) for cpu in affinity) + "}",)
if seal_id is not None:
    report["data_seal_sha256"] = seal_id
if family == "grouped":
    report["family"] = family
    report["descriptor"] = descriptor
    report["cohorts"] = {key: {phase: list(values) for phase, values in cohort.items()}
                         for key, cohort in GROUPED_COHORTS.items()}
classes = {instance: set() for instance in INSTANCES}
structures = {form: set() for form in FORMS}
concurrency_axis = features.index("concurrent_queries")
for instance, form, sessions, cohort in groups:
    key = instance, form, sessions, cohort
    group = group_name(form, instance, sessions, cohort)
    fit = [row for row in rows if sample_profile(row, family) == key]
    validate = [row for row in validation_rows if sample_profile(row, family) == key]
    validation_ids = {row["block"] for row in validate}
    assert len(validation_ids) * 2 == len(validate) == 36 and len(fit) == 24, (instance, form, sessions)
    # The site attests the connected sessions of each request; every sample must carry its group's load.
    assert all(workload(row)[concurrency_axis] == sessions
               for row in fit + validate if row["lane"] == "adopt"), (instance, form, sessions)

    axes = [workload(row) for row in fit if row["lane"] == "adopt"]
    assert len(axes[0]) == len(features)
    lower = list(map(min, zip(*axes)))
    upper = list(map(max, zip(*axes)))
    # Proposal cost enters elapsed time directly. Give it a 100ms live range
    # beyond fitting observations and add the same allowance to the upper time.
    proposal_padding_ns = 100_000_000
    proposal_axis = features.index("proposal_ns")
    lower[proposal_axis] = 0
    upper[proposal_axis] += proposal_padding_ns
    profile = {}
    for metric in metrics:
        native = [row[metric] * 1e6 for row in fit if row["lane"] == "native"]
        provider = [row[metric] * 1e6 for row in fit if row["lane"] == "adopt"]
        profile[metric] = [int(min(native) * .90),
                           int(max(native) * 1.3),
                           0,
                           int(max(provider) * 1.08 + proposal_padding_ns)]
    misses = set()
    for row in validate:
        index = 0 if row["lane"] == "native" else 2
        if any(not (profile[metric][index] <= row[metric] * 1e6 <= profile[metric][index + 1])
               for metric in metrics):
            misses.add(row["block"])
        if row["lane"] == "adopt" and any(not lo <= val <= hi for lo, val, hi in zip(lower, workload(row), upper)):
            misses.add(row["block"])
    coverage = .8
    confidence = .9
    heldout_p = sum(comb(len(validation_ids), miss) * coverage ** (len(validation_ids) - miss) *
                    (1 - coverage) ** miss for miss in range(len(misses) + 1))
    if not heldout_p < 1 - confidence:
        violations.append({"group": group, "criterion": "validation_coverage",
                           "missed_blocks": sorted(misses), "p": heldout_p, "limit": 1 - confidence})
    for axis in ("delivery", "invocation", "native_structure", "provider_structure",
                 "runtime_identity", "output_formats", "provider_execution_class"):
        at = features.index(axis)
        assert lower[at] == upper[at], (instance, form, sessions, axis)
    classes[instance].add(lower[features.index("provider_execution_class")])
    structures[form].add(lower[features.index("provider_structure")])
    absolute = 30_000_000
    ppm = 50_000
    for metric, bound in profile.items():
        if not bound[3] + absolute < bound[0] * (1 - ppm / 1e6):
            violations.append({"group": group, "criterion": "interval_margin",
                               "metric": metric, "bounds": bound})
    # The independent pairs must show the same saving that the intervals claim.
    heldout = {}
    for row in validate:
        heldout.setdefault(row["block"], {})[row["lane"]] = row
    margins = {metric: heldout_margin(heldout, metric, absolute, ppm) for metric in metrics}
    for metric, margin in margins.items():
        if not confirmed(margin):
            violations.append({"group": group, "criterion": "validation_margin",
                               "metric": metric, "margin": margin})
    name = f"{group}-{evidence[:16]}"
    report["windows"][name] = {
        "form": form, "instance": instance, "sessions": sessions,
        "fit_pairs": len(fit) // 2, "heldout_pairs": len(validation_ids), "heldout_misses": len(misses),
        "heldout_blocks": sorted(validation_ids), "coverage_test_p": heldout_p, "lower": lower, "upper": upper, "latency": profile,
        "absolute_margin_ns": absolute, "margin_ppm": ppm, "heldout_margin": margins,
        "stages_ms": {"training": stage_summary(fit), "validation": stage_summary(validate)},
    }
    if cohort is not None:
        report["windows"][name]["cohort"] = cohort

    windows.append(f"""
    {{
        .version = QI_BENEFIT_WORKLOAD_VERSION,
        .evidence_id = "{name}",
        .lower = {numbers(lower)},
        .upper = {numbers(upper)},
        .training_samples = {len(fit) // 2},
        .validation_samples = {len(validation_ids)},
        .validation_misses = {len(misses)},
        .minimum_coverage_ppm = {int(coverage * 1e6)},
        .confidence_ppm = {int(confidence * 1e6)},
        .intervals = {{
            .first_row = {numbers(profile["first_row_ms"])},
            .completion = {numbers(profile["completion_ms"])},
            .absolute_margin_ns = {absolute},
            .margin_ppm = {ppm},
        }},
        .margin_confidence_ppm = {round(MARGIN_CONFIDENCE * 1e6)},
        .first_row_margin = {{{margins["first_row_ms"]["pairs"]}, {margins["first_row_ms"]["wins"]}}},
        .completion_margin = {{{margins["completion_ms"]["pairs"]}, {margins["completion_ms"]["wins"]}}},
    }}""")
assert all(len(values) == 1 for values in classes.values()), classes
assert len(set.union(*classes.values())) == len(INSTANCES) and all(0 not in values for values in classes.values()), classes
assert all(len(values) == 1 for values in structures.values()), structures

if family == "grouped":
    # A workload must identify a single bounded cohort before a provider can
    # be selected. Cohort labels do not establish separation at execution.
    costs = (features.index("native_startup_cost"), features.index("native_total_cost"))
    for instance, form, sessions, cohort in groups:
        if cohort != "low":
            continue
        low, high = (report["windows"][f"{group_name(form, instance, sessions, name)}-{evidence[:16]}"]
                     for name in ("low", "high"))
        if not any(low["lower"][axis] > high["upper"][axis] or high["lower"][axis] > low["upper"][axis]
                   for axis in costs):
            violations.append({"group": group_name(form, instance, sessions), "criterion": "cohort_overlap"})

outcome = {"status": "PERFORMANCE_FAIL" if violations else "PASS",
           "training_sha256": report["training_sha256"], "validation_sha256": report["validation_sha256"],
           "sample_sha256": evidence, "violations": violations}
if violations:
    # Keep the complete fit diagnostics, but never install windows from an
    # unsuccessful fit, including groups whose own limits passed.
    outcome["diagnostic_windows"] = report["windows"]
    (root / "fit-outcome.json").write_text(json.dumps(outcome, indent=2) + "\n")
    print(f"Fit failed: {violations[0]}", file=sys.stderr)
    sys.exit(1)
seal_header = f'\n#define SITE_FITTED_SEAL_ID "{seal_id}"' if seal_id is not None else ""
(root / "windows.h").write_text("\n".join(caps) + seal_header + "\n\nstatic const QiBenefitWindow site_windows[] = {\n" +
                                ",\n".join(windows) + "\n};\n")
(root / "calibration.json").write_text(json.dumps(report, indent=2) + "\n")
(root / "fit-outcome.json").write_text(json.dumps(outcome, indent=2) + "\n")
