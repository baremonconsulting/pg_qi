#!/usr/bin/env python3
"""Export an offline, identity-checked pg_qi diagnostic as Chrome Trace Event JSON."""

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from .decision_snapshot import CID, U64_MAX, parse_v3
from .qib06.report import receipt_fields
from .select_site.margin_evidence import STAGES


MAX_CAPTURE_BYTES = 16 * 1024
GATES = ("eligible", "safe", "beneficial")
IDENTITY_FIELDS = ("cid", "g", "e")
RECORDS = ("stage_timings", "qualified_evidence", "decision_snapshot")
SQLSTATE = re.compile(r"[0-9A-Z]{5}")
DECISION_REASONS = set("""
    selected context volatile provider capacity site_scope site_storage
    site_refusal calibration attestation capability descriptor plan_evidence
    transport binding semantics plan resource resource_recent benefit
    slow_recent slow_requalification slow_state_full slow_clock_invalid
    profile_unknown profile_ambiguous stats_unconfident unfavourable
    within_margin margin_unvalidated limits_unverified input_invalid
    arithmetic_overflow deadline provider_budget budget_contract
    resource_completion source_data time_completion
    provider_contract not_observed plan_unknown spill_estimate_unknown
    spill_resources_unverified
""".split())
UNOBSERVED_REASONS = {"explain", "executor", "side_effects", "downstream",
                      "uncalibrated", "capture", "provider"}
FALLBACK_REASONS = {"resource_completion", "source_data", "time_completion"}
FEEDBACK_REASONS = {"slow_recent", "slow_requalification", "slow_state_full", "slow_clock_invalid"}
RECEIPT_FIELDS = set("""
    sequence engine eligible safe beneficial provider_scans reason delivery
    proposals invocation protocol provider plan profile
""".split())


class NoEvidence(ValueError):
    """A valid producer state with no attributable record."""


def uint(value, minimum=0):
    if not isinstance(value, str) or not re.fullmatch(r"0|[1-9][0-9]{0,19}", value):
        raise ValueError("invalid unsigned integer")
    number = int(value)
    if not minimum <= number <= U64_MAX:
        raise ValueError("unsigned integer outside the producer domain")
    return number


def identity(values):
    if (not isinstance(values, dict) or set(values) != set(IDENTITY_FIELDS)
            or not isinstance(values["cid"], str) or not CID.fullmatch(values["cid"])):
        raise ValueError("invalid correlation identity")
    uint(values["g"], 1)
    uint(values["e"], 1)
    return tuple(values[key] for key in IDENTITY_FIELDS)


def bounded_text(value, limit):
    if not isinstance(value, str) or len(value.encode("utf-8")) > limit or not value.isprintable():
        raise ValueError("invalid record text")
    return value


def pairs(raw):
    # The existing receipt reader tolerates bare state tokens. Here the
    # caller has already consumed any state token, so every field must be
    # a nonempty pair and the existing duplicate-key check must succeed.
    if any("=" not in token for token in raw.split(";")):
        raise ValueError("malformed field")
    values = receipt_fields(raw)
    if not all(key and value for key, value in values.items()):
        raise ValueError("empty field")
    return values


def known(value, choices):
    if value not in choices:
        raise ValueError("unsupported evidence value")
    return value


@dataclass(frozen=True)
class StageTimings:
    receipt_sequence: int
    sqlstate: str
    durations: dict[str, int | None]


def read_stages(raw):
    raw = bounded_text(raw, 449)
    if raw in {"none", "denied"}:
        raise NoEvidence()
    values = pairs(raw)
    if set(values) != {"version", "run", "receipt_sequence", "sqlstate", *STAGES} or values["version"] != "1":
        raise ValueError("unsupported timing record")
    uint(values["run"], 1)
    sequence = uint(values["receipt_sequence"])
    sqlstate = values["sqlstate"]
    if not SQLSTATE.fullmatch(sqlstate):
        raise ValueError("invalid SQLSTATE")
    durations = {name: None if values[name] == "na" else uint(values[name], 0 if name == "run_ns" else 1)
                 for name in STAGES}
    run = durations["run_ns"]
    if run is None or any(value is not None and value / 1000 * 1000 >= 2**63
                          for value in durations.values()):
        raise ValueError("duration cannot be represented in a trace")
    # Planner time may precede ExecutorRun. Other reported stages are
    # bounded by it, but are not mutually exclusive.
    if any(value is not None and value > run for name, value in durations.items() if name != "planner_ns"):
        raise ValueError("stage outside the run boundary")
    materialise = durations["materialise_ns"]
    provider = durations["provider_ns"]
    if materialise is not None and (provider is None or materialise > provider):
        raise ValueError("materialisation outside the provider boundary")
    return StageTimings(sequence, sqlstate, durations)


