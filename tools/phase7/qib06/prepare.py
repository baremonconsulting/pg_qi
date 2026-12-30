"""Prepare a private cluster for the frozen QIB-06 workload."""

import argparse
import json
import shutil
import subprocess
from pathlib import Path

from . import contract, run


OLTP_RELATIONS = ("qib06.objects", "qib06.edges", "qib06.objects_pkey", "qib06.edges_pkey")


def prepare(base, frozen, corpus_sha256, oltp_sha256, build, site, pilot):
    checksums = {"corpus.json": corpus_sha256, "oltp.sql": oltp_sha256}
    contract.check_seal(frozen, checksums, tuple(checksums))
    corpus = json.loads((frozen / "corpus.json").read_text())
    contract.schedule(corpus)
    if not (base / "PG_VERSION").is_file() or (base / "postmaster.pid").exists():
        raise ValueError("the measured-site PGDATA must be present and stopped")
    if any(path.is_symlink() for path in base.rglob("*")):
        raise ValueError("the measured-site PGDATA must be self-contained")
    run.installed_identity(build, site, site.parent / "calibration.json")
    family = run.site_family(site)
    analytic = "public." + run.analytic_relation(family)
    pilot.mkdir(mode=0o700)
    for name in ("frozen", "socket"):
        (pilot / name).mkdir(mode=0o700)
    for name in checksums:
        shutil.copyfile(frozen / name, pilot / "frozen" / name)
    with (pilot / "frozen/SHA256SUMS").open("x") as stream:
        for name, checksum in checksums.items():
            stream.write(f"{checksum}  {name}\n")
    run.fixture_inputs(pilot)
    shutil.copytree(base, pilot / "data")
    if (base / "postmaster.pid").exists() or (pilot / "data/postmaster.pid").exists():
        raise ValueError("the measured-site PGDATA started during the copy")

    prefix = build / "prefix"
    # The reference guard excludes index DDL while armed. Build the unrelated
    # pilot tables and indexes using native routing before the site is loaded;
    # each measured postmaster independently re-verifies the analytic heap.
    with run.server(pilot, prefix, site, "off", 1, pilot / "setup-server.log",
                    preload="pg_duckdb,pg_qi") as (socket, _):
        psql = (prefix / "bin/psql", "-XqAt", "-h", socket, "-d", "postgres", "-v", "ON_ERROR_STOP=1")
        with (pilot / "setup-fixture.log").open("x") as log:
            subprocess.run([*psql, "-f", pilot / "frozen/oltp.sql"], stdout=log, stderr=subprocess.STDOUT, check=True)
        counts = run.command(*psql, "-c", f"""SELECT
            (SELECT count(*) FROM {analytic}),
            (SELECT count(*) FROM qib06.objects),
            (SELECT count(*) FROM qib06.edges)""")
        if tuple(map(int, counts.split("|"))) != (2100000, corpus["object_fixture_keys"], corpus["edge_fixture_keys"]):
            raise ValueError(f"unexpected prepared fixture counts: {counts}")
        relations = ", ".join(f"'{name}'::regclass" for name in (analytic, *OLTP_RELATIONS))
        paths = run.command(*psql, "-c", f"""SELECT relname, pg_relation_filepath(oid), pg_relation_size(oid)
                                              FROM pg_catalog.pg_class WHERE oid IN ({relations}) ORDER BY oid""")
    with (pilot / "relations.tsv").open("x") as stream:
        stream.write(paths + "\n")
    run.relation_paths(pilot, family)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("base", "frozen", "build", "site", "pilot"):
        parser.add_argument(name, type=Path)
    parser.add_argument("corpus_sha256")
    parser.add_argument("oltp_sha256")
    args = parser.parse_args()
    prepare(args.base.resolve(), args.frozen.resolve(), args.corpus_sha256, args.oltp_sha256,
            args.build.resolve(), args.site.resolve(), args.pilot.resolve())


if __name__ == "__main__":
    main()
