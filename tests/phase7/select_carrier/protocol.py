#!/usr/bin/env python3
"""Drive separate Bind and Execute messages on the private carrier fixture."""

import os
import pwd
import socket
import struct
import sys
from contextlib import contextmanager
from pathlib import Path


def message(kind, body=b""):
    return kind + struct.pack("!I", len(body) + 4) + body


def batch(wire):
    replies = []
    while True:
        header = wire.read(5)
        if len(header) != 5:
            raise EOFError("PostgreSQL connection closed before ReadyForQuery")
        kind, length = struct.unpack("!cI", header)
        body = wire.read(length - 4)
        assert len(body) == length - 4, (kind, length)
        replies.append((kind, body))
        if kind == b"Z":
            return replies


def send(wire, *messages):
    wire.write(b"".join(messages))
    wire.flush()
    return batch(wire)


def checked(replies, transaction=None):
    assert all(kind != b"E" for kind, _ in replies), replies
    if transaction is not None:
        assert replies[-1] == (b"Z", transaction), replies
    return replies


def sql(query):
    return message(b"Q", query.encode() + b"\0")


def query(wire, statement):
    return checked(send(wire, sql(statement)))


def assert_error(replies, sqlstate, transaction=b"I"):
    error, = [payload for kind, payload in replies if kind == b"E"]
    assert b"C" + sqlstate + b"\0" in error and replies[-1] == (b"Z", transaction), replies
    assert not data_rows(replies), replies


def row_description(replies):
    """Return each column's name, type OID, type modifier and format."""
    body, = [payload for kind, payload in replies if kind == b"T"]
    count, = struct.unpack_from("!H", body)
    offset, columns = 2, []
    for _ in range(count):
        end = body.index(b"\0", offset)
        _, _, oid, _, typmod, output_format = struct.unpack_from("!IhIhiH", body, end + 1)
        columns.append((body[offset:end], oid, typmod, output_format))
        offset = end + 1 + 18
    assert offset == len(body), body
    return columns


def one_value(wire, statement):
    replies = query(wire, statement)
    row, = data_rows(replies)
    value, = row
    return value


def data_rows(replies):
    rows = []
    for kind, body in replies:
        if kind != b"D":
            continue
        columns, = struct.unpack_from("!H", body)
        values = []
        offset = 2
        for _ in range(columns):
            length, = struct.unpack_from("!i", body, offset)
            offset += 4
            values.append(None if length == -1 else body[offset:offset + length])
            offset += max(0, length)
        assert offset == len(body), body
        rows.append(tuple(values))
    return rows


@contextmanager
def connect(directory, user=None, timeout=10, database=b"postgres"):
    address = str(Path(directory) / ".s.PGSQL.5432")
    user = user or pwd.getpwuid(os.getuid()).pw_name.encode()
    startup = struct.pack("!I", 196608) + b"user\0" + user + b"\0database\0" + database + b"\0\0"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(address)
        with sock.makefile("rwb") as wire:
            wire.write(struct.pack("!I", len(startup) + 4) + startup)
            wire.flush()
            checked(batch(wire), b"I")
            yield wire


def observe_portal(wire, writer, adopt):
    setting = "on" if adopt else "off"
    query(wire, f"SET pg_qi_carrier_lab.adopt = {setting}")
    query(writer, "UPDATE preview_fact SET note = 'before' WHERE id = 3")
    query(wire, "BEGIN READ ONLY")
    statement = b"sample\0SELECT id, note, label FROM preview_fact WHERE id >= $1\0"
    parse = message(b"P", statement + struct.pack("!HI", 1, 20))
    bind = message(b"B", b"portal\0sample\0" + struct.pack("!HHHIqHH", 1, 1, 1, 8, 2, 1, 1))
    describe = message(b"D", b"Pportal\0")
    sync = message(b"S")
    prepared = checked(send(wire, parse, bind, describe, sync), b"T")
    assert [kind for kind, _ in prepared] == [b"1", b"2", b"T", b"Z"], prepared
    if adopt:
        assert one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption") == b"pending"
    lock = """
        SELECT string_agg(mode, ',' ORDER BY mode)
        FROM pg_locks
        WHERE pid = pg_backend_pid() AND granted
          AND relation = 'preview_fact'::regclass
    """
    assert one_value(wire, lock) == b"AccessShareLock"

    query(writer, "UPDATE preview_fact SET note = 'after' WHERE id = 3")
    partial = checked(send(wire, message(b"E", b"portal\0" + struct.pack("!I", 1)), sync), b"T")
    assert [kind for kind, _ in partial] == [b"D", b"s", b"Z"], partial
    completion = checked(send(wire, message(b"E", b"portal\0" + struct.pack("!I", 0)), sync), b"T")
    assert [kind for kind, _ in completion] == [b"D", b"C", b"Z"], completion
    rows = sorted((struct.unpack("!q", id_value)[0], note, label)
                  for id_value, note, label in data_rows(partial + completion))
    assert rows == [(2, None, b"beta"), (3, b"before", "žluťoučký".encode())], rows
    if adopt:
        receipt = one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption")
        assert b"committed=on;" in receipt and b"native_reads=off;" in receipt, receipt
    checked(send(wire, message(b"C", b"Pportal\0"), message(b"C", b"Ssample\0"), sync), b"T")
    assert one_value(wire, "SELECT note FROM preview_fact WHERE id = 3") == b"after"
    query(wire, "COMMIT")
    return prepared[2], completion[-2], rows


