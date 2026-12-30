"""Run paired, perturbed sequences under an independently confirmed reference fit."""

import hashlib
import json
import math
import random
import struct
import sys
import time
from pathlib import Path
from statistics import median

from measurement_plan import CONFIRMATION_VALUES, backend_affinity, calibration_affinity
from protocol import checked, connect, message, one_value, query, send, sql
from sample import AMOUNT, SETTINGS, receipt_fields, subject, timed_exchange
from session_load import await_sessions


SEED = 10720261230
VALUE = CONFIRMATION_VALUES[0]
COOLDOWN = 30
POINT = "SELECT relname FROM pg_catalog.pg_class WHERE oid = 'comparison_heap'::regclass"


def key(receipt):
    axes = receipt["workload"].split(",")
    return (receipt["provider"], receipt["profile"], receipt["plan"],
            axes[17], axes[18], axes[19], axes[21], receipt["invocation"], receipt["protocol"])


def prepare(wire):
    statement = b"feedback\0" + subject("comparison_heap", VALUE, bind=True).encode() + b"\0"
    checked(send(wire, message(b"P", statement + struct.pack("!HII", 2, 20, 1700)), message(b"S")), b"I")
    replies = checked(send(wire, message(b"D", b"Sfeedback\0"), message(b"S")), b"I")
    description, = [body.hex() for kind, body in replies if kind == b"T"]
    return description


def request(form):
    if form == "point":
        return sql(POINT)
    if form == "literal":
        return sql(subject("comparison_heap", VALUE))
    amount = AMOUNT.encode()
    inputs = (b"\0feedback\0" + struct.pack("!HHHHIqI", 2, 1, 0, 2, 8, VALUE, len(amount))
              + amount + struct.pack("!H", 0))
    return (message(b"B", inputs) + message(b"D", b"P\0") +
            message(b"E", b"\0" + struct.pack("!I", 0)) + message(b"S"))


