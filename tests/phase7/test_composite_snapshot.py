#!/usr/bin/env python3

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools/phase7"))

from decision_snapshot import SnapshotError, parse_snapshot


COMPLETE = (
    "v=3;sv=3;s=complete;cid=0123456789abcdef0123456789abcdef;g=1;e=1;"
    "mode=shadow;enabled=on;context=proven_client;barrier=closed;"
    "policy=pass_through;request_applied=off;force=off;engine=unknown;"
    "verification=unverified;observation=no_authoritative_match;lifecycle=fresh_execution;"
    "legacy_p0.present=on;legacy_p0.version=1;legacy_p0.state=execution_unproved;"
    "legacy_p0.facts=bounded;legacy_p0.reason=ok;legacy_p0.capability=count_star;"
    "legacy_p0.eligible=unknown;legacy_p0.safe=unknown;legacy_p0.beneficial=unknown;"
    "legacy_p0.recommendation=insufficient_evidence;legacy_p0.decision_reason=400;"
    "legacy_p0.rule=1;legacy_p0.model=1;legacy_p0.certificate=1;"
    "select.present=on;select.version=1;select.state=execution_attributed;"
    "select.preflight=preflight_passed;select.eligible=unknown;select.safe=unknown;"
    "select.beneficial=unknown"
)


class CompositeSnapshotReaderTest(unittest.TestCase):
    def test_reads_both_lanes_and_absent_event(self):
        record = parse_snapshot(version=3, v3=COMPLETE)
        self.assertEqual(record["legacy_p0.state"], "execution_unproved")
        self.assertEqual(record["select.state"], "execution_attributed")
        self.assertNotIn("safe", record)
        empty = "v=3;sv=3;s=none;cid=0123456789abcdef0123456789abcdef;g=2;e=0"
        self.assertEqual(parse_snapshot(version=3, v3=empty)["s"], "none")
        self.assertEqual(parse_snapshot(version=3, v3="v=3;sv=3;s=denied")["s"], "denied")

    def test_rejects_malformed_or_contradictory_evidence(self):
        changes = (
            ("v=3;sv=3", "v=3;sv=2"),
            ("mode=shadow", "mode=shadow_p0"),
            ("mode=shadow", "mode=off"),
            ("barrier=closed", "barrier=open"),
            ("policy=pass_through", "policy=request_delegation"),
            ("request_applied=off", "request_applied=on"),
            ("legacy_p0.present=on", "legacy_p0.present=off"),
            ("legacy_p0.state=execution_unproved", "legacy_p0.state=execution_certified"),
            ("select.present=on;select.version=1;", ""),
            ("select.version=1", "select.version=0"),
            ("select.preflight=preflight_passed", "select.preflight=unqualified_node"),
            ("select.safe=unknown", "safe=unknown"),
            (";g=1;e=1;", ";g=1;e=0;"),
        )
        for before, after in changes:
            with self.subTest(field=before):
                with self.assertRaises(SnapshotError):
                    parse_snapshot(version=3, v3=COMPLETE.replace(before, after))
        with self.assertRaises(SnapshotError):
            parse_snapshot(version=3, v3=COMPLETE + ";select.version=1")
        with self.assertRaises(SnapshotError):
            parse_snapshot(version=3, v3=COMPLETE, v2="v=2;sv=2;s=denied")


if __name__ == "__main__":
    unittest.main()