def adoption_sequence(receipt):
    fields = dict(field.split(b"=", 1) for field in receipt.split(b";"))
    return int(fields[b"sequence"])


def observe_pipeline(wire):
    query(wire, "SET default_transaction_read_only = on")
    subject = b"SELECT count(*) FROM preview_fact WHERE id >= $1"
    previous = one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption")
    null = checked(typed_read(wire, subject, [(20, 1, None)], 0), b"I")
    assert data_rows(null) == [(b"0",)], null
    receipt = assert_engine(wire, previous, False, 3)
    assert receipt.startswith(b"committed=off;physical=on;stopped=on;pg_scans=0;scan_inits=0;"), receipt
    name = b"pipeline\0SELECT count(*) FROM preview_fact WHERE id >= $1\0"
    parse = message(b"P", name + struct.pack("!HI", 1, 20))
    null_input = struct.pack("!HHHiH", 1, 1, 1, -1, 0)
    bound_input = struct.pack("!HHHIqH", 1, 1, 1, 8, 2, 0)
    messages = [
        parse,
        message(b"B", b"null_portal\0pipeline\0" + null_input),
        message(b"B", b"live_portal\0pipeline\0" + bound_input),
        message(b"E", b"null_portal\0" + struct.pack("!I", 0)),
        message(b"E", b"live_portal\0" + struct.pack("!I", 0)),
        message(b"S"),
    ]
    previous = receipt
    results = checked(send(wire, *messages), b"I")
    assert data_rows(results) == [(b"0",), (b"2",)], results
    assert [kind for kind, _ in results] == [b"1", b"2", b"2", b"D", b"C", b"D", b"C", b"Z"]
    after = assert_engine(wire, previous, True, 3)
    assert adoption_sequence(after) == adoption_sequence(previous) + 2, (previous, after)
    query(wire, "SET default_transaction_read_only = off")


def observe_write_then_read(wire):
    insert = b"pipeline_insert\0INSERT INTO preview_fact (id) VALUES (4)\0"
    read = b"pipeline_read\0SELECT count(*) FROM preview_fact WHERE id >= 2\0"
    messages = [
        message(b"P", insert + struct.pack("!H", 0)),
        message(b"B", b"written\0pipeline_insert\0" + struct.pack("!HHH", 0, 0, 0)),
        message(b"E", b"written\0" + struct.pack("!I", 0)),
        message(b"P", read + struct.pack("!H", 0)),
        message(b"B", b"read_after_write\0pipeline_read\0" + struct.pack("!HHH", 0, 0, 0)),
        message(b"E", b"read_after_write\0" + struct.pack("!I", 0)),
        message(b"S"),
    ]
    previous = one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption")
    results = checked(send(wire, *messages), b"I")
    assert data_rows(results) == [(b"3",)], results
    assert_engine(wire, previous, False, 0)
    query(wire, "DELETE FROM preview_fact WHERE id = 4")


def observe_read_only_after_write(wire):
    query(wire, "BEGIN READ WRITE")
    query(wire, "INSERT INTO preview_fact (id) VALUES (4)")
    query(wire, "SET TRANSACTION READ ONLY")
    before = one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption")
    assert one_value(wire, "SELECT count(*) FROM preview_fact WHERE id >= 2") == b"3"
    assert_engine(wire, before, False, 0)
    query(wire, "ROLLBACK")