@dataclass(frozen=True)
class Receipt:
    state: str
    fields: dict[str, str]
    outcome: str

    @property
    def sequence(self):
        return int(self.fields["sequence"]) if self.state == "decision" else 0

    @property
    def sqlstate(self):
        return self.fields["sqlstate"] if self.state == "failed" else "00000"


def read_receipt(raw):
    raw = bounded_text(raw, 1199)
    if raw in {"none", "pending", "denied"}:
        raise NoEvidence()
    state, _, rest = raw.partition(";")
    if state == "not_observed":
        values = pairs(rest)
        if set(values) != {"reason", "engine"}:
            raise ValueError("invalid unobserved receipt")
        known(values["reason"], UNOBSERVED_REASONS)
        outcome = ("native_refusal" if (values["engine"], values["reason"]) == ("postgresql", "provider")
                   else "not_observed")
        return Receipt(state, values, outcome)
    if state == "failed":
        values = pairs(rest)
        if set(values) != {"stage", "sqlstate", "reason", "provider"}:
            raise ValueError("invalid failed receipt")
        known(values["stage"], {"start", "run"})
        known(values["reason"], DECISION_REASONS | {"executor", "native_executor"})
        if not SQLSTATE.fullmatch(values["sqlstate"]) or values["sqlstate"] == "00000":
            raise ValueError("invalid failure SQLSTATE")
        outcome = "cancelled" if values["sqlstate"] == "57014" else "failed"
        return Receipt(state, values, outcome)

    values = pairs(raw)
    if set(values) - {"workload"} != RECEIPT_FIELDS:
        raise ValueError("invalid decision receipt")
    uint(values["sequence"], 1)
    plan = uint(values["plan"])
    proposals = uint(values["proposals"])
    scans = uint(values["provider_scans"])
    if "workload" in values:
        for axis in values["workload"].split(","):
            uint(axis)
    known(values["eligible"], {"pass", "unknown"})
    known(values["safe"], {"pass", "unknown"})
    known(values["beneficial"], {"pass", "veto", "unknown", "not_evaluated"})
    known(values["invocation"], {"simple", "custom_bind", "generic_bind", "cursor", "sql_execute", "spi", "other"})
    known(values["protocol"], {"text", "binary", "mixed"})
    reason = known(values["reason"], DECISION_REASONS)
    delivery = known(values["delivery"], {"native", "streaming", "materialized"})
    if reason in FEEDBACK_REASONS and (scans != 0 or not proposals or not plan or
            values["provider"] == "none" or values["profile"] == "none" or
            (values["eligible"], values["safe"], values["beneficial"], delivery) !=
            ("pass", "pass", "veto", "native")):
        raise ValueError("completion feedback veto lacks a pre-scan decision")
    if reason == "selected" or reason in FALLBACK_REASONS:
        if not proposals or values["provider"] == "none" or any(values[gate] != "pass" for gate in GATES):
            raise ValueError("provider execution lacks an approved decision")
    if reason == "selected":
        if delivery == "native":
            raise ValueError("selection lacks provider delivery")
        outcome = "selected"
    elif delivery != "native":
        raise ValueError("non-selected receipt claims provider delivery")
    elif reason in FALLBACK_REASONS:
        outcome = "fallback"
    elif values["engine"] == "postgresql":
        outcome = "native_refusal"
    else:
        outcome = "unrouted"
    return Receipt("decision", values, outcome)


def read_snapshot(raw):
    values = parse_v3(bounded_text(raw, 4096))
    if values["s"] != "complete":
        raise NoEvidence()
    return values


