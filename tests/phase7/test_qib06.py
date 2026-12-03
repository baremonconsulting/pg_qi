import json
import tempfile
import unittest
from pathlib import Path

from tools.phase7.qib06 import contract, report


IDENTITY = "a" * 64


def fixture():
    queries = [["object", 1]] * 80 + [["range", 1, 2, 0, 3, 4, 0, 10]] * 10
    queries += [["analytic_literal", 385001], ["analytic_bind", 710001]] * 5
    blocks = []
    for cell, (clients, cache) in enumerate(contract.CELLS):
        for index in range(12):
            rotation = (index + cell) % len(contract.MODES)
            order = contract.MODES[rotation:] + contract.MODES[:rotation]
            blocks.append(dict(clients=clients, cache=cache, index=index, order=order, queries=queries))
    return {"blocks": blocks}


def observations(corpus):
    results = []
    for ordinal, (block, mode) in enumerate(contract.schedule(corpus)):
        rows = [dict(index=i, kind=request[0], worker=i % block["clients"],
                     request_sha256=contract.object_sha256(request))
                for i, request in enumerate(block["queries"])]
        results.append(dict(clients=block["clients"], cache=block["cache"], index=block["index"],
                            mode=mode, ordinal=ordinal, run=IDENTITY, requests=rows))
    return results


class PilotContractTest(unittest.TestCase):
    def setUp(self):
        self.corpus = fixture()
        self.visits = observations(self.corpus)

    def test_exact_frozen_matrix(self):
        self.assertEqual(len(contract.validate_visits(self.corpus, self.visits, IDENTITY)), 192)

    def test_rejects_missing_duplicate_and_reordered_visits(self):
        cases = {
            "missing": self.visits[:-1],
            "duplicate": self.visits + self.visits[:1],
            "order": self.visits[:1] + self.visits[2:3] + self.visits[1:2] + self.visits[3:],
        }
        for name, visits in cases.items():
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, name):
                contract.validate_visits(self.corpus, visits, IDENTITY)

    def test_resume_uses_only_a_verified_prefix(self):
        prefix = self.visits[:101]
        self.assertEqual(len(contract.validate_visits(self.corpus, prefix, IDENTITY, allow_prefix=True)), 101)
        with self.assertRaisesRegex(ValueError, "order"):
            contract.validate_visits(self.corpus, prefix[:100] + self.visits[102:103],
                                     IDENTITY, allow_prefix=True)

    def test_rejects_wrong_build_and_tampered_frozen_request(self):
        self.visits[0]["run"] = "b" * 64
        with self.assertRaisesRegex(ValueError, "identity"):
            contract.validate_visits(self.corpus, self.visits, IDENTITY)
        self.visits[0]["run"] = IDENTITY
        self.visits[0]["requests"][0]["request_sha256"] = "b" * 64
        with self.assertRaisesRegex(ValueError, "request"):
            contract.validate_visits(self.corpus, self.visits, IDENTITY)

    def test_rejects_a_modified_or_partial_sealed_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "manifest.json").write_text(json.dumps({"identity": IDENTITY}))
            (root / "visits.jsonl").write_text('{"ordinal":0}\n')
            lock = contract.seal(root, ("manifest.json", "visits.jsonl"))
            contract.check_seal(root, lock, ("manifest.json", "visits.jsonl"))
            (root / "visits.jsonl").write_text('{"ordinal":1}\n')
            with self.assertRaisesRegex(ValueError, "checksum"):
                contract.check_seal(root, lock, ("manifest.json", "visits.jsonl"))
            (root / "visits.jsonl").write_text('{"ordinal":0}')
            with self.assertRaisesRegex(ValueError, "partial"):
                contract.load_jsonl((root / "visits.jsonl").read_bytes())

    def test_cutoffs_preserve_both_relative_and_absolute_limits(self):
        self.assertTrue(report.within_overhead(125000, 150000, 20, 25000))
        self.assertFalse(report.within_overhead(125000, 150001, 20, 100000))
        self.assertFalse(report.within_overhead(500000, 525001, 20, 25000))
        self.assertEqual(report.pair_bound([.4] * 9 + [1.01] * 3), 1.01)

    def test_bad_operational_controls_cannot_be_labelled_pass(self):
        case = dict(status="PASS", elapsed_ms=200.0, delegated_scan=True, sent=True,
                    session_recovered=True, sqlstate="57014")
        controls = {"cancellations": [case] * 12}
        self.assertEqual(report.cancellation_status(controls), "PASS")
        controls["cancellations"][0] = {**case, "elapsed_ms": 251.0}
        self.assertEqual(report.cancellation_status(controls), "FAIL")
        controls["cancellations"][0] = {**case, "sent": "false"}
        self.assertEqual(report.cancellation_status(controls), "FAIL")
        with self.assertRaisesRegex(ValueError, "STOP control status"):
            report.stop_status({"stop": {"status": "incomplete"}})


if __name__ == "__main__":
    unittest.main()