def observe_sql_cursors(wire):
    before = one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption")
    query(wire, "BEGIN READ ONLY")
    query(wire, "DECLARE hold_sample CURSOR WITH HOLD FOR SELECT count(*) FROM preview_fact")
    assert one_value(wire, "FETCH NEXT FROM hold_sample") == b"3"
    query(wire, "DECLARE scroll_sample CURSOR FOR SELECT id FROM preview_fact WHERE id >= 2")
    rows = data_rows(query(wire, "FETCH FORWARD 2 FROM scroll_sample"))
    assert len(rows) == 2
    assert data_rows(query(wire, "FETCH PRIOR FROM scroll_sample")) == rows[:1]
    query(wire, "COMMIT")
    assert data_rows(query(wire, "FETCH ALL FROM hold_sample")) == []
    query(wire, "CLOSE hold_sample")
    assert one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption") == before


def bind_note_portal(wire, prepared=False):
    subject = b"checks\0SELECT note FROM preview_fact WHERE id = $1\0"
    parse = message(b"P", subject + struct.pack("!HI", 1, 20))
    bind = message(b"B", b"check_portal\0checks\0" + struct.pack("!HHHIqH", 1, 1, 1, 8, 3, 0))
    commands = (bind,) if prepared else (parse, bind)
    checked(send(wire, *commands, message(b"S")), b"T")
    assert one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption") == b"pending"
    return message(b"E", b"check_portal\0" + struct.pack("!I", 0))


def observe_decline_and_role_switch(wire):
    for setting in ("SET LOCAL pg_qi_carrier_lab.decline = on", "SET LOCAL ROLE heap_reader"):
        query(wire, "BEGIN READ ONLY")
        execute = bind_note_portal(wire)
        query(wire, setting)
        assert data_rows(checked(send(wire, execute, message(b"S")), b"T")) == [(b"after",)]
        receipt = one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption")
        if setting.endswith("heap_reader"):
            assert receipt == b"native", receipt
        else:
            assert receipt.startswith(b"committed=off;physical=on;stopped=on;"), receipt
            assert b"scan_inits=0;nested=0;native_reads=on;" in receipt, receipt
            assert receipt.endswith(b";status=3;transport=on;semantics=on"), receipt
        query(wire, "COMMIT")
        checked(send(wire, message(b"C", b"Schecks\0"), message(b"S")), b"I")


def observe_same_session_ddl(wire):
    query(wire, "BEGIN")
    bind_note_portal(wire)
    assert_error(send(wire, sql("TRUNCATE preview_fact")), b"55006", b"E")
    query(wire, "ROLLBACK")
    checked(send(wire, message(b"C", b"Schecks\0"), message(b"S")), b"I")
    assert one_value(wire, "SELECT count(*) FROM preview_fact") == b"3"


def observe_index_lock(wire, writer):
    query(wire, "BEGIN READ ONLY")
    execute = bind_note_portal(wire)
    assert data_rows(checked(send(wire, execute, message(b"S")), b"T")) == [(b"after",)]
    query(wire, "COMMIT")

    query(wire, "BEGIN READ ONLY")
    execute = bind_note_portal(wire, prepared=True)
    assert one_value(wire, """
        SELECT count(*) FROM pg_locks
        WHERE pid = pg_backend_pid() AND granted
          AND relation = 'preview_fact_pkey'::regclass
    """) == b"0"
    query(writer, "BEGIN")
    query(writer, "SET LOCAL lock_timeout = '2s'")
    query(writer, "REINDEX INDEX preview_fact_pkey")
    assert data_rows(checked(send(wire, execute, message(b"S")), b"T")) == [(b"after",)]
    receipt = one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption")
    assert b"committed=on;" in receipt and b"native_reads=off;" in receipt, receipt
    query(writer, "ROLLBACK")
    query(wire, "COMMIT")
    checked(send(wire, message(b"C", b"Schecks\0"), message(b"S")), b"I")


