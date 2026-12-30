import gzip
import hashlib
import io
import json
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from scripts.beta import evidence


REVISION = "1" * 40
WORKFLOW_RUN = "https://github.com/owner/project/actions/runs/123"


class BetaEvidenceTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.archive = self.root / "source.tar.gz"
        with tarfile.open(self.archive, "w:gz", pax_headers={"comment": REVISION}) as tar:
            data = b"qualification input\n"
            member = tarfile.TarInfo("README.md")
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))

    def test_reservation_controls_required_for_the_archived_test_source(self):
        self.assertIsNone(evidence.archive_reservation_sources(self.archive))
        with tarfile.open(self.archive, "w:gz") as tar:
            for name in evidence.SEAL_RESERVATION_SOURCES.values():
                data = name.encode()
                member = tarfile.TarInfo(name)
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))
        expected = {name: hashlib.sha256(path.encode()).hexdigest()
                    for name, path in evidence.SEAL_RESERVATION_SOURCES.items()}
        self.assertEqual(evidence.archive_reservation_sources(self.archive), expected)
        with self.assertRaisesRegex(ValueError, "missing measured seal reservation controls"):
            evidence.verify_reservation_controls(self.root, {}, {}, expected)

    def lane(self, mode, origin, monitored=False, stats_confidence=False):
        root = self.root / mode
        build, qualification, output = root / "build", root / "qualification", root / "evidence"
        build.mkdir(parents=True)
        qualification.mkdir()
        manifest = f"pg_qi_revision={REVISION}\nsanitizer={mode}\n"
        manifest += "".join(f"{key}={'2' * 40}\n" for key in evidence.PINS)
        if monitored:
            manifest += f"pg_stat_statements.so_elf_build_id={'3' * 40}\n"
            pgss = qualification / "pgss"
            pgss.mkdir()
            (pgss / "binaries.sha256").write_text("test checksums\n")
            if mode == "address":
                (pgss / "result.txt").write_text("PGSS native accounting PASS (fixture)\n")
                (pgss / "asan.json").write_text("{}\n")
                (pgss / "asan-postmaster.log").write_text("test hook verification\n")
            else:
                (pgss / "result.txt").write_text("PGSS fixture PASS (fixture)\n")
                for track in ("top", "all"):
                    for planning in ("off", "on"):
                        profile = f"{track}-{planning}"
                        directory = pgss / profile
                        directory.mkdir()
                        for name in ("attribution.json", "controls.json", "build_ids.h", "binaries.sha256"):
                            (directory / name).write_text("fixture evidence\n")
                        (pgss / f"{profile}-postmaster.log").write_text("test hook verification\n")
                for scenario in ("before-provider", "before-router", "after-provider",
                                 "unknown-inner", "unknown-outer", "wrong-build"):
                    (pgss / f"{scenario}.json").write_text("{}\n")
        (build / "build.exit").write_text("0\n")
        for name in ("install.sha256", "sources.sha256"):
            (build / name).write_text("test checksum\n")
        for directory in (build, qualification):
            (directory / "manifest.txt").write_text(manifest)
        (qualification / "qualification.exit").write_text("0\n")
        (qualification / "result.txt").write_text(f"Qualified beta PASS {REVISION}\n")
        (qualification / "functional.status").write_text("PASS\n")
        (qualification / "sanitizer.status").write_text("NOT_RUN\n" if mode == "none" else "PASS\n")
        (qualification / "measurement.status").write_text("PASS\n" if mode == "none" else "NOT_RUN\n")
        if mode == "none":
            measured = qualification / "measure" / "site"
            measured.mkdir(parents=True)
            (qualification / "measurement-directory.txt").write_text(str(measured) + "\n")
            for name in evidence.MEASUREMENT_FILES:
                (measured / name).write_text("test measurement\n")
        else:
            coverage = dict.fromkeys(evidence.COMPONENTS, mode)
            if monitored:
                coverage["pg_stat_statements"] = mode
            if mode == "undefined":
                coverage["duckdb"] = "prebuilt"
            (qualification / "sanitizer-coverage.txt").write_text(
                "".join(f"{component}={kind}\n" for component, kind in coverage.items()))
            option_name = "ASAN_OPTIONS" if mode == "address" else "UBSAN_OPTIONS"
            (qualification / "sanitizer-options.txt").write_text(f"{option_name}=abort_on_error=1:log_path=/private\n")
        if stats_confidence:
            (qualification / "stats-confidence.status").write_text("PASS\n")
            for suite in ("stats-reference", "stats-fixture"):
                directory = qualification / suite
                directory.mkdir()
                for name in ("observations.json", "binaries.sha256", "build_ids.h", "test.log"):
                    (directory / name).write_text("stats confidence evidence\n")
            (qualification / "stats-fixture/fixture-binding.h").write_text("fixture binding\n")
            (qualification / "stats-fixture/fixture-seal.log").write_text("fixture verification\n")
            if monitored:
                (pgss / "fixture-binding.h").write_text("PGSS fixture binding\n")
        evidence.collect(SimpleNamespace(build=build, qualification=qualification, output=output,
                                         archive=self.archive, revision=REVISION, origin=origin,
                                         run_url=WORKFLOW_RUN if origin != "azure" else None, sanitizer=mode))
        return output / "evidence.json"

    def release(self, uninstrumented_origin="push", archive=None, monitored=False):
        lanes = [self.lane("none", uninstrumented_origin, monitored),
                 self.lane("address", "azure", monitored), self.lane("undefined", "azure", monitored)]
        return SimpleNamespace(archive=archive or self.archive, revision=REVISION, evidence=lanes)

    def test_site_shutdown_log_retains_worker_failure(self):
        script = Path(__file__).resolve().parents[2] / "tools/phase7/select_site/check-server-log.sh"
        log = self.root / "postmaster.log"
        log.write_text("LOG: database system is shut down\n")
        self.assertEqual(subprocess.run(["bash", script, log], capture_output=True).returncode, 0)
        with log.open("a") as stream:
            stream.write('TRAP: failed Assert("guard lock released")\n'
                         'LOG: background worker "pg_qi measured seal" terminated by signal 6\n')
        self.assertNotEqual(subprocess.run(["bash", script, log], capture_output=True).returncode, 0)

    def test_exact_archive_and_three_completed_lanes_pass(self):
        record = evidence.check_release(self.release())
        self.assertEqual(record["technical_status"], "PASS")
        self.assertEqual(record["lanes"]["none"]["sanitizer"], "NOT_RUN")
        self.assertEqual(record["lanes"]["address"]["sanitizer"], "PASS")
        raw = (self.root / "address/evidence/evidence.json").read_text()
        self.assertIn("abort_on_error", raw)
        self.assertNotIn("/private", raw)

    def test_monitored_fixture_evidence_and_instrumentation_required(self):
        args = self.release(monitored=True)
        self.assertEqual(evidence.check_release(args)["technical_status"], "PASS")
        index = args.evidence[0]
        record = json.loads(index.read_text())
        record["files"].pop("pgss/top-off/build_ids.h")
        index.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, "missing the PGSS fixture evidence"):
            evidence.check_release(args)

    def test_collect_retains_stats_confidence_receipts_and_fixture_binding(self):
        index = self.lane("none", "push", monitored=True, stats_confidence=True)
        record = json.loads(index.read_text())
        self.assertEqual(record["status"]["stats-confidence"], "PASS")
        names = {"qualification/stats-confidence.status", "stats-reference/observations.json",
                 "stats-reference/binaries.sha256", "stats-reference/build_ids.h",
                 "stats-fixture/observations.json", "stats-fixture/binaries.sha256",
                 "stats-fixture/build_ids.h", "stats-fixture/fixture-binding.h",
                 "stats-fixture/fixture-seal.log", "pgss/fixture-binding.h"}
        self.assertTrue(names <= record["files"].keys())
        for name in names:
            self.assertEqual(record["files"][name], evidence.sha256(index.parent / name))

    def test_seal_control_pass_without_receipts_is_rejected(self):
        root = self.root / "seal-check"
        root.mkdir()
        (root / "seal-check-report.json").write_text(json.dumps({"status": "PASS"}))
        with self.assertRaisesRegex(ValueError, "missing or failed measured data seal controls"):
            evidence.verify_seal_controls(self.root, {}, {})

    def test_new_measured_archive_requires_actual_seal_evidence(self):
        with tarfile.open(self.archive, "w:gz", pax_headers={"comment": REVISION}) as tar:
            data = b"real measured seal implementation\n"
            member = tarfile.TarInfo("tools/phase7/select_site/site_measurement_seal.h")
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
        with self.assertRaisesRegex(ValueError, "missing measured data seal evidence"):
            self.lane("none", "push")

    def test_pull_request_measurement_is_not_release_evidence(self):
        with self.assertRaisesRegex(ValueError, "measurement needs PASS"):
            evidence.check_release(self.release("pull_request"))

    def test_repacked_archive_is_a_different_release_asset(self):
        repacked = self.root / "repacked.tar.gz"
        repacked.write_bytes(gzip.compress(gzip.decompress(self.archive.read_bytes()), compresslevel=1, mtime=0))
        with self.assertRaisesRegex(ValueError, "different source archive"):
            evidence.check_release(self.release(archive=repacked))

    def test_changed_retained_file_fails_verification(self):
        args = self.release()
        (args.evidence[0].parent / "qualification/functional.status").write_text("FAIL\n")
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            evidence.check_release(args)

    def test_incomplete_build_keeps_skipped_gate_states(self):
        build = self.root / "incomplete"
        build.mkdir()
        (build / "build.exit").write_text("1\n")
        record = evidence.collect(SimpleNamespace(build=build, qualification=self.root / "skipped",
                                                 output=self.root / "record", archive=self.archive,
                                                 revision=REVISION, origin="azure", run_url=None, sanitizer="address"))
        self.assertEqual(record["status"]["build"], "FAIL")
        self.assertEqual(record["status"]["functional"], "NOT_RUN")
        self.assertEqual(record["status"]["sanitizer"], "NOT_RUN")


