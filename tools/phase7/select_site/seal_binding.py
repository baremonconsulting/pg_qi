"""Bind a real measurement to the verified heap and exact catalogue statistics."""

import hashlib
import json
import re
import sys
from pathlib import Path


SCHEMA = "pg_qi.select_site.seal.v1"
GROUPED_SCHEMA = "pg_qi.select_site.seal.v2"


def digest_file(path):
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def binding_digest(binding):
    payload = {key: value for key, value in binding.items() if key != "binding_sha256"}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def read_binding(directory):
    binding = json.loads((directory / "seal-binding.json").read_text())
    if binding.get("logical_rows") != 2100000:
        raise ValueError("unsupported measurement seal")
    binding_family(binding)
    if binding.get("binding_sha256") != binding_digest(binding):
        raise ValueError("measurement seal identity differs from its manifest")
    return binding


def binding_family(binding):
    if binding.get("schema") == SCHEMA and binding.get("family", "triple") == "triple":
        return "triple"
    if binding.get("schema") == GROUPED_SCHEMA and binding.get("family") == "grouped":
        required = ("fixture_sha256", "identity_query_sha256", "subject_sha256")
        if all(isinstance(binding.get(key), str) and re.fullmatch(r"[0-9a-f]{64}", binding[key]) for key in required):
            return "grouped"
    raise ValueError("unsupported measurement seal family")


def sample_binding(rows):
    """One actual seal throughout a measured sample set; None for historical records."""
    seals = {row.get("data_seal") for row in rows}
    if seals == {None}:
        return None
    if len(seals) != 1 or any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
                              for value in seals):
        raise ValueError("measurement samples use different or missing data seals")
    return seals.pop()


def write_binding(directory, data):
    family_file = directory / "family.txt"
    family = family_file.read_text().strip() if family_file.is_file() else "triple"
    if family not in ("triple", "grouped"):
        raise ValueError("unknown measurement family")
    lines = (directory / "seal-probe.txt").read_text().splitlines()
    if len(lines) != 3 or lines[0] != "t" or not re.fullmatch(r"[0-9a-f]{64}", lines[1]):
        raise ValueError("the independent logical or catalogue proof failed")
    fields = lines[2].split("|")
    names = ("system_identifier", "timeline", "database", "relation", "tablespace",
             "filenumber", "heap_bytes", "block_size")
    if len(fields) != len(names) + 1 or any(not re.fullmatch(r"[0-9]+", x) for x in fields[:-1]):
        raise ValueError("the heap identity is incomplete")
    identity = dict(zip(names, map(int, fields[:-1]), strict=True))
    relation_path = fields[-1]
    expected_path = f"base/{identity['database']}/{identity['filenumber']}"
    if relation_path != expected_path or any(value <= 0 for value in identity.values()):
        raise ValueError("the measurement seal requires a permanent heap in the default tablespace")
    file = data / relation_path
    if not file.is_file() or file.resolve() != file or file.stat().st_size != identity["heap_bytes"]:
        raise ValueError("the stopped heap does not have the recorded physical identity")
    if identity["heap_bytes"] % identity["block_size"] or identity["heap_bytes"] >= 1024**3:
        raise ValueError("the bounded measurement heap must occupy one complete main fork segment")
    binding = {
        "schema": SCHEMA,
        "logical_rows": 2100000,
        **identity,
        "blocks": identity["heap_bytes"] // identity["block_size"],
        "relation_path": relation_path,
        "catalog_sha256": lines[1],
        "heap_sha256": digest_file(file),
        "catalog_query_sha256": digest_file(directory / "seal-catalog.sql"),
        "logical_query_sha256": digest_file(directory / "comparison-heap-proof.sql"),
    }
    if family == "grouped":
        binding.update(schema=GROUPED_SCHEMA, family=family,
                       fixture_sha256=digest_file(directory / "fixture.sql"),
                       identity_query_sha256=digest_file(directory / "seal-identity.sql"),
                       subject_sha256=digest_file(directory / "grouped_subject.py"))
    binding["binding_sha256"] = binding_digest(binding)
    with (directory / "seal-binding.json").open("x") as stream:
        stream.write(json.dumps(binding, indent=2, sort_keys=True) + "\n")
    with (directory / "site-binding.h").open("x") as stream:
        stream.write("/* Generated from the independently verified real measurement heap. */\n")
        stream.write(f'#define SITE_SEAL_ID "{binding["binding_sha256"]}"\n')
        stream.write(f'#define SITE_SEAL_CATALOG "{binding["catalog_sha256"]}"\n')
        for field in ("system_identifier", "heap_bytes"):
            stream.write(f"#define SITE_SEAL_{field.upper()} UINT64CONST({binding[field]})\n")
        for field in ("timeline", "database", "relation", "tablespace", "filenumber", "blocks", "block_size"):
            stream.write(f"#define SITE_SEAL_{field.upper()} {binding[field]}U\n")
        digest = ", ".join(f"0x{byte:02x}" for byte in bytes.fromhex(binding["heap_sha256"]))
        stream.write(f"static const uint8 site_seal_heap_digest[] = {{{digest}}};\n")
        stream.write("static const char site_seal_catalog_query[] =\n")
        for line in (directory / "seal-catalog.sql").read_text().splitlines(keepends=True):
            stream.write(f"\t{json.dumps(line)}\n")
        stream.write(";\n")


if __name__ == "__main__":
    write_binding(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