def read_record(records, name, reader, issues):
    if name not in records:
        issues.append(name + ".missing")
        return None, None
    record = records[name]
    allowed = {"value", "identity"}
    if name == "qualified_evidence":
        allowed.add("version")
    if not isinstance(record, dict) or set(record) - allowed or "value" not in record:
        issues.append(name + ".invalid")
        return None, None
    if name == "qualified_evidence" and (type(record.get("version")) is not int or record["version"] != 1):
        issues.append(name + ".invalid")
        return None, None
    try:
        values = reader(record["value"])
    except NoEvidence:
        issues.append(name + ".no_evidence")
        return None, None
    except (ValueError, KeyError):
        # Never copy a parser exception or arbitrary input text into a trace.
        issues.append(name + ".invalid")
        return None, None

    recorded = None
    if "identity" in record:
        try:
            recorded = identity(record["identity"])
        except ValueError:
            issues.append(name + ".invalid_identity")
            return values, None
    if name == "decision_snapshot":
        intrinsic = tuple(values[key] for key in IDENTITY_FIELDS)
        if recorded is not None and recorded != intrinsic:
            issues.append(name + ".identity_mismatch")
            return values, None
        return values, intrinsic
    if recorded is None:
        issues.append(name + ".missing_identity")
    return values, recorded


class Trace:
    def __init__(self, complete, issues, identity_values, receipt):
        self.complete = complete
        self.events = []
        self.metadata = {"schema_version": 1, "diagnostic": True,
                         "status": "complete" if complete else "incomplete", "issues": issues}
        if complete:
            self.metadata["identity"] = dict(zip(IDENTITY_FIELDS, identity_values))
            self.metadata["outcome"] = receipt.outcome
        self.process(1, "pg_qi correlated diagnostic" if complete else "pg_qi incomplete diagnostic")
        self.thread(1, 1, "Diagnostic status")
        self.instant(1, 1, "trace." + self.metadata["status"], "status", **self.metadata)

    def process(self, pid, name):
        self.events.append({"name": "process_name", "ph": "M", "pid": pid, "tid": 0, "args": {"name": name}})

    def thread(self, pid, tid, name):
        self.events.append({"name": "thread_name", "ph": "M", "pid": pid, "tid": tid, "args": {"name": name}})

    def instant(self, pid, tid, name, category, **args):
        self.events.append({"name": name, "cat": "pg_qi." + category, "ph": "i", "s": "t",
                            "pid": pid, "tid": tid, "ts": 0,
                            "args": dict(args, correlated=self.complete)})

    def stages(self, timings):
        pid = 1 if self.complete else 2
        if not self.complete:
            self.process(pid, "Uncorrelated PQ-84 stage timings")
        for tid, name in enumerate(STAGES, start=10):
            duration = timings.durations[name]
            placement = "run_relative" if name in {"first_row_ns", "run_ns"} else "duration_only"
            self.thread(pid, tid, name + " (" + placement + ")")
            if duration is None:
                self.instant(pid, tid, name, "stage", observed=False, placement=placement)
            else:
                self.events.append({"name": name, "cat": "pg_qi.stage", "ph": "X",
                                    "pid": pid, "tid": tid, "ts": 0, "dur": duration / 1000,
                                    "args": {"duration_ns": str(duration), "observed": True,
                                             "placement": placement, "correlated": self.complete}})
        self.thread(pid, 18, "PQ-84 run status")
        self.instant(pid, 18, "timings.sqlstate", "status", sqlstate=timings.sqlstate)

    def receipt(self, receipt):
        pid, tid = (1 if self.complete else 3), 20
        if not self.complete:
            self.process(pid, "Uncorrelated V1 execution receipt")
        self.thread(pid, tid, "V1 execution receipt")
        values = receipt.fields
        args = {"state": receipt.state, "outcome": receipt.outcome, "sqlstate": receipt.sqlstate}
        if "engine" in values:
            # Only known engine labels are exported. Provider-defined
            # identifiers, fingerprints, profiles and workloads stay private.
            args["engine"] = (values["engine"] if values["engine"] in {"postgresql", "duckdb", "unknown"}
                              else "other")
        if receipt.state == "decision":
            args["delivery"] = values["delivery"]
            for name in ("provider_scans", "proposals"):
                args[name] = values[name]
        if receipt.state == "failed":
            args["stage"] = values["stage"]
        self.instant(pid, tid, "receipt.outcome", "status", **args)
        self.instant(pid, tid, "receipt.reason", "reason", code=values["reason"])
        if receipt.state == "decision":
            for gate in GATES:
                self.instant(pid, tid, "receipt." + gate, "gate", decision=values[gate])

    def snapshot(self, values):
        pid = 1 if self.complete else 4
        if not self.complete:
            self.process(pid, "Uncorrelated V3 shadow observation")
        self.thread(pid, 30, "V3 shadow observation")
        observed = {name: values[name] for name in ("mode", "enabled", "policy", "request_applied",
                                                    "force", "engine", "verification", "observation")}
        self.instant(pid, 30, "snapshot.observation", "status", **observed)
        self.instant(pid, 30, "snapshot.barrier", "gate", decision=values["barrier"])
        for tid, lane in enumerate(("legacy_p0", "select"), start=31):
            prefix = "snapshot." + lane + "."
            self.thread(pid, tid, "V3 " + lane)
            self.instant(pid, tid, prefix + "state", "status", state=values[lane + ".state"])
            if values[lane + ".present"] == "off":
                continue
            for gate in GATES:
                self.instant(pid, tid, prefix + gate, "gate", decision=values[lane + "." + gate])
            reasons = ("reason", "decision_reason") if lane == "legacy_p0" else ("preflight",)
            for reason in reasons:
                self.instant(pid, tid, prefix + reason, "reason", code=values[lane + "." + reason])

    def document(self):
        return {"traceEvents": self.events, "displayTimeUnit": "ns", "otherData": self.metadata}