class LicenceDistributionTest(unittest.TestCase):
    repository = Path(__file__).resolve().parents[2]

    def test_retained_licences_and_shared_headers(self):
        root = self.repository
        self.assertIn(b"GNU AFFERO GENERAL PUBLIC LICENSE", (root / "LICENSE").read_bytes()[:150])
        self.assertEqual(
            hashlib.sha256((root / "LICENSES/Apache-2.0.txt").read_bytes()).hexdigest(),
            "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30",
        )
        self.assertIn("CC0 1.0 Universal", (root / "LICENSES/CC0-1.0.txt").read_text())
        self.assertIn("Attribution 4.0 International", (root / "LICENSES/CC-BY-4.0.txt").read_text())
        self.assertIn("SPDX-License-Identifier: AGPL-3.0-only", (root / "src/pg_qi.c").read_text())
        inventory = (root / "providers/pg_duckdb/patch-inventory.md").read_text()
        for header in ("qi_loaded_build_id.h", "qi_select_provider.h", "pgduckdb_local_operators.h",
                       "pgduckdb_local_read.h", "pgduckdb_local_types.h"):
            data = (root / "src/include/pg_qi" / header).read_bytes()
            self.assertIn(hashlib.sha256(data).hexdigest(), inventory, header)
            self.assertNotIn(b"SPDX-License-Identifier: AGPL", data, header)

    def test_source_and_runtime_licence_files_are_exact(self):
        root = self.repository
        if not (root / ".git").exists():
            self.skipTest("exact revision archive test requires a Git checkout")
        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
        tracked = set(subprocess.check_output(["git", "ls-files", "-z"], cwd=root)
                      .decode().strip("\0").split("\0"))
        rows = (root / "LICENSE_MAP.tsv").read_text().splitlines()
        paths = [line.split("\t", 1)[0] for line in rows[1:]]
        self.assertEqual(len(paths), len(set(paths)), "duplicate paths in source licence map")
        self.assertEqual(tracked, set(paths))
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "licences" / "pg_qi"
            archive = Path(temporary) / "pg_qi-source.tar.gz"
            subprocess.run(
                ["bash", ".github/scripts/ci-copy-pg-qi-notices.sh", str(output), revision, str(archive)],
                cwd=root, check=True,
            )
            self.assertEqual((output / "SOURCE_REVISION").read_text(), revision + "\n")
            required = ("LICENSE", "NOTICE", "LICENSING.md", "LICENSE_MAP.tsv",
                        "LICENSES/Apache-2.0.txt", "LICENSES/CC0-1.0.txt", "LICENSES/CC-BY-4.0.txt")
            with tarfile.open(archive, "r:gz") as tar:
                self.assertEqual({member.name for member in tar if member.isfile()}, tracked)
                for name in required:
                    expected = subprocess.check_output(["git", "show", f"{revision}:{name}"], cwd=root)
                    self.assertEqual((output / name).read_bytes(), expected, name)
                    self.assertEqual(tar.extractfile(name).read(), expected, name)
                for name in ("providers/pg_duckdb/LICENSE",
                             "providers/pg_duckdb/notices/duckdb-data/cldr-48-LICENSE",
                             "providers/pg_duckdb/notices/duckdb-data/ucd-17-LICENSE",
                             "providers/pg_duckdb/notices/duckdb-data/icu-data-LICENSE",
                             "providers/pg_duckdb/notices/duckdb-data/iana-tzdb-2026f-LICENSE"):
                    self.assertEqual(tar.extractfile(name).read(), (root / name).read_bytes(), name)


if __name__ == "__main__":
    unittest.main()