def observe_cancel(wire):
    query(wire, "SET pg_qi_carrier_lab.cancel_on_scan = on")
    subject = b"SELECT count(*) FROM preview_fact WHERE id >= 2"
    simple = send(wire, sql(subject.decode()))
    assert_error(simple, b"57014")
    assert one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption") == b"accepted scan before cancellation"

    parse = message(b"P", b"\0" + subject + b"\0" + struct.pack("!H", 0))
    bind = message(b"B", b"\0\0" + struct.pack("!HHH", 0, 0, 0))
    execute = message(b"E", b"\0" + struct.pack("!I", 0))
    extended = send(wire, parse, bind, execute, message(b"S"))
    assert_error(extended, b"57014")
    assert one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption") == b"accepted scan before cancellation"
    assert_error(send(wire, sql("SELECT count(*) FROM preview_fact")), b"57014")
    assert one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption") == b"accepted scan before cancellation"
    query(wire, "SET pg_qi_carrier_lab.cancel_on_scan = off")
    assert one_value(wire, subject.decode()) == b"2"
    assert b"committed=on;" in one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption")


def observe_scan_error(wire):
    query(wire, "SET pg_qi_carrier_lab.error_on_scan = on")
    subject = "SELECT count(*) FROM preview_fact WHERE id >= 2"
    result = send(wire, sql(subject))
    assert_error(result, b"XX001")
    assert one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption") == b"accepted scan before error"
    query(wire, "SET pg_qi_carrier_lab.error_on_scan = off")
    assert one_value(wire, subject) == b"2"
    assert b"committed=on;" in one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption")


def observe_unsupported_heap_shapes(wire):
    query(wire, "CREATE TABLE preview_parent (id bigint CHECK (id < 0) NO INHERIT)")
    query(wire, "CREATE TABLE preview_child () INHERITS (preview_parent)")
    query(wire, "INSERT INTO preview_child VALUES (2), (3)")
    query(wire, "SET constraint_exclusion = on")
    before = one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption")
    assert one_value(wire, "SELECT count(*) FROM preview_parent WHERE id >= 2") == b"2"
    after = one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption")
    assert after == before or b"committed=off;" in after or after == b"native", after

    query(wire, "CREATE TABLE preview_toast (id bigint, payload text STORAGE EXTERNAL)")
    query(wire, "INSERT INTO preview_toast VALUES (1, repeat('abc', 3000))")
    assert one_value(wire, "SELECT reltoastrelid <> 0 FROM pg_class WHERE oid = 'preview_toast'::regclass") == b"t"
    before = one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption")
    assert one_value(wire, "SELECT payload FROM preview_toast WHERE id = 1") == b"abc" * 3000
    receipt = assert_engine(wire, before, False, 3)
    assert receipt.startswith(b"committed=off;physical=on;stopped=on;"), receipt
    assert b"scan_inits=0;nested=0;native_reads=on;" in receipt, receipt

    if int(one_value(wire, "SHOW server_version_num")) >= 180000:
        query(wire, """
            CREATE TABLE preview_virtual (
                id bigint, value bigint GENERATED ALWAYS AS (id + 1) VIRTUAL
            )
        """)
        query(wire, "INSERT INTO preview_virtual (id) VALUES (2)")
        before = one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption")
        assert one_value(wire, "SELECT value FROM preview_virtual WHERE id >= 2") == b"3"
        after = one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption")
        assert after == before or b"committed=off;" in after or after == b"native", after


