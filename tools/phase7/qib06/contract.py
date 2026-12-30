"""Frozen QIB-06 workload, observations and file identity rules."""

import hashlib
import json
from collections import Counter


MODES = ("postgresql", "off", "shadow", "qualified")
CELLS = ((1, "warm"), (1, "cool"), (4, "warm"), (4, "cool"))
ANALYTIC = ("analytic_literal", "analytic_bind")
REQUEST_SIZES = {"object": 1, "edge": 3, "range": 7, **dict.fromkeys(ANALYTIC, 1)}
BLOCKS_PER_CELL = 12
MEMORY_MAX = 8 * 1024 ** 3
DUCKDB_MAX_MIB = 768
SPILL_MAX_MIB = 512
RUN_SCHEMA = 2
LEGACY_RUN_SCHEMA = 1
BASELINE_SETTINGS = ("shared_preload_libraries", "session_preload_libraries", "local_preload_libraries",
                     "pg_qi.enabled", "pg_qi.routing_mode", "duckdb.force_execution",
                     "qi_select_test.data_seal", "pg_stat_statements.track")
EXTENSION_LIBRARIES = ("pg_qi.so", "pg_duckdb.so", "libduckdb.so", "qi_measured_site.so",
                       "pg_stat_statements.so")


def stock_baseline_valid(observation):
    """The actual stock backend has no preloads or extension GUCs."""
    settings = observation.get("settings", {})
    modules = observation.get("mapped_extension_libraries")
    return (set(settings) == set(BASELINE_SETTINGS) and
            all(settings[name] == "" for name in BASELINE_SETTINGS[:3]) and
            all(settings[name] is None for name in BASELINE_SETTINGS[3:]) and
            ((modules == [] and observation.get("maps_status") == "read") or
             (modules is None and observation.get("maps_status") == "unavailable")))


def loaded_mode_valid(observation, mode, expected_seal):
    settings = observation.get("settings", {})
    preloads = (settings.get("shared_preload_libraries") or "").split(",")
    return (set(settings) == set(BASELINE_SETTINGS) and {"pg_qi", "pg_duckdb"} <= {name.strip() for name in preloads}
            and settings["pg_qi.enabled"] == "on" and settings["pg_qi.routing_mode"] == mode
            and settings["duckdb.force_execution"] == "off"
            and settings["pg_stat_statements.track"] is None
            and settings["session_preload_libraries"] == settings["local_preload_libraries"] == ""
            and settings["qi_select_test.data_seal"] == expected_seal)


def file_sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def object_sha256(value):
    serial = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(serial.encode()).hexdigest()


def seal(root, filenames):
    return {name: file_sha256(root / name) for name in filenames}


def check_seal(root, checksums, filenames):
    if set(checksums) != set(filenames):
        raise ValueError("the sealed file set is missing or includes unplanned files")
    for name in filenames:
        path = root / name
        if not path.is_file() or file_sha256(path) != checksums[name]:
            raise ValueError(f"{name}: checksum does not match the sealed file")


def write_json(path, value):
    with path.open("x") as stream:
        json.dump(value, stream, indent=2, allow_nan=False)
        stream.write("\n")


def load_jsonl(data):
    if data and not data.endswith(b"\n"):
        raise ValueError("partial JSONL observation")
    return [json.loads(line) for line in data.splitlines()]


def validate_request(request):
    if not isinstance(request, list) or not request:
        raise ValueError("request must be a non-empty array")
    kind, *args = request
    if kind not in REQUEST_SIZES or len(args) != REQUEST_SIZES[kind]:
        raise ValueError(f"unrecognised request form {kind}")
    if not all(type(arg) is int for arg in args):
        raise ValueError(f"{kind}: expected typed integer parameters")


def schedule(corpus):
    blocks = corpus["blocks"]
    expected = [(clients, cache, index) for clients, cache in CELLS for index in range(BLOCKS_PER_CELL)]
    if [(b["clients"], b["cache"], b["index"]) for b in blocks] != expected:
        raise ValueError("missing, duplicate or reordered block in the frozen 1/4 session and cache matrix")
    visits = []
    for position, block in enumerate(blocks):
        rotation = (block["index"] + position // BLOCKS_PER_CELL) % len(MODES)
        order = MODES[rotation:] + MODES[:rotation]
        if tuple(block["order"]) != order:
            raise ValueError(f"invalid mode order for block {position}")
        for request in block["queries"]:
            validate_request(request)
        kinds = Counter(request[0] for request in block["queries"])
        if (len(block["queries"]) != 100 or kinds["range"] != 10 or
                any(kinds[form] != 5 for form in ANALYTIC)):
            raise ValueError(f"invalid 90/10 workload mix for block {position}")
        visits.extend((block, mode) for mode in order)
    return visits


def focused_schedule(corpus, cells):
    """The confirmation's visits of the chosen (clients, cache) cells, in their frozen order and mode rotation."""
    cells = tuple(tuple(cell) for cell in cells)
    if not cells or len(set(cells)) != len(cells) or not set(cells) <= set(CELLS):
        raise ValueError(f"unknown, duplicate or empty cell selection {cells}")
    return [(block, mode) for block, mode in schedule(corpus) if (block["clients"], block["cache"]) in cells]


def visit_key(visit):
    return tuple(visit[field] for field in ("clients", "cache", "index", "mode"))


def validate_visits(corpus, visits, identity=None, *, allow_prefix=False, cells=None):
    expected = schedule(corpus) if cells is None else focused_schedule(corpus, cells)
    observed = {}
    for ordinal, visit in enumerate(visits):
        key = visit_key(visit)
        if key in observed:
            raise ValueError(f"duplicate visit {key}")
        if ordinal >= len(expected):
            raise ValueError(f"unplanned visit {key}")
        block, mode = expected[ordinal]
        if key != (*[block[f] for f in ("clients", "cache", "index")], mode):
            raise ValueError(f"unexpected order for visit {key}")
        if identity is not None and (visit["run"] != identity or visit["ordinal"] != ordinal):
            raise ValueError(f"run identity or ordinal changed at visit {key}")
        if len(visit["requests"]) != len(block["queries"]):
            raise ValueError(f"request count changed at visit {key}")
        for index, (row, request) in enumerate(zip(visit["requests"], block["queries"], strict=True)):
            if (row["index"], row["kind"], row["worker"]) != (index, request[0], index % block["clients"]):
                raise ValueError(f"request order or worker changed at {key}/{index}")
            if identity is not None and row["request_sha256"] != object_sha256(request):
                raise ValueError(f"request input differs at {key}/{index}")
            if "analytic_input" in row and (request[0] not in ANALYTIC or row["analytic_input"] != request[1]):
                raise ValueError(f"analytic input differs at {key}/{index}")
        observed[key] = visit
    if not allow_prefix and len(observed) != len(expected):
        raise ValueError(f"missing visits: expected {len(expected)}, found {len(observed)}")
    return observed
