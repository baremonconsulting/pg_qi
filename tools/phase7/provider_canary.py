"""Bounded stock and downstream pg_duckdb compatibility canary."""

from __future__ import annotations

import argparse
import email
from pathlib import Path
import re
import subprocess
import sys

from tools.phase7.provider_canary_runtime import (CanaryRuntime, capture, logged,
                                                  require, sha256, write_json)


ROOT = Path(__file__).resolve().parents[2]
UPSTREAM = "https://github.com/duckdb/pg_duckdb.git"
PATCHES = ROOT / "providers/pg_duckdb/patches"
READY_PATCH = ROOT / "providers/pg_duckdb/upstream-ready/0001-Release-owned-PostgreSQL-error-copy.patch"
SHA = re.compile(r"[0-9a-f]{40}\Z")
STABLE_TAG = re.compile(r"refs/tags/v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(\^\{\})?\Z")
STAGES = ("source", "patch_application", "postgres_build", "stock_build",
          "stock_native_fallback", "patched_build", "patched_functional", "upstream_ready_application",
          "stock_error_regression", "upstream_ready_build", "upstream_ready_native_fallback",
          "upstream_ready_error_regression", "sanitizer_reports")


def select_ref(text: str, channel: str) -> dict:
    refs = {}
    for line in text.splitlines():
        commit, ref = line.split("\t")
        require(SHA.fullmatch(commit) and ref not in refs, "invalid or duplicate upstream reference")
        refs[ref] = commit
    if channel == "main":
        require("refs/heads/main" in refs, "upstream main is unavailable")
        return {"ref": "refs/heads/main", "sha": refs["refs/heads/main"]}
    tags = {tuple(map(int, match.groups()[:3])): ref for ref in refs
            if (match := STABLE_TAG.fullmatch(ref)) and match.group(4) is None}
    require(bool(tags), "no stable upstream release tag")
    ref = tags[max(tags)]
    return {"ref": ref, "sha": refs.get(ref + "^{}", refs[ref]), "tag_object": refs[ref]}


def read_pins() -> dict:
    pins = dict(line.split("=", 1) for line in (ROOT / "deps/pg_duckdb.env").read_text().splitlines()
                if line.strip() and not line.startswith("#"))
    for key in ("PG_DUCKDB_SHA", "PG_DUCKDB_QUALIFIED_TREE", "DUCKDB_SHA"):
        require(SHA.fullmatch(pins[key]), f"invalid dependency pin: {key}")
    require(re.fullmatch(r"[0-9a-f]{64}", pins["DUCKDB_QUALIFIED_ARCHIVE_SHA256"]), "invalid DuckDB archive digest")
    return pins


def patch_manifest() -> list[dict]:
    result = []
    for number, path in enumerate(sorted(PATCHES.glob("*.patch")), 1):
        require(path.name.startswith(f"{number:04d}-"), "non-consecutive downstream patch series")
        message = email.message_from_bytes(path.read_bytes())
        require(bool(message.get("Subject")), f"missing patch subject: {path.name}")
        result.append({"number": number, "name": path.name, "sha256": sha256(path),
                       "subject": " ".join(message["Subject"].split())})
    require(bool(result), "empty downstream patch series")
    return result


def git(source: Path, *args: str) -> str:
    return capture(["git", "-C", str(source), *args])


def source_identity(source: Path) -> dict:
    mode, kind, duckdb, name = git(source, "ls-tree", "HEAD", "third_party/duckdb").split()
    require((mode, kind, name) == ("160000", "commit", "third_party/duckdb") and SHA.fullmatch(duckdb),
            "upstream DuckDB gitlink is unavailable")
    return {"commit": git(source, "rev-parse", "HEAD"), "tree": git(source, "rev-parse", "HEAD^{tree}"),
            "duckdb_gitlink": duckdb}


def copy_source(stock: Path, candidate: Path, revision: str, log: Path) -> None:
    logged(["git", "clone", "--no-hardlinks", "--no-checkout", str(stock), str(candidate)], log, timeout=180)
    git(candidate, "remote", "set-url", "origin", UPSTREAM)
    git(candidate, "checkout", "--detach", revision)
    require(git(candidate, "rev-parse", "HEAD") == revision, "candidate clone changed source")