class Experiment:
    def __init__(self, directory):
        self.directory = directory
        self.calibration = json.loads((directory / "calibration.json").read_text())
        self.affinity = calibration_affinity(self.calibration)
        self.seal = self.calibration["data_seal_sha256"]
        self.windows = {}
        for form in ("literal", "bind"):
            name, window = next((name, window) for name, window in self.calibration["windows"].items()
                                if (window["form"], window["instance"], window["sessions"]) == (form, "reused", 1))
            self.windows[form] = {"name": name, "window": window,
                                  "delay_ms": math.ceil(max(window["latency"]["completion_ms"][1],
                                                            window["latency"]["completion_ms"][3]) / 1e6) + 250}
            assert 0 < self.windows[form]["delay_ms"] <= 15000
        rng = random.Random(SEED)
        self.order = []
        for form in ("literal", "bind"):
            lanes = ["native", "routed"]
            rng.shuffle(lanes)
            self.order.extend((form, lane) for lane in lanes)
        (directory / "experiment-plan.json").write_text(json.dumps({
            "seed": SEED, "value": VALUE, "order": self.order, "windows": self.windows,
            "affinity": self.affinity, "cooldown_seconds": COOLDOWN,
            "delay_formula": "ceil(max(fitted native high, fitted provider high) in ms)+250",
            "scope": "test-hook perturbation, never a calibration observation",
            "source_identity": (directory / "source-identity.txt").read_text(),
            "protocol": "complete simple Query or custom Bind with portal Describe before Execute",
        }, indent=2) + "\n")
        self.stream = (directory / "requests.jsonl").open("x")
        self.rows = []
        self.descriptions = {}

    def read(self, wire, cohort, lane, label, form, reason=None, slow=False, native_slow=False):
        qualified = lane == "routed" and not native_slow
        query(wire, "SET pg_qi.routing_mode=" + ("qualified" if qualified else "off"))
        delay = self.windows[cohort]["delay_ms"]
        query(wire, f"SET qi_slow_test.routed_delay_ms={delay if slow else 0}")
        query(wire, f"SET qi_slow_test.native_delay_ms={delay if native_slow else 0}")
        replies, first_ms, completion_ms = timed_exchange(wire, request(form))
        messages = [(kind.decode("ascii"), body.hex()) for kind, body in replies if kind in (b"T", b"D", b"C", b"Z")]
        stages = receipt_fields(one_value(wire, "SHOW pg_qi.select_stage_timings").decode())
        budget = receipt_fields(one_value(wire, "SHOW pg_qi.select_budget_timings").decode())
        witness = one_value(wire, "SHOW pg_qi.qualified_evidence").decode()
        receipt = receipt_fields(witness)
        row = {"cohort": cohort, "lane": lane, "label": label, "form": form,
               "qualified": qualified, "routed_delay_ms": delay if slow else 0,
               "native_delay_ms": delay if native_slow else 0, "first_row_ms": first_ms,
               "completion_ms": completion_ms, "receipt": receipt if qualified else None, "stages": stages,
               "budget": budget, "messages": messages,
               "result_sha256": hashlib.sha256(json.dumps(messages).encode()).hexdigest(),
               "errors": [body.hex() for kind, body in replies if kind == b"E"],
               "seal": one_value(wire, "SHOW qi_select_test.data_seal").decode(),
               "capacity": one_value(wire, "SHOW qi_select_test.capacity").decode()}
        if not qualified:
            row["engine"] = "postgresql"
            row["decision"] = "routing_off"
            row["previous_receipt_diagnostic"] = witness
        else:
            row["engine"] = receipt.get("engine")
        self.rows.append(row)
        self.stream.write(json.dumps(row, sort_keys=True) + "\n")
        self.stream.flush()
        assert not row["errors"] and replies[-1] == (b"Z", b"I") and first_ms is not None, row
        assert row["seal"] == self.seal and row["capacity"] == "free", row
        assert stages["sqlstate"] == "00000" and int(stages["run_ns"]) <= round(completion_ms * 1e6), row
        if qualified and form != "point":
            assert receipt["reason"] == reason and stages["receipt_sequence"] == receipt["sequence"], row
            scans = int(receipt["provider_scans"])
            assert (receipt["engine"], scans, receipt["delivery"]) == (
                ("duckdb", 1, "materialized") if reason == "selected" else ("postgresql", 0, "native")), row
            if label != "warm-fresh":
                profile = self.windows[form]
                assert receipt["profile"] == profile["name"], row
                axes = list(map(int, receipt["workload"].split(",")))
                window = profile["window"]
                assert len(axes) == len(window["lower"]) == len(window["upper"]) == 22
                assert all(lo <= val <= hi for val, lo, hi in zip(axes, window["lower"], window["upper"])), row
                high = window["latency"]["completion_ms"][3]
                if slow and reason == "selected":
                    assert int(budget["route_ns"]) < high < int(stages["run_ns"]), row
                if label.startswith("healthy-probe"):
                    assert int(stages["run_ns"]) <= high - high // 10, row
            if reason == "selected":
                assert all(receipt[gate] == "pass" for gate in ("eligible", "safe", "beneficial")), row
            else:
                assert receipt["beneficial"] == "veto", row
        elif qualified:
            assert receipt.get("engine") == "postgresql", row
            if witness.startswith("not_observed;"):
                assert stages["receipt_sequence"] == "0" and "sequence" not in receipt, row
            else:
                assert stages["receipt_sequence"] == receipt.get("sequence") and receipt.get("provider_scans") == "0", row
        else:
            assert stages["receipt_sequence"] == "0" and stages["provider_ns"] == "na", row
        if native_slow:
            assert completion_ms >= delay, row
        return row

    def mixed_cooldown(self, wire, cohort, lane, prefix, started):
        for i in range(5):
            time.sleep(max(0, started + (i + 1) * 5 - time.monotonic()))
            self.read(wire, cohort, lane, f"{prefix}-point-{i}", "point")
        time.sleep(max(0, started + COOLDOWN + 0.3 - time.monotonic()))

    def cohort(self, form, lane):
        # The measured site counts all connections. Each lane uses one client,
        # preserving the separately confirmed reused, one-session window.
        heap = self.directory / "data" / json.loads((self.directory / "seal-binding.json").read_text())["relation_path"]
        with heap.open("rb", buffering=0) as source:
            buffer = bytearray(4 * 1024 * 1024)
            while source.readinto(buffer):
                pass
        with connect(self.directory / "socket", timeout=60) as wire:
            assert backend_affinity(wire) == self.affinity
            for setting in SETTINGS:
                query(wire, "SET " + setting)
            query(wire, "SET statement_timeout=0")
            query(wire, "SET transaction_timeout=0")
            query(wire, "SET pg_qi.routing_mode=" + ("qualified" if lane == "routed" else "off"))
            await_sessions(wire, 1)
            self.descriptions[(form, lane)] = prepare(wire)

            def read(label, reason="selected", slow=False, native_slow=False, other_form=form):
                return self.read(wire, form, lane, label, other_form, reason, slow, native_slow)

            read("warm-fresh")
            read("warm-reused")
            read("normal-1")
            read("native-variation", native_slow=True)
            read("normal-2")
            first = read("slow-1", slow=True)
            read("healthy-between")
            second = read("slow-2", slow=True)
            triggered = time.monotonic()
            for i in range(3):
                blocked = read(f"suppressed-{i}", "slow_recent", slow=True)
                if lane == "routed":
                    assert key(first["receipt"]) == key(second["receipt"]) == key(blocked["receipt"]), blocked
            alternate = read("other-form", other_form="bind" if form == "literal" else "literal")
            if lane == "routed":
                assert key(alternate["receipt"]) != key(second["receipt"]), alternate
            read("suppressed-after-other", "slow_recent")
            self.mixed_cooldown(wire, form, lane, "first-cooldown", triggered)
            read("healthy-probe-1")
            probe_at = time.monotonic()
            read("single-probe-still-suppressed", "slow_recent")
            self.mixed_cooldown(wire, form, lane, "second-cooldown", probe_at)
            read("healthy-probe-2")
            read("ordinary-selection-restored")
            read("normal-3")

    def report(self):
        report = {}
        for form in ("literal", "bind"):
            assert self.descriptions[(form, "native")] == self.descriptions[(form, "routed")]
            native = {row["label"]: row for row in self.rows if row["cohort"] == form and row["lane"] == "native"}
            routed = {row["label"]: row for row in self.rows if row["cohort"] == form and row["lane"] == "routed"}
            assert native.keys() == routed.keys()
            pairs = []
            for label, left in native.items():
                right = routed[label]
                assert left["messages"] == right["messages"], (left, right)
                pairs.append({"label": label, "native_ms": left["completion_ms"],
                              "routed_ms": right["completion_ms"], "actual_engine": right["engine"],
                              "reason": right["receipt"].get("reason") if right["qualified"] else "routing_off"})
            categories = {
                "slow_success": [pair for pair in pairs if pair["label"].startswith("slow-")],
                "suppression": [pair for pair in pairs if "suppressed" in pair["label"]],
                "normal": [pair for pair in pairs if pair["label"].startswith(("normal-", "healthy-probe", "ordinary-"))],
                "mixed_points": [pair for pair in pairs if "-point-" in pair["label"]],
                "native_variation": [pair for pair in pairs if pair["label"] == "native-variation"],
            }
            report[form] = {"pairs": pairs, "categories": {
                name: {"count": len(rows),
                       "native_median_ms": median(row["native_ms"] for row in rows),
                       "routed_median_ms": median(row["routed_ms"] for row in rows),
                       "native_max_ms": max(row["native_ms"] for row in rows),
                       "routed_max_ms": max(row["routed_ms"] for row in rows)}
                for name, rows in categories.items()}}
        return report


def main():
    directory = Path(sys.argv[1])
    experiment = Experiment(directory)
    status = "FAIL"
    try:
        for form, lane in experiment.order:
            print(f"Starting {form} {lane}", flush=True)
            experiment.cohort(form, lane)
        report = experiment.report()
        status = "PASS"
        (directory / "report.json").write_text(json.dumps({"status": status, "forms": report}, indent=2) + "\n")
        print(json.dumps({"status": status, "requests": len(experiment.rows), "forms": {
            form: result["categories"] for form, result in report.items()}}, indent=2))
    finally:
        experiment.stream.close()
        (directory / "result.json").write_text(json.dumps({"status": status, "requests": len(experiment.rows)}) + "\n")


if __name__ == "__main__":
    main()