def observe_integer_count_families(wire):
    query(wire, "SET enable_presorted_aggregate = on")
    presorted = False
    for name, column_type, low, high in (
        ("count_small", "smallint", -32768, 32767),
        ("count_int", "integer", -2147483648, 2147483647),
        ("count_big", "bigint", -9223372036854775808, 9223372036854775807),
    ):
        query(wire, f"CREATE TABLE {name} (id bigint, value {column_type})")
        query(wire, f"INSERT INTO {name} VALUES (1, {low}), (2, {high}), (3, {high}), (4, NULL)")
        subject = f"SELECT count(DISTINCT value), count(value), count(*) FROM {name} WHERE id >= "
        plan = data_rows(query(wire, "EXPLAIN (COSTS OFF) " + subject + "1"))
        presorted |= any(row[0].lstrip().startswith(b"->  Sort") for row in plan)
        for threshold in (1, 2, 4):
            parse = message(b"P", b"\0" + (subject + "$1").encode() + b"\0" + struct.pack("!HI", 1, 20))
            bind = message(b"B", b"\0\0" + struct.pack("!HHHIqHH", 1, 1, 1, 8, threshold, 1, 1))
            describe = message(b"D", b"P\0")
            execute = message(b"E", b"\0" + struct.pack("!I", 0))
            sync = message(b"S")
            results = []
            for enabled in ("off", "on"):
                query(wire, f"SET pg_qi_carrier_lab.adopt = {enabled}")
                previous = one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption")
                literal = query(wire, subject + str(threshold))
                if enabled == "on":
                    assert_engine(wire, previous, True, 3)
                previous = one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption")
                bound = checked(send(wire, parse, bind, describe, execute, sync), b"I")
                if enabled == "on":
                    assert_engine(wire, previous, True, 3)
                results.append((literal, bound))
            assert results[0] == results[1], (name, threshold, results)
    assert presorted, "the integer count fixture did not exercise a Sort below its aggregate"

    query(wire, """
        CREATE TABLE chunked_count AS
        SELECT i::bigint AS id, repeat('x', 120) AS filler FROM generate_series(1, 30001) i
    """)
    query(wire, "DELETE FROM chunked_count WHERE id BETWEEN 4000 AND 24000")
    previous = one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption")
    assert one_value(wire, "SELECT count(*) FROM chunked_count") == b"10000"
    assert_engine(wire, previous, True, 3)


def typed_read(wire, subject, inputs, output_format):
    oids = b"".join(struct.pack("!I", oid) for oid, _, _ in inputs)
    parse = message(b"P", b"\0" + subject + b"\0" + struct.pack("!H", len(inputs)) + oids)
    formats = b"".join(struct.pack("!H", form) for _, form, _ in inputs)
    values = b"".join(struct.pack("!i", -1) if value is None else
                      struct.pack("!I", len(value)) + value for _, _, value in inputs)
    bind = message(b"B", b"\0\0" + struct.pack("!H", len(inputs)) + formats +
                   struct.pack("!H", len(inputs)) + values + struct.pack("!HH", 1, output_format))
    return send(wire, parse, bind, message(b"D", b"P\0"),
                message(b"E", b"\0" + struct.pack("!I", 0)), message(b"S"))


def assert_engine(wire, previous, selected, status):
    receipt = one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption")
    assert receipt != previous and b";sequence=" in receipt, receipt
    assert f";status={status};transport={'on' if selected else 'off'}".encode() in receipt, receipt
    if selected:
        assert b"committed=on;" in receipt and b"native_reads=off;" in receipt, receipt
        assert b";semantics=on" in receipt, receipt
    else:
        assert b"committed=off;" in receipt and b"native_reads=on;" in receipt, receipt
    return receipt


