import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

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

    def functional(self, passed=True, grouped=False, measured=False, interrupted=False):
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
        (qualification / "measurement.status").write_text("PASS\n" if measured else "NOT_RUN\n")
        (qualification / "sanitizer.status").write_text("NOT_RUN\n")
        (qualification / "result.txt").write_text(f"Qualified beta PASS {REVISION}\n")
        for name in (*evidence.CI_FUNCTIONAL_FILES, "stats-reference.log", "stats-fixture.log"):
            (qualification / name).write_text("test functional evidence\n")
        if grouped:
            (qualification / "qualified.log").write_text("PASS grouped COUNT/SUM: test\n")
        (qualification / "pgss").mkdir()
        (qualification / "pgss/result.txt").write_text("PGSS fixture PASS (test)\n")
        if interrupted:
            site = qualification / "measure-grouped/perf/b.interrupted"
            site.mkdir(parents=True)
            (qualification / "grouped-measurement-directory.txt").write_text(str(site) + "\n")
            (qualification / "prepare-grouped-measurement.log").write_text("preparation log\n")
            (qualification / "grouped-measurement.log").write_text("interrupted measurement\n")
            (qualification / "qualification.exit").write_text("1\n")
            (qualification / "measurement.status").write_text("FAIL\n")
            (site / "measurement-progress.jsonl").write_text('[{"block":0}]\n')
            (site / "training.log").write_text("interrupted phase\n")
        output = self.root / "evidence"
        evidence.collect(SimpleNamespace(build=build, qualification=qualification, output=output, archive=self.archive,
                                         revision=REVISION, origin="pull_request", run_url=RUN_URL, sanitizer="none"))
        return output / "evidence.json"

    def grouped_archive(self):
        source = Path(__file__).resolve().parents[2]
        paths = set(evidence.WORKLOAD_COMMON.values())
        for family in evidence.WORKLOAD_FAMILY.values():
            paths.update("tools/phase7/select_site/" + name for name in family.values())
        paths.update(evidence.SEAL_RESERVATION_SOURCES.values())
        with tarfile.open(self.archive, "w:gz", pax_headers={"comment": REVISION}) as tar:
            for relative in sorted(paths):
                tar.add(source / relative, arcname=relative, recursive=False)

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

    def test_current_source_requires_both_measured_families(self):
        self.grouped_archive()
        index = self.functional(grouped=True, measured=True)
        original = evidence.verify_ci_site

        def verify_site(directory, record, category, family, *args):
            if family == "triple":
                return {"pairs": {"training": 72}}
            return original(directory, record, category, family, *args)

        with patch.object(evidence, "verify_ci_site", side_effect=verify_site) as verifier:
            with self.assertRaisesRegex(ValueError, "missing current CI evidence: .*measurement-grouped/"):
                self.check(index, "differential")
        self.assertEqual([call.args[3] for call in verifier.call_args_list], ["triple", "grouped"])

    def test_interrupted_grouped_attempt_retains_completed_pairs_and_diagnostics(self):
        self.grouped_archive()
        index = self.functional(grouped=True, interrupted=True)
        record = json.loads(index.read_text())
        self.assertEqual(record["status"]["measurement"], "FAIL")
        names = ("measurement-grouped/measurement-progress.jsonl", "measurement-grouped/training.log",
                 "qualification/prepare-grouped-measurement.log", "qualification/grouped-measurement.log",
                 "qualification/grouped-measurement-directory.txt")
        for name in names:
            self.assertEqual(record["files"][name], evidence.sha256(index.parent / name))
        with self.assertRaisesRegex(ValueError, "real measurement required"):
            self.check(index, "measured")

    def test_grouped_workload_must_match_exact_archived_sources(self):
        self.grouped_archive()
        sources = evidence.archive_workload_sources(self.archive)
        site = self.root / "prepared"
        site.mkdir()
        with tarfile.open(self.archive, "r:gz") as tar:
            paths = {**evidence.WORKLOAD_COMMON, **{name: "tools/phase7/select_site/" + source
                                                  for name, source in evidence.WORKLOAD_FAMILY["grouped"].items()}}
            for name, relative in paths.items():
                (site / name).write_bytes(tar.extractfile(relative).read())
        (site / "family.txt").write_text("grouped\n")

        def write_manifest():
            (site / "prepared-workload.sha256").write_text("".join(
                f"{evidence.sha256(site / name)}  {name}\n" for name in (*paths, "family.txt")))

        write_manifest()
        evidence.verify_workload_sources(site, "grouped", sources["grouped"])
        with self.assertRaises(ValueError):
            evidence.verify_workload_sources(site, "triple", sources["triple"])
        (site / "comparison-heap-proof.sql").write_text("changed proof\n")
        write_manifest()
        with self.assertRaisesRegex(ValueError, "exact archived family"):
            evidence.verify_workload_sources(site, "grouped", sources["grouped"])

    def test_historical_replay_uses_verified_local_git_bytes(self):
        source = self.root / "checkout"
        source.mkdir()
        contents = {name: ("historical " + name).encode() for name in evidence.REPLAY_SOURCES}
        with tarfile.open(self.archive, "w:gz", pax_headers={"comment": REVISION}) as tar:
            for name, content in contents.items():
                member = tarfile.TarInfo(name)
                member.size = len(content)
                tar.addfile(member, io.BytesIO(content))

        def exact_git(command, **kwargs):
            return SimpleNamespace(stdout=contents[command[-1].split(":", 1)[1]])

        with patch.object(evidence.subprocess, "run", side_effect=exact_git):
            with evidence.historical_replay_source(self.archive, REVISION, source) as replay:
                self.assertEqual({name: (replay / name).read_bytes() for name in contents}, contents)
        with patch.object(evidence.subprocess, "run", return_value=SimpleNamespace(stdout=b"altered")):
            with self.assertRaisesRegex(ValueError, "differs from the local Git revision"):
                with evidence.historical_replay_source(self.archive, REVISION, source):
                    self.fail("different historical source must never be used")