def apply_series(stock: Path, candidate: Path, patches: list[dict], directory: Path,
                 evidence: Path, pins: dict, approved_series: bool) -> dict:
    evidence.mkdir(parents=True, exist_ok=True)
    baseline = source_identity(stock)
    copy_source(stock, candidate, baseline["commit"], evidence / "clone.log")
    command = ["git", "-C", str(candidate), "-c", "user.name=pg_qi canary",
               "-c", "user.email=build@invalid.example", "-c", "core.hooksPath=/dev/null",
               "-c", "rerere.enabled=false", "am"]
    applied = []
    for patch in patches:
        file = directory / patch["name"]
        require(sha256(file) == patch["sha256"], "patch changed during application")
        log = evidence / f"{patch['number']:04d}.log"
        code = logged([*command, "--no-3way", "--whitespace=nowarn", "--committer-date-is-author-date", str(file)],
                      log, check=False, timeout=120)
        if code:
            (evidence / "conflict-status.txt").write_text(git(candidate, "status", "--porcelain=v1") + "\n")
            state = Path(git(candidate, "rev-parse", "--git-path", "rebase-apply"))
            if not state.is_absolute():
                state = candidate / state
            patch_conflict = state.exists() and "Patch failed at" in log.read_text(errors="replace")
            if state.exists():
                logged([*command, "--show-current-patch=diff"], evidence / "first-conflict.patch", check=False)
                logged([*command, "--abort"], evidence / "abort.log")
            prefix = source_identity(candidate)
            require(git(candidate, "status", "--porcelain=v1") == "", "failed patch left a dirty trial")
            require(prefix == (applied[-1]["identity"] if applied else baseline), "patch failure changed its accepted prefix")
            result = {"status": "PATCH_CONFLICT" if patch_conflict else "FAIL", "base": baseline, "applied": applied,
                      "first_failed_patch": patch, "exit_code": code, "prefix": prefix,
                      "log": str(log.relative_to(evidence.parent))}
            write_json(evidence / "application.json", result)
            return result
        applied.append({"patch": patch["name"], "identity": source_identity(candidate)})
    final = source_identity(candidate)
    require(git(candidate, "status", "--porcelain=v1") == "", "applied tree is dirty")
    matches_pin = (approved_series and baseline["commit"] == pins["PG_DUCKDB_SHA"] and
                   final["tree"] == pins["PG_DUCKDB_QUALIFIED_TREE"] and final["duckdb_gitlink"] == pins["DUCKDB_SHA"])
    result = {"status": "PASS", "base": baseline, "applied": applied, "candidate": final,
              "matches_approved_pin": matches_pin}
    try:
        if approved_series:
            require(final["duckdb_gitlink"] == baseline["duckdb_gitlink"], "downstream changed DuckDB gitlink")
            if baseline["commit"] == pins["PG_DUCKDB_SHA"]:
                require(final["tree"] == pins["PG_DUCKDB_QUALIFIED_TREE"], "approved provider tree differs from pin")
                require(final["duckdb_gitlink"] == pins["DUCKDB_SHA"], "approved DuckDB gitlink differs from pin")
            logged(["bash", str(ROOT / "scripts/beta/check-provider-headers.sh"), str(candidate)], evidence / "headers.log")
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        result.update(status="FAIL", reason=str(exc))
    write_json(evidence / "application.json", result)
    return result