def observe_type_capabilities(wire):
    query(wire, "SET TimeZone = 'America/New_York'")
    query(wire, "SET duckdb.convert_unsupported_numeric_to_double = on")
    query(wire, "CREATE DOMAIN carrier_unknown AS text CHECK (VALUE <> '')")
    domain = int(one_value(wire, "SELECT 'carrier_unknown'::regtype::oid"))
    subject = b"SELECT $2 AS requested FROM preview_fact WHERE id = $1"
    fixtures = [
        (16, b"true", True),
        (21, b"-32768", True),
        (23, b"2147483647", True),
        (25, "kůň a 'uvozovky'".encode(), True),
        (25, None, True),
        (1043, "příliš".encode(), True),
        (1700, b"-12345678901234567890123456789012.001230", True),
        (1700, b"0.00000", True),
        (1700, None, True),
        (1700, b"NaN", False),
        (1700, b"-Infinity", False),
        (1700, b"123456789012345678901234567890123456789", False),
        (1082, b"5874897-12-31", True),
        (1082, b"4714-11-24 BC", True),
        (1082, b"-infinity", True),
        (1082, b"infinity", True),
        (1083, b"24:00:00", True),
        (1114, b"4714-11-24 00:00:00 BC", True),
        (1114, b"294270-01-01", False),
        (1114, b"-infinity", True),
        (1114, b"infinity", True),
        (1184, b"2024-11-03 01:30:00.123456-04", True),
        (1184, b"2024-11-03 01:30:00.123456-05", True),
        (1184, b"infinity", True),
        (1184, b"-infinity", True),
        (2950, b"80112233-4455-6677-8899-aabbccddeeff", True),
        (114, br' { "b": 1.0000, "a": "\u017e", "a": false } ', True),
        (domain, b"valid domain value", False),
    ]
    for scale in (8, 9, 16, 17, 18, 36, 37, 38):
        for sign in (b"", b"-"):
            fixtures.append((1700, sign + b"0." + b"9" * scale, True))
    fixtures.extend((oid, None, True) for oid in (1082, 1083, 1114, 1184, 2950, 114))
    for oid, value, selected in fixtures:
        inputs = [(20, 1, struct.pack("!q", 2)), (oid, 0, value)]
        query(wire, "SET pg_qi_carrier_lab.adopt = off")
        reference = {form: checked(typed_read(wire, subject, inputs, form), b"I")
                     for form in (0, 1)}
        binary, = data_rows(reference[1])[0]
        query(wire, "SET pg_qi_carrier_lab.adopt = on")
        for input_format, input_value in ((0, value), (1, binary)):
            inputs[1] = (oid, input_format, input_value)
            for output_format in (0, 1):
                previous = one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption")
                observed = checked(typed_read(wire, subject, inputs, output_format), b"I")
                assert observed == reference[output_format], (oid, value, input_format,
                                                              output_format, observed)
                assert_engine(wire, previous, selected, 3 if selected else (4 if oid == domain else 1))

    query(wire, """CREATE TABLE carrier_fields(
        id bigint, label varchar(18) STORAGE PLAIN COLLATE "C", dt date, tm time(3),
        uid uuid, payload json STORAGE PLAIN CHECK (octet_length(payload::text) <= 128),
        n numeric(8,4) STORAGE PLAIN,
        stamp timestamptz(6))""")
    query(wire, """INSERT INTO carrier_fields VALUES
        (1, 'Žluťoučký', '-infinity', '23:59:59.997',
         '80112233-4455-6677-8899-aabbccddeeff', '{ "z": 1, "z": 3 }',
         'NaN', '294270-01-01 00:00:00+00'),
        (2, NULL, NULL, NULL, NULL, NULL, NULL, NULL)""")
    for projection, selected in ((b"label, dt, tm, uid, payload", True),
                                 (b"n", False), (b"stamp", False)):
        subject_columns = b"SELECT " + projection + b" FROM carrier_fields WHERE id = $1"
        for identifier, output_format in ((1, 0), (1, 1), (2, 1)):
            inputs = [(20, 1, struct.pack("!q", identifier))]
            query(wire, "SET pg_qi_carrier_lab.adopt = off")
            native = checked(typed_read(wire, subject_columns, inputs, output_format), b"I")
            query(wire, "SET pg_qi_carrier_lab.adopt = on")
            previous = one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption")
            observed = checked(typed_read(wire, subject_columns, inputs, output_format), b"I")
            assert native == observed, (projection, output_format, native, observed)
            assert_engine(wire, previous, selected, 3)

    query(wire, "SET pg_qi_carrier_lab.mismatch_slot = on")
    previous = one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption")
    inputs = [(20, 1, struct.pack("!q", 2)), (2950, 0, b"80112233-4455-6677-8899-aabbccddeeff")]
    assert data_rows(checked(typed_read(wire, subject, inputs, 0), b"I")) == [(inputs[1][2],)]
    assert_engine(wire, previous, False, 1)
    query(wire, "SET pg_qi_carrier_lab.mismatch_slot = off")

    query(wire, "SET pg_qi_carrier_lab.mismatch_provider = on")
    previous = one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption")
    assert b";sequence=" in previous
    assert one_value(wire, "SELECT count(*) FROM preview_fact WHERE id >= 2") == b"2"
    assert one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption") == b"native"
    query(wire, "SET pg_qi_carrier_lab.mismatch_provider = off")
    assert one_value(wire, "SELECT count(*) FROM preview_fact WHERE id >= 2") == b"2"
    assert_engine(wire, b"native", True, 3)

    query(wire, "ALTER TABLE carrier_fields ADD COLUMN other_label text STORAGE PLAIN")
    query(wire, "UPDATE carrier_fields SET other_label = label")
    compare_cases = [
        (b"SELECT label, uid FROM carrier_fields WHERE label >= $2 AND id >= $1", True),
        (b"SELECT other_label FROM carrier_fields WHERE other_label >= $2 AND id >= $1", False),
    ]
    compare_inputs = [(21, 1, struct.pack("!h", 1)), (25, 0, b"A")]
    for statement, selected in compare_cases:
        query(wire, "SET pg_qi_carrier_lab.adopt = off")
        reference = checked(typed_read(wire, statement, compare_inputs, 1), b"I")
        query(wire, "SET pg_qi_carrier_lab.adopt = on")
        previous = one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption")
        observed = checked(typed_read(wire, statement, compare_inputs, 1), b"I")
        assert reference == observed, (statement, reference, observed)
        assert_engine(wire, previous, selected, 3 if selected else 4)

    previous = one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption")
    counts = "SELECT count(payload), count(label), count(*) FROM carrier_fields WHERE id >= 1"
    assert data_rows(query(wire, counts)) == [(b"1", b"1", b"2")]
    assert_engine(wire, previous, True, 3)

    for enabled in ("off", "on"):
        query(wire, f"SET pg_qi_carrier_lab.adopt = {enabled}")
        for oid, value, state in ((1700, b"invalid", b"22P02"), (114, b"{", b"22P02"),
                                  (domain, b"", b"23514")):
            inputs = [(20, 1, struct.pack("!q", 2)), (oid, 0, value)]
            assert_error(typed_read(wire, subject, inputs, 0), state)
        overflow = b"SELECT $2::smallint AS overflow FROM preview_fact WHERE id = $1"
        inputs = [(20, 1, struct.pack("!q", 2)), (23, 1, struct.pack("!i", 32768))]
        assert_error(typed_read(wire, overflow, inputs, 0), b"22003")
    print("Versioned type transport, both protocol formats, range declines, and Bind SQLSTATE verified")