def build_trace(document):
    """Correlate only explicitly recorded identities, retaining unjoined diagnostics."""
    issues = []
    if (not isinstance(document, dict) or set(document) != {"schema_version", "records"}
            or type(document["schema_version"]) is not int or document["schema_version"] != 1
            or not isinstance(document["records"], dict) or set(document["records"]) - set(RECORDS)):
        issues.append("capture.invalid")
        records = {}
    else:
        records = document["records"]
    stages, stage_id = read_record(records, "stage_timings", read_stages, issues)
    receipt, receipt_id = read_record(records, "qualified_evidence", read_receipt, issues)
    snapshot, snapshot_id = read_record(records, "decision_snapshot", read_snapshot, issues)
    identities = (stage_id, receipt_id, snapshot_id)
    if len({item for item in identities if item is not None}) > 1:
        issues.append("identity_mismatch")
    if not issues:
        # Once the sole correlation key has matched, reject contradictory
        # run/receipt facts. The local receipt sequence never supplies a key.
        if stages.receipt_sequence != receipt.sequence:
            issues.append("receipt_sequence_mismatch")
        if stages.sqlstate != receipt.sqlstate:
            issues.append("sqlstate_mismatch")
        if ((receipt.state == "failed" and receipt.fields["stage"] == "start")
                or (receipt.state == "not_observed" and receipt.fields["reason"] == "explain")):
            issues.append("no_executor_run")
    trace = Trace(not issues, issues, stage_id, receipt)
    if stages is not None:
        trace.stages(stages)
    if receipt is not None:
        trace.receipt(receipt)
    if snapshot is not None:
        trace.snapshot(snapshot)
    return trace.document()


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def read_capture(path):
    with path.open("rb") as source:
        raw = source.read(MAX_CAPTURE_BYTES + 1)
    if len(raw) > MAX_CAPTURE_BYTES:
        return None
    try:
        return json.loads(raw, object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path, help="recorded evidence JSON")
    parser.add_argument("output", help="new trace JSON file, or - for stdout")
    args = parser.parse_args(argv)
    try:
        trace = build_trace(read_capture(args.capture))
    except OSError:
        print("Cannot read capture.", file=sys.stderr)
        return 2
    encoded = json.dumps(trace, indent=2, allow_nan=False) + "\n"
    try:
        if args.output == "-":
            sys.stdout.write(encoded)
        else:
            with Path(args.output).open("x", encoding="utf-8") as destination:
                destination.write(encoded)
    except OSError:
        print("Cannot write trace.", file=sys.stderr)
        return 2
    return 0 if trace["otherData"]["status"] == "complete" else 1


if __name__ == "__main__":
    sys.exit(main())
