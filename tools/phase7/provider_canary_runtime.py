"""Private PostgreSQL installations and functional probes for the provider canary."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import shutil
import signal
import subprocess
import tarfile


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_json(path, value):
    path = Path(path)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")
    temporary.replace(path)


def clean_environment():
    excluded = {"ASAN_OPTIONS", "UBSAN_OPTIONS", "LSAN_OPTIONS", "LD_LIBRARY_PATH", "LD_PRELOAD", "PYTHONPATH",
                "GH_TOKEN", "GITHUB_TOKEN", "GIT_ASKPASS", "SSH_ASKPASS", "SSH_AUTH_SOCK", "MOTHERDUCK_TOKEN",
                "motherduck_token", "CC", "CXX", "CFLAGS", "CXXFLAGS", "CPPFLAGS", "LDFLAGS", "MAKEFLAGS",
                "MFLAGS", "MAKEOVERRIDES", "DESTDIR", "ERROR_ON_WARNING", "CPATH", "C_INCLUDE_PATH",
                "CPLUS_INCLUDE_PATH", "LIBRARY_PATH"}
    excluded_prefixes = ("PG", "DUCKDB_", "BETA_", "QI_", "GITHUB_", "ACTIONS_", "AWS_", "AZURE_", "GIT_")
    env = {key: value for key, value in os.environ.items() if not key.startswith(excluded_prefixes) and key not in excluded}
    env.update(LC_ALL="C", GIT_TERMINAL_PROMPT="0", PYTHONDONTWRITEBYTECODE="1")
    return env


def capture(argv, *, env=None, cwd=None, timeout=120):
    return subprocess.check_output(argv, env=env or clean_environment(), cwd=cwd, text=True, timeout=timeout).strip()


def logged(argv, log, *, env=None, cwd=None, timeout=1800, check=True):
    """Record one subprocess; on timeout stop only its own process group."""
    log = Path(log)
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("wb") as stream:
        process = subprocess.Popen(argv, env=env or clean_environment(), cwd=cwd, stdout=stream,
                                   stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
            stream.write(b"\nCanary subprocess exceeded its declared timeout.\n")
            code = 124
    if check and code:
        raise RuntimeError(f"{Path(str(argv[0])).name} exited with {code}; see {log.name}")
    return code


class CanaryRuntime:
    def __init__(self, source_root, work, evidence, pins, revision, sanitizer):
        self.source = source_root
        self.work = work
        self.evidence = evidence
        self.pins = pins
        self.revision = revision
        self.sanitizer = sanitizer
        self.shell = self.source / ".github/scripts"
        self.pg_build = work / "pg-build"
        self.base = work / "postgres-base"
        self.lanes = {}
        self.engines = {}
        self.user = pwd.getpwuid(os.getuid()).pw_name
        require(os.getuid() != 0, "run the private provider canary as an unprivileged user")
        self.env = clean_environment()
        self.env.update(PG_QI_BUILD_ID=revision, PG_QI_TESTING="0", CLANG_VERSION="18",
                        CC="clang-18", CXX="clang++-18")
        self.sanitizer_logs = evidence / "sanitizer-logs"
        if sanitizer != "none":
            self.sanitizer_logs.mkdir()
            if sanitizer == "address":
                self.env["ASAN_OPTIONS"] = f"detect_leaks=0:abort_on_error=1:detect_stack_use_after_return=0:log_path={self.sanitizer_logs}/asan"
            else:
                self.env["UBSAN_OPTIONS"] = f"print_stacktrace=1:abort_on_error=1:halt_on_error=1:log_path={self.sanitizer_logs}/ubsan"

    def installation(self, prefix):
        config = prefix / "bin/pg_config"
        paths = {field: Path(capture([str(config), f"--{field}"], env=self.env)).resolve()
                 for field in ("bindir", "pkglibdir", "sharedir", "libdir", "includedir-server", "pgxs")}
        require(all(path.is_relative_to(prefix.resolve()) for path in paths.values()),
                "pg_config resolves outside its private prefix")
        require(os.access(paths["pkglibdir"], os.W_OK) and os.access(paths["sharedir"] / "extension", os.W_OK),
                "private installation is not writable by the canary user")
        require(capture([str(config), "--version"], env=self.env) == "PostgreSQL 18.7", "unexpected PostgreSQL build")
        return config, paths

    def build_postgres(self):
        self.pg_build.mkdir()
        env = dict(self.env, RUNNER_TEMP=str(self.pg_build), PG_SOURCE_PREFIX=str(self.base), PG_SOURCE_WITH_CONTRIB="1")
        logdir = self.evidence / "postgres-build"
        logged(["bash", str(self.shell / "ci-build-postgresql-source.sh"), "18", self.sanitizer],
               logdir / "postgres.log", env=env, timeout=2400)
        config, paths = self.installation(self.base)
        source = capture(["git", "-C", str(self.pg_build / "postgresql-18-source"), "rev-parse", "HEAD"])
        env["PG_CONFIG"] = str(config)
        self.build_id = capture(["bash", str(self.shell / "ci-postgres-build-id.sh"), "18", source], env=env)
        env["PG_QI_POSTGRES_BUILD_ID"] = self.build_id
        logged(["bash", str(self.shell / "ci-build-install-pg-qi.sh"), "18", str(logdir / "pg_qi")],
               logdir / "router.log", cwd=self.source, env=env)
        logged(["bash", str(self.shell / "ci-production-boundary.sh"), "18", str(logdir)],
               logdir / "boundary.log", cwd=self.source, env=env)
        require(capture(["git", "-C", str(self.source), "rev-parse", "HEAD"], env=env) == self.revision,
                "pg_qi source revision changed during build")
        logged(["git", "-C", str(self.source), "diff", "HEAD", "--exit-code"],
               logdir / "source-diff.log", env=env)
        self.base_hashes = {"postgres": sha256(paths["bindir"] / "postgres"), "pg_qi.so": sha256(paths["pkglibdir"] / "pg_qi.so")}
        return {"postgres_source": source, "postgres_build_id": self.build_id, "hashes": self.base_hashes,
                "version": capture([str(config), "--version"], env=env),
                "compiler": capture([str(config), "--cc"], env=env)}

    def prepare_engine(self, source, gitlink, env, logdir):
        logged(["git", "-C", str(source), "submodule", "update", "--init", "--recursive", "--depth=1"],
               logdir / "submodules.log", env=env, timeout=1200)
        observed = capture(["git", "-C", str(source / "third_party/duckdb"), "rev-parse", "HEAD"], env=env)
        require(observed == gitlink, "DuckDB checkout differs from the upstream gitlink")
        status = capture(["git", "-C", str(source), "submodule", "status", "--recursive"], env=env)
        require(bool(status) and all(re.fullmatch(r"\s*[0-9a-f]{40} .+", line) for line in status.splitlines()),
                "submodule checkout is incomplete or differs from its gitlink")
        (logdir / "submodule-identities.txt").write_text(status + "\n")
        destination = source / "third_party/duckdb/build/release/src/libduckdb.so"
        flags = ["DUCKDB_GEN=ninja", "DUCKDB_CC=clang-18", "DUCKDB_CXX=clang++-18"]
        if self.sanitizer == "address":
            flags.append("DUCKDB_SANITIZER=address")
        prebuilt = gitlink == self.pins["DUCKDB_SHA"] and self.sanitizer != "address"
        if prebuilt:
            flags = []
        key = (gitlink, self.sanitizer)
        if key in self.engines:
            cached, expected = self.engines[key]
            require(sha256(cached) == expected, "cached DuckDB binary changed")
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(cached, destination)
        elif prebuilt:
            archive = self.work / "duckdb-shared-libs-linux-amd64.tar.gz"
            release = self.pins["DUCKDB_QUALIFIED_RELEASE"]
            url = f"https://github.com/duckdb/duckdb/releases/download/{release}/{archive.name}"
            logged(["curl", "--fail", "--location", "--retry", "3", url, "--output", str(archive)],
                   logdir / "duckdb-download.log", timeout=600)
            require(sha256(archive) == self.pins["DUCKDB_QUALIFIED_ARCHIVE_SHA256"], "DuckDB release checksum mismatch")
            destination.parent.mkdir(parents=True, exist_ok=True)
            with tarfile.open(archive, "r:gz") as bundle:
                member = bundle.getmember("libduckdb.so")
                require(member.isfile(), "DuckDB archive member is not a regular file")
                with bundle.extractfile(member) as library, destination.open("xb") as output:
                    shutil.copyfileobj(library, output)
        else:
            logged(["make", "-C", str(source), "-j2", *flags, "duckdb"], logdir / "duckdb-build.log",
                   env=env, timeout=5400)
        require(destination.is_file() and destination.stat().st_size > 0, "DuckDB build has no library")
        digest = sha256(destination)
        if key not in self.engines:
            cached = self.work / f"duckdb-{gitlink}-{self.sanitizer}.so"
            shutil.copyfile(destination, cached)
            self.engines[key] = (cached, digest)
        require(self.engines[key][1] == digest, "DuckDB library differs between canary lanes")
        return flags, digest, "pinned-release-archive" if prebuilt else "source"

    def build_provider(self, lane, source, identity):
        prefix = self.work / f"prefix-{lane}"
        shutil.copytree(self.base, prefix, symlinks=True)
        config, paths = self.installation(prefix)
        require(self.base_hashes == {"postgres": sha256(paths["bindir"] / "postgres"),
                                    "pg_qi.so": sha256(paths["pkglibdir"] / "pg_qi.so")},
                "private provider prefix differs from the PostgreSQL and router base")
        # Upstream replaces the environment value 1 with -Werror. A make
        # command-line assignment overrides that replacement and passes 1 to clang.
        env = dict(self.env, PG_CONFIG=str(config), PG_QI_POSTGRES_BUILD_ID=self.build_id,
                   RUNNER_TEMP=str(self.pg_build), ERROR_ON_WARNING="1")
        logdir = self.evidence / lane / "build"
        flags, duckdb_digest, engine_mode = self.prepare_engine(source, identity["duckdb_gitlink"], env, logdir)
        options = [*flags, "CC=clang-18", "CXX=clang++-18"]
        logged(["make", "-C", str(source), "-j2", *options], logdir / "provider-build.log", env=env, timeout=2400)
        logged(["make", "-C", str(source), *options, "install"], logdir / "provider-install.log", env=env)
        require(capture(["git", "-C", str(source), "rev-parse", "HEAD"], env=env) == identity["commit"] and
                capture(["git", "-C", str(source), "rev-parse", "HEAD^{tree}"], env=env) == identity["tree"],
                "provider source identity changed during build")
        logged(["git", "-C", str(source), "diff", "HEAD", "--exit-code", "--ignore-submodules=dirty"],
               logdir / "source-diff.log", env=env)
        logged(["git", "-C", str(source), "submodule", "foreach", "--recursive", "git diff HEAD --exit-code"],
               logdir / "submodule-diff.log", env=env)
        pglib = paths["pkglibdir"]
        installed = {name: pglib / name for name in ("pg_qi.so", "pg_duckdb.so", "libduckdb.so")}
        installed["postgres"] = paths["bindir"] / "postgres"
        hashes = {name: sha256(path) for name, path in installed.items()}
        require(hashes["pg_duckdb.so"] == sha256(source / "pg_duckdb.so") and hashes["libduckdb.so"] == duckdb_digest,
                "installed provider or DuckDB differs from its own build")
        require(hashes["postgres"] == self.base_hashes["postgres"] and hashes["pg_qi.so"] == self.base_hashes["pg_qi.so"],
                "provider installation changed the PostgreSQL or router binary")
        attestation = re.findall(r"^pg_duckdb\.local_select\.\d+$", capture(["strings", str(installed["pg_duckdb.so"])], env=env), re.M)
        if lane == "patched":
            require(len(attestation) == 1, "patched provider attestation missing or ambiguous")
        coverage = {}
        if self.sanitizer != "none":
            pattern = r"__asan_report_(load|store)" if self.sanitizer == "address" else r"__ubsan_handle_"
            for name, path in installed.items():
                if name == "libduckdb.so" and self.sanitizer == "undefined":
                    coverage[name] = "uninstrumented pinned or source engine"
                    continue
                # The executable can link the sanitizer runtime statically. Inspect
                # a built backend object, as the qualified beta recipe does.
                if name == "postgres":
                    path = self.pg_build / "postgresql-18-build/src/backend/executor/execMain.o"
                symbols = capture(["nm", "--undefined-only", str(path)], env=env)
                (logdir / f"{name}-sanitizer-imports.txt").write_text(symbols + "\n")
                require(re.search(pattern, symbols), f"missing {self.sanitizer} instrumentation: {name}")
                coverage[name] = self.sanitizer
        linkage = capture(["ldd", str(installed["pg_duckdb.so"])], env=env)
        require("not found" not in linkage, "provider has missing shared libraries")
        linked_engine = re.findall(r"(?m)^\s*libduckdb\.so\s+=>\s+(\S+)", linkage)
        require(len(linked_engine) == 1 and Path(linked_engine[0]).resolve() == installed["libduckdb.so"].resolve(),
                "provider links a different DuckDB library")
        (logdir / "ldd.txt").write_text(linkage + "\n")
        self.lanes[lane] = {"prefix": prefix, "paths": paths, "env": env, "installed": installed, "hashes": hashes}
        return {"source": identity, "hashes": hashes, "duckdb_build_mode": engine_mode,
                "provider_attestation": attestation, "sanitizer_coverage": coverage}

    @contextmanager
    def cluster(self, lane, name, *, force=False, include_router=True):
        variant = self.lanes[lane]
        directory = self.work / lane / name
        directory.mkdir(parents=True)
        socket = directory / "socket"
        socket.mkdir(mode=0o700)
        data = directory / "data"
        bindir = variant["paths"]["bindir"]
        pg_ctl = str(bindir / "pg_ctl")
        env = dict(variant["env"], PGHOST=str(socket), PGPORT="5432", PGUSER=self.user, PGDATABASE="postgres")
        logdir = self.evidence / lane / name
        logged([str(bindir / "initdb"), "--no-sync", "--no-locale", "--encoding=UTF8", "--auth=trust", "-D", str(data)],
               logdir / "initdb.log", env=env)
        preload = "pg_duckdb,pg_qi" if include_router else "pg_duckdb"
        options = ["-k", str(socket), "-p", "5432", "-c", "listen_addresses=", "-c", f"shared_preload_libraries={preload}",
                   "-c", f"duckdb.force_execution={'on' if force else 'off'}", "-c", "duckdb.postgres_role=duckdb_group",
                   "-c", "duckdb.enable_external_access=off", "-c", "duckdb.autoinstall_known_extensions=off",
                   "-c", "duckdb.autoload_known_extensions=off", "-c", "duckdb.threads=1", "-c", "duckdb.async_threads=0",
                   "-c", "duckdb.max_workers_per_postgres_scan=0"]
        try:
            logged([pg_ctl, "-D", str(data), "-l", str(logdir / "server.log"), "-w", "-t", "90", "start",
                    "-o", shlex.join(options)], logdir / "start.log", env=env, timeout=120)
            psql = str(bindir / "psql")
            current = capture([psql, "-XqAt", "-v", "ON_ERROR_STOP=1", "postgres", "-c",
                               "SELECT current_setting('data_directory'), current_setting('server_version'), current_setting('listen_addresses')"], env=env)
            require(current == f"{data}|18.7|", "connected cluster is not the private PostgreSQL server")
            pid = int((data / "postmaster.pid").read_text().splitlines()[0])
            executable = Path(f"/proc/{pid}/exe")
            hashes = {"postgres": sha256(executable)}
            mappings = {"postgres": str(executable.resolve())}
            require(executable.resolve() == variant["installed"]["postgres"].resolve(), "unexpected running postgres")
            libraries = ("pg_duckdb.so", "libduckdb.so", "pg_qi.so") if include_router else ("pg_duckdb.so", "libduckdb.so")
            for name in libraries:
                mapped, digest = capture(["python3", str(self.shell / "ci-mapped-file.py"), str(pid), "/" + re.escape(name)],
                                         env=env).split("\t")
                require(Path(mapped).resolve() == variant["installed"][name].resolve(), f"unexpected loaded {name}")
                hashes[name] = digest
                mappings[name] = mapped
            require(all(digest == variant["hashes"][name] for name, digest in hashes.items()), "running binary hashes differ from the lane")
            write_json(logdir / "runtime.json", {"postmaster_pid": pid, "server_version": "18.7", "hashes": hashes,
                                                 "mapped_paths": mappings})
            yield env, psql, logdir
        finally:
            if (data / "postmaster.pid").exists():
                logged([pg_ctl, "-D", str(data), "-m", "fast", "-w", "stop"], logdir / "stop.log", env=env, timeout=120)
            require(not (data / "postmaster.pid").exists(), "private test cluster is still active")

    def stock_native(self, lane):
        with self.cluster(lane, "native-fallback") as (env, _, logdir):
            output = logdir / "receipt.txt"
            logged(["bash", str(self.source / "tests/phase7/select_carrier/check_stock.sh"), str(output)],
                   logdir / "test.log", env=env)
            require(output.read_text().splitlines() == ["2|30", "2|30", "not_observed;reason=provider;engine=postgresql"],
                    "stock provider did not retain the native fallback")
        return {"receipt": "not_observed;reason=provider;engine=postgresql", "native_result": "2|30"}

    def error_regression(self, lane, source):
        variant = self.lanes[lane]
        tests = source / "test/regression"
        require((tests / "sql/issue_1157.sql").is_file() and (tests / "expected/issue_1157.out").is_file(),
                "upstream named error regression is unavailable")
        with self.cluster(lane, "error-regression", force=True, include_router=False) as (env, psql, logdir):
            logged([psql, "-XqAt", "-v", "ON_ERROR_STOP=1", "postgres", "-c", "CREATE EXTENSION pg_duckdb"],
                   logdir / "extension.log", env=env)
            regress = variant["paths"]["pkglibdir"] / "pgxs/src/test/regress/pg_regress"
            require(regress.is_file(), "private PostgreSQL pg_regress is unavailable")
            logged([str(regress), "--use-existing", "--dbname=postgres", f"--bindir={variant['paths']['bindir']}",
                    f"--inputdir={tests}", f"--outputdir={logdir}", "issue_1157"], logdir / "regression.log", env=env, timeout=180)
            result = logdir / "results/issue_1157.out"
            require(result.is_file(), "upstream error regression retained no result")
            require(capture([psql, "-XqAt", "-v", "ON_ERROR_STOP=1", "postgres", "-c", "SELECT 42"], env=env) == "42",
                    "backend did not recover after the error regression")
        return {"test": "issue_1157", "sql_sha256": sha256(tests / "sql/issue_1157.sql"),
                "expected_sha256": sha256(tests / "expected/issue_1157.out"), "result_sha256": sha256(result)}

    def patched_functional(self, lane, source):
        variant = self.lanes[lane]
        with self.cluster(lane, "loaded-identity") as (env, psql, logdir):
            mode = capture([psql, "-XqAt", "-v", "ON_ERROR_STOP=1", "postgres", "-c",
                            "CREATE EXTENSION pg_duckdb; CREATE EXTENSION pg_qi; SHOW pg_qi.routing_mode"], env=env)
            (logdir / "router-mode.txt").write_text(mode + "\n")
            require(mode == "off", "router is not default off")
        env = dict(variant["env"], PG_DUCKDB_SOURCE=str(source))
        if self.sanitizer == "address":
            env["QI_SELECT_ADDRESS_BASELINE"] = "postmaster"
        suites = self.source / "tests/phase7/select_carrier"
        tests = {"carrier": suites / "check.sh", "provider": suites / "check_provider.sh",
                 "qualified": suites / "check_qualified.sh", "pgss": self.source / "tests/phase7/pgss_probe/check.sh"}
        completed = []
        for name, script in tests.items():
            directory = self.work / lane / f"suite-{name}"
            logdir = self.evidence / lane / f"suite-{name}"
            try:
                logged(["bash", str(script), str(directory)], logdir / "suite.log", env=env, timeout=1200)
                completed.append(name)
            finally:
                self.retain_suite(directory, logdir)
                data = directory / "data"
                if (data / "postmaster.pid").exists():
                    logged([str(variant["paths"]["bindir"] / "pg_ctl"), "-D", str(data), "-m", "fast", "-w", "stop"],
                           logdir / "recovery-stop.log", env=env, timeout=120)
                    raise RuntimeError("functional suite left its private cluster active")
        require(all(sha256(path) == variant["hashes"][name] for name, path in variant["installed"].items()),
                "functional suite changed its installed binaries")
        require(capture(["git", "-C", str(self.source), "rev-parse", "HEAD"], env=env) == self.revision,
                "pg_qi source revision changed during functional tests")
        logged(["git", "-C", str(self.source), "diff", "HEAD", "--exit-code"],
               self.evidence / lane / "functional-source-diff.log", env=env)
        pgss_scope = ("native accounting (address-sanitized no-site chain)" if self.sanitizer == "address"
                      else "four profiles, attribution, native refusal, nested accounting and cancellation")
        return {"suites": completed, "scope": "synthetic actual-engine receipts, parity and native refusals",
                "pgss_scope": pgss_scope}

    @staticmethod
    def retain_suite(directory, destination):
        suffixes = {".log", ".txt", ".json", ".jsonl", ".sha256", ".out", ".tsv", ".sql", ".h", ".conf"}
        for path in directory.rglob("*"):
            relative = path.relative_to(directory)
            if path.is_file() and not path.is_symlink() and path.suffix in suffixes and not {"data", "socket"}.intersection(relative.parts):
                target = destination / "retained" / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)

    def verify_sanitizer_reports(self):
        reports = [path for path in self.sanitizer_logs.rglob("*") if path.is_file() and path.stat().st_size]
        require(not reports, "sanitizer reported an error; see retained sanitizer logs")
        signature = re.compile(r"AddressSanitizer:|UndefinedBehaviorSanitizer:|LeakSanitizer:|\bruntime error:")
        for log in (path for path in self.evidence.rglob("*") if path.suffix in {".log", ".txt", ".out"}):
            with log.open(errors="replace") as stream:
                require(not any(signature.search(line) for line in stream),
                        f"sanitizer reported an error in {log.relative_to(self.evidence)}")
        return {"reports": 0, "sanitizer": self.sanitizer}
