import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from scripts.beta import evidence
from scripts.beta.monitored_evidence import PHASES, phase_events


REVISION = "1" * 40
RUN_URL = "https://github.com/owner/project/actions/runs/123"


class CIGateTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.archive = self.root / "archive.tar.gz"
        with tarfile.open(self.archive, "w:gz", pax_headers={"comment": REVISION}) as tar:
            member = tarfile.TarInfo("README.md")
            member.size = 4
            tar.addfile(member, io.BytesIO(b"test"))

    def functional(self, passed=True):
        build, qualification = self.root / "build", self.root / "qualification"
        build.mkdir()
        qualification.mkdir()
        manifest = f"pg_qi_revision={REVISION}\nsanitizer=none\n" + "".join(f"{key}={'2' * 40}\n" for key in evidence.PINS)
        for directory in (build, qualification):
            (directory / "manifest.txt").write_text(manifest)
        (build / "build.exit").write_text("0\n")
        for name in ("install.sha256", "sources.sha256"):
            (build / name).write_text("test checksum\n")
        (qualification / "qualification.exit").write_text("0\n" if passed else "1\n")
        (qualification / "functional.status").write_text("PASS\n" if passed else "FAIL\n")
        (qualification / "stats-confidence.status").write_text("PASS\n")
        (qualification / "measurement.status").write_text("NOT_RUN\n")
        (qualification / "sanitizer.status").write_text("NOT_RUN\n")
        (qualification / "result.txt").write_text(f"Qualified beta PASS {REVISION}\n")
        for name in (*evidence.CI_FUNCTIONAL_FILES, "stats-reference.log", "stats-fixture.log"):
            (qualification / name).write_text("test functional evidence\n")
        (qualification / "pgss").mkdir()
        (qualification / "pgss/result.txt").write_text("PGSS fixture PASS (test)\n")
        output = self.root / "evidence"
        evidence.collect(SimpleNamespace(build=build, qualification=qualification, output=output, archive=self.archive,
                                         revision=REVISION, origin="pull_request", run_url=RUN_URL, sanitizer="none"))
        return output / "evidence.json"

    def check(self, index, gate, revision=REVISION, origin="pull_request"):
        return evidence.check_ci(SimpleNamespace(evidence=index, gate=gate, archive=self.archive, revision=revision,
                                                 origin=origin, run_url=RUN_URL))

    def test_functional_only_cannot_pass_measured_or_delegated_gate(self):
        index = self.functional()
        self.assertEqual(self.check(index, "functional")["status"], "PASS")
        for gate in ("measured", "differential"):
            with self.assertRaisesRegex(ValueError, "real measurement required.*NOT_RUN"):
                self.check(index, gate)

    def test_failed_functional_gate_has_no_green_verdict(self):
        index = self.functional(passed=False)
        for gate in evidence.CI_GATES:
            with self.assertRaisesRegex(ValueError, "functional qualification failed"):
                self.check(index, gate)

    def test_missing_wrong_revision_or_changed_files_fail_closed(self):
        index = self.functional()
        with self.assertRaisesRegex(ValueError, "different source"):
            self.check(index, "functional", revision="4" * 40)
        with self.assertRaisesRegex(ValueError, "different source"):
            self.check(index, "functional", origin="push")
        log = index.parent / "qualification/install.log"
        log.write_text("altered")
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            self.check(index, "functional")
        doc = json.loads(index.read_text())
        del doc["files"]["qualification/install.log"]
        index.write_text(json.dumps(doc))
        with self.assertRaisesRegex(ValueError, "missing current CI evidence"):
            self.check(index, "functional")

    def test_unmonitored_measurement_ledger_requires_every_phase_once(self):
        phases = tuple(phase for phase in PHASES if phase != "pgss")
        ledger = self.root / "qualification-phases.tsv"
        def write(names):
            ledger.write_text("phase\tevent\tutc\texit\n" + "".join(f"{phase}\tstart\ta\t\n{phase}\tend\tb\t0\n" for phase in names))
        write(phases)
        self.assertEqual(phase_events(ledger, phases), (dict.fromkeys(phases, 0), None))
        write(phases[:-1])
        self.assertNotEqual(phase_events(ledger, phases)[0], dict.fromkeys(phases, 0))
        write(phases[:2] + phases[1:])
        with self.assertRaisesRegex(ValueError, "unplanned or duplicate"):
            phase_events(ledger, phases)