class Canary:
    def __init__(self, args):
        self.args = args
        self.output = args.output.resolve()
        require(not self.output.is_relative_to(ROOT), "canary output must be outside source checkout")
        self.output.mkdir(mode=0o700)
        self.evidence = self.output / "evidence"
        self.work = self.output / "work"
        self.evidence.mkdir(mode=0o700)
        self.work.mkdir(mode=0o700)
        self.stock = self.work / "stock-source"
        self.patched = self.work / "patched-source"
        self.ready = self.work / "upstream-ready-source"
        self.report = {"schema_version": 1, "channel": args.channel, "sanitizer": args.sanitizer,
                       "upstream_ready_requested": args.verify_upstream_ready,
                       "scope": "stock native fallback and synthetic functional compatibility",
                       "measured_qualification": "NOT_RUN", "stages": {name: {"status": "NOT_RUN"} for name in STAGES}}
        self.pins = read_pins()
        self.patches = patch_manifest()
        self.revision = git(ROOT, "rev-parse", "HEAD")
        require(git(ROOT, "status", "--porcelain=v1") == "", "run canary from a clean committed pg_qi source")
        self.report.update(pg_qi={"commit": self.revision, "tree": git(ROOT, "rev-parse", "HEAD^{tree}")},
                           approved_pins=self.pins, patches=self.patches)
        self.runtime = CanaryRuntime(ROOT, self.work, self.evidence, self.pins, self.revision, args.sanitizer)
        self.save()

    def save(self):
        write_json(self.evidence / "report.json", self.report)

    def stage(self, name, operation):
        self.report["stages"][name] = {"status": "RUNNING"}
        self.save()
        try:
            result = operation() or {}
            self.report["stages"][name] = {"status": "PASS", **result}
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            self.report["stages"][name] = {"status": "FAIL", "reason": str(exc)}
        self.save()
        status = self.report["stages"][name]["status"]
        print(f"{self.args.channel}: {name} {status}", flush=True)
        return status == "PASS"

    def prepare_source(self):
        selector = "--heads" if self.args.channel == "main" else "--tags"
        observed = capture(["git", "ls-remote", selector, UPSTREAM])
        (self.evidence / "upstream-refs.txt").write_text(observed + "\n")
        selected = select_ref(observed, self.args.channel)
        self.report["upstream"] = selected
        self.save()
        if self.args.expected_upstream_sha:
            require(selected["sha"] == self.args.expected_upstream_sha, "upstream changed after the planned audit")
        self.stock.mkdir()
        git(self.stock, "init", "-q")
        git(self.stock, "remote", "add", "origin", UPSTREAM)
        logged(["git", "-C", str(self.stock), "fetch", "--depth=1", UPSTREAM, selected["sha"]],
               self.evidence / "fetch.log", timeout=180)
        git(self.stock, "checkout", "--detach", "FETCH_HEAD")
        identity = source_identity(self.stock)
        require(identity["commit"] == selected["sha"], "fetched upstream commit differs from frozen reference")
        return identity

    def run(self):
        if not self.stage("source", self.prepare_source):
            return self.finish()
        patched = self.stage("patch_application", lambda: apply_series(self.stock, self.patched, self.patches,
                             PATCHES, self.evidence / "patch-trial", self.pins, True))
        ready = False
        if self.args.verify_upstream_ready:
            patch = {"number": 1, "name": READY_PATCH.name, "sha256": sha256(READY_PATCH)}
            ready = self.stage("upstream_ready_application", lambda: apply_series(self.stock, self.ready, [patch],
                               READY_PATCH.parent, self.evidence / "upstream-ready-trial", self.pins, False))
        if not self.stage("postgres_build", self.runtime.build_postgres):
            return self.finish()
        if self.stage("stock_build", lambda: self.runtime.build_provider("stock", self.stock, source_identity(self.stock))):
            self.stage("stock_native_fallback", lambda: self.runtime.stock_native("stock"))
            if ready:
                self.stage("stock_error_regression", lambda: self.runtime.error_regression("stock", self.stock))
        if patched and self.stage("patched_build", lambda: self.runtime.build_provider("patched", self.patched, source_identity(self.patched))):
            self.stage("patched_functional", lambda: self.runtime.patched_functional("patched", self.patched))
        if ready and self.stage("upstream_ready_build", lambda: self.runtime.build_provider("upstream-ready", self.ready, source_identity(self.ready))):
            self.stage("upstream_ready_native_fallback", lambda: self.runtime.stock_native("upstream-ready"))
            self.stage("upstream_ready_error_regression", lambda: self.runtime.error_regression("upstream-ready", self.ready))
        if self.args.sanitizer != "none":
            self.stage("sanitizer_reports", self.runtime.verify_sanitizer_reports)
        return self.finish()

    def finish(self):
        required = list(STAGES[:7])
        if self.args.verify_upstream_ready:
            required += list(STAGES[7:12])
        if self.args.sanitizer != "none":
            required.append("sanitizer_reports")
        if self.args.verify_upstream_ready and all(self.report["stages"][name]["status"] == "PASS" for name in
                                                   ("stock_error_regression", "upstream_ready_error_regression")):
            baseline = self.report["stages"]["stock_error_regression"]["result_sha256"]
            candidate = self.report["stages"]["upstream_ready_error_regression"]["result_sha256"]
            self.report["upstream_ready_error_parity"] = "PASS" if baseline == candidate else "FAIL"
        statuses = self.report["stages"]
        for name in required:
            if statuses[name]["status"] == "NOT_RUN":
                statuses[name]["reason"] = "prerequisite stage did not pass"
        passed = all(statuses[name]["status"] == "PASS" for name in required)
        passed = passed and self.report.get("upstream_ready_error_parity", "PASS") == "PASS"
        self.report["status"] = "PASS" if passed else "FAIL"
        self.report["evidence_sha256"] = {str(path.relative_to(self.evidence)): sha256(path) for path in
                                          sorted(self.evidence.rglob("*")) if path.is_file() and path.name != "report.json"}
        self.save()
        print(f"provider compatibility canary {self.report['status']}: {self.evidence / 'report.json'}", flush=True)
        return 0 if passed else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--channel", required=True, choices=("release", "main"))
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--expected-upstream-sha")
    parser.add_argument("--verify-upstream-ready", action="store_true", help="compare the separate generic patch on stock")
    parser.add_argument("--sanitizer", choices=("none", "address", "undefined"), default="none")
    return Canary(parser.parse_args(argv)).run()


if __name__ == "__main__":
    sys.exit(main())