def observe_not_valid_count(wire):
    if int(one_value(wire, "SHOW server_version_num")) < 180000:
        return
    query(wire, "CREATE TABLE carrier_nullable(id bigint, value integer)")
    query(wire, "INSERT INTO carrier_nullable VALUES (1, NULL), (2, 42)")
    query(wire, "ALTER TABLE carrier_nullable ADD CONSTRAINT value_nn NOT NULL value NOT VALID")
    subject = "SELECT count(value), count(*) FROM carrier_nullable WHERE id >= 1"
    query(wire, "SET pg_qi_carrier_lab.adopt = off")
    native = query(wire, subject)
    assert data_rows(native) == [(b"1", b"2")], native
    query(wire, "SET pg_qi_carrier_lab.adopt = on")
    previous = one_value(wire, "SHOW pg_qi_carrier_lab.last_adoption")
    assert query(wire, subject) == native
    assert_engine(wire, previous, True, 3)


if __name__ == "__main__":
    with connect(sys.argv[1]) as wire, connect(sys.argv[1]) as writer:
        query(wire, "SET max_parallel_workers_per_gather = 0")
        query(wire, "SET enable_indexscan = off")
        query(wire, "SET enable_indexonlyscan = off")
        query(wire, "SET enable_bitmapscan = off")
        query(wire, "SET duckdb.force_execution = on")
        query(wire, "SELECT count(*) FROM preview_fact")
        query(wire, "SET duckdb.force_execution = off")
        query(wire, "SET pg_qi_carrier_lab.enabled = on")
        query(wire, "SET plan_cache_mode = force_generic_plan")
        native = observe_portal(wire, writer, False)
        adopted = observe_portal(wire, writer, True)
        assert native == adopted, (native, adopted)
        observe_pipeline(wire)
        observe_write_then_read(wire)
        observe_read_only_after_write(wire)
        observe_sql_cursors(wire)

        query(wire, "CREATE ROLE heap_reader")
        query(wire, "GRANT SELECT (id) ON preview_fact TO heap_reader")
        query(wire, "SET ROLE heap_reader")
        assert_error(send(wire, sql("SELECT note FROM preview_fact WHERE id = 2")), b"42501")
        query(wire, "RESET ROLE")
        observe_decline_and_role_switch(wire)
        observe_same_session_ddl(wire)
        observe_index_lock(wire, writer)
        observe_cancel(wire)
        observe_scan_error(wire)
        observe_unsupported_heap_shapes(wire)
        observe_integer_count_families(wire)
        observe_type_capabilities(wire)
        observe_not_valid_count(wire)
        print("Bind-only startup, heap lock, binary output, snapshots, pipeline, cursors, ACL and cancellation verified")
