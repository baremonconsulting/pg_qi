import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tools.phase7 import provider_canary as canary
from tools.phase7.provider_canary_runtime import CanaryRuntime, clean_environment, sha256


class ProviderCanaryTest(unittest.TestCase):
    def test_select_latest_stable_release_and_peeled_commit(self):
        refs = "\n".join(f"{digit * 40}\t{ref}" for digit, ref in (
            ("1", "refs/tags/v1.9.9"), ("2", "refs/tags/v1.10.0"),
            ("3", "refs/tags/v1.10.0^{}"), ("4", "refs/tags/v1.11.0-rc.1"),
            ("5", "refs/tags/v9.00.0"), ("6", "refs/heads/main")))
        self.assertEqual(canary.select_ref(refs, "release"), {
            "ref": "refs/tags/v1.10.0", "sha": "3" * 40, "tag_object": "2" * 40})
        self.assertEqual(canary.select_ref(refs, "main"), {"ref": "refs/heads/main", "sha": "6" * 40})
        with self.assertRaisesRegex(RuntimeError, "duplicate"):
            canary.select_ref(refs + "\n" + refs, "release")
        with self.assertRaisesRegex(RuntimeError, "no stable"):
            canary.select_ref(f"{'a' * 40}\trefs/tags/v2.0.0-rc.1", "release")

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_external_git_database_and_install_overrides_are_removed(self):
        overrides = {name: "unexpected" for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "DESTDIR",
                                                     "PGHOST", "PGSERVICE", "PG_CONFIG", "MAKEFLAGS", "LD_PRELOAD")}
        with patch.dict(os.environ, overrides):
            env = clean_environment()
        self.assertTrue(overrides.keys().isdisjoint(env))

    @staticmethod
    def git(directory, *args):
        return subprocess.check_output(["git", "-C", str(directory), "-c", "user.name=Canary test",
                                        "-c", "user.email=build@invalid.example", *args]).decode().strip()

    def test_patch_conflict_retains_prefix_and_diagnostic(self):
        stock = self.root / "stock"
        stock.mkdir()
        self.git(stock, "init", "-q")
        (stock / "tracked").write_text("base\n")
        (stock / "third_party/duckdb").mkdir(parents=True)
        self.git(stock, "add", "tracked")
        self.git(stock, "update-index", "--add", "--cacheinfo", "160000," + "a" * 40 + ",third_party/duckdb")
        self.git(stock, "commit", "-qm", "base")
        base = self.git(stock, "rev-parse", "HEAD")
        (stock / "tracked").write_text("first change\n")
        self.git(stock, "add", "tracked")
        self.git(stock, "commit", "-qm", "first")
        first = self.git(stock, "rev-parse", "HEAD")
        expected_prefix = canary.source_identity(stock)
        self.git(stock, "checkout", "--detach", base)
        (stock / "tracked").write_text("incompatible second change\n")
        self.git(stock, "add", "tracked")
        self.git(stock, "commit", "-qm", "second")
        second = self.git(stock, "rev-parse", "HEAD")
        patches = self.root / "patches"
        patches.mkdir()
        manifest = []
        for number, revision in enumerate((first, second), 1):
            name = f"{number:04d}.patch"
            (patches / name).write_text(self.git(stock, "format-patch", "-1", "--stdout", revision) + "\n")
            manifest.append({"number": number, "name": name, "sha256": sha256(patches / name)})
        self.git(stock, "checkout", "--detach", base)
        candidate, evidence = self.root / "candidate", self.root / "evidence"
        # A conflicting patch must leave a clean copy of the exact last applied tree.
        result = canary.apply_series(stock, candidate, manifest, patches, evidence, {}, False)
        self.assertEqual(result["status"], "PATCH_CONFLICT")
        self.assertEqual(result["first_failed_patch"], manifest[1])
        self.assertEqual(result["prefix"]["tree"], expected_prefix["tree"])
        self.assertEqual(result["prefix"], result["applied"][0]["identity"])
        self.assertEqual(canary.git(candidate, "status", "--porcelain=v1", "--ignore-submodules=all"), "")
        self.assertEqual(canary.source_identity(stock)["commit"], base)
        self.assertIn("Patch failed at", (evidence / "0002.log").read_text())
        self.assertTrue((evidence / "first-conflict.patch").is_file())
        self.assertEqual(json.loads((evidence / "application.json").read_text()), result)

    def test_conflict_does_not_skip_stock_or_pass_overall(self):
        # Exercise the actual stage scheduler without requiring a database build.
        case = object.__new__(canary.Canary)
        case.evidence = self.root
        case.args = SimpleNamespace(verify_upstream_ready=False, sanitizer="none", channel="main")
        case.report = {"stages": {name: {"status": "NOT_RUN"} for name in canary.STAGES},
                       "measured_qualification": "NOT_RUN"}
        case.stock, case.patched, case.patches, case.pins = Path("stock"), Path("patched"), [], {}
        case.runtime = Mock(spec=CanaryRuntime)
        case.runtime.build_postgres.return_value = {}
        case.runtime.build_provider.return_value = {}
        case.runtime.stock_native.return_value = {}
        with patch.object(case, "prepare_source", return_value={}), \
                patch.object(canary, "apply_series", return_value={"status": "PATCH_CONFLICT"}), \
                patch.object(canary, "source_identity", return_value={}):
            exit_code = case.run()
        case.runtime.build_provider.assert_called_once_with("stock", case.stock, {})
        case.runtime.stock_native.assert_called_once_with("stock")
        case.runtime.patched_functional.assert_not_called()
        self.assertEqual(exit_code, 1)
        self.assertEqual(case.report["status"], "FAIL")
        self.assertEqual(case.report["stages"]["stock_native_fallback"]["status"], "PASS")
        self.assertEqual(case.report["stages"]["patch_application"]["status"], "PATCH_CONFLICT")
        self.assertEqual(case.report["stages"]["patched_functional"]["status"], "NOT_RUN")
        self.assertEqual(case.report["measured_qualification"], "NOT_RUN")

    def test_upstream_ready_requires_equal_regression_results(self):
        case = object.__new__(canary.Canary)
        case.evidence = self.root
        case.args = SimpleNamespace(verify_upstream_ready=True, sanitizer="none")
        case.report = {"stages": {name: {"status": "PASS"} for name in canary.STAGES},
                       "measured_qualification": "NOT_RUN"}
        case.report["stages"]["stock_error_regression"]["result_sha256"] = "1" * 64
        case.report["stages"]["upstream_ready_error_regression"]["result_sha256"] = "2" * 64
        self.assertEqual(case.finish(), 1)
        self.assertEqual(case.report["upstream_ready_error_parity"], "FAIL")
        self.assertEqual(case.report["status"], "FAIL")


if __name__ == "__main__":
    unittest.main()
