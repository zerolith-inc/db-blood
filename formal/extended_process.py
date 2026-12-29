"""Named and unnamed protocol 3.0 exchanges on one connection, with a separate libpq observer.

The transcript steps share session and database state. For example, parse_analysis
creates and populates t before bind_casts, and portal_lifetime leaves a DELETE
open for the observer to check after Terminate.
"""
from contextlib import closing, contextmanager
import os
from pathlib import Path
import runpy
import select
import socket
from struct import pack
import sys
import tempfile

import psycopg
from psycopg import pq

local = runpy.run_path(str(Path(__file__).with_name("local_process.py")))
frames = local["frames"]
wire = frames["wire"]
SELECT = "SELECT * FROM cycles ORDER BY k"
FIELDS = [["k", 20, -1], ["v", 25, -1]]
BASE = [["1", None], ["2", ""]]


def check(stage, actual, expected):
    if actual != expected:
        raise AssertionError((stage, expected, actual))


def execute(conn, sql, expected, state="IDLE", *, values=None, types=None, formats=None):
    result = conn.exec_params(sql.encode(), values, types, formats)
    if conn.status != pq.ConnStatus.OK:
        raise AssertionError((sql, "lost extended session", result.error_message))
    check(sql, local["response"](result), expected)
    check(sql, pq.TransactionStatus(conn.transaction_status).name, state)
    return result


def readback(conn, rows):
    result = execute(conn, SELECT, dict(tag=f"SELECT {len(rows)}", fields=FIELDS, rows=rows))
    oid = result.ftable(0)
    if not oid:
        raise AssertionError("missing table origin")
    check("field origins", [(result.ftable(i), result.ftablecol(i), result.fformat(i))
                            for i in range(2)], [(oid, 1, 0), (oid, 2, 0)])
    return oid


def catalog_cycles(exchange, run, observer):
    message, row, complete = wire["message"], wire["row"], wire["complete"]
    sync, idle = message(b"S"), (b"Z", b"I")
    query = "SELECT oid FROM pg_catalog.pg_namespace WHERE oid=2200"
    result = (wire["description"](wire["column"]("oid", 26, table=2615, number=1)),
              row(b"2200"), complete("SELECT 1"))
    exchange(message(b"Q", wire["string"](query + ";" + query)), *result, *result, idle)

    # Sync commits the write even though executing the prepared SELECT
    # in a later cycle will fail. Neither Describe may evaluate its rows.
    execute(observer, "CREATE TABLE staged(k bigint)", {"tag": "CREATE TABLE"})
    sql = ("SELECT (SELECT oid FROM pg_catalog.pg_type WHERE oid IN (17,20)) AS v "
           "FROM pg_catalog.pg_namespace WHERE oid=2200")
    desc = wire["description"](wire["column"]("v", 26))
    exchange(run("INSERT INTO staged VALUES(1)") + wire["parse"]("scalar", sql)
             + wire["describe"](b"S", "scalar") + sync,
             wire["PARSED"], wire["BOUND"], wire["NO_DATA"], complete("INSERT 0 1"),
             wire["PARSED"], wire["parameters"](), desc, idle)
    exchange(wire["bind"]("", "scalar") + wire["describe"](b"P", "") + wire["execute"]("") + sync,
             wire["BOUND"], desc, (b"E", [b"C21000"]), idle)
    execute(observer, "SELECT k FROM staged", dict(tag="SELECT 1", fields=FIELDS[:1], rows=[["1"]]))


def parse_analysis(exchange, run, observer):
    parse, complete = wire["parse"], wire["complete"]
    parsed, bound, no_data = wire["PARSED"], wire["BOUND"], wire["NO_DATA"]
    sync, idle = wire["message"](b"S"), (b"Z", b"I")
    inserted = (parsed, bound, no_data, complete("INSERT 0 1"))

    def unchanged():
        execute(observer, "SELECT * FROM t ORDER BY k", dict(tag="SELECT 1", fields=FIELDS, rows=[["1", None]]))

    execute(observer, "CREATE TABLE t(k bigint PRIMARY KEY, v text)", {"tag": "CREATE TABLE"})
    exchange(run("INSERT INTO t VALUES(1,NULL)") + sync, *inserted, idle)
    unchanged()
    # No Bind or Execute for the invalid statement. Its analysis alone
    # aborts the preceding Execute, preserving the earlier successful Sync.
    bad = parse("", "SELECT * FROM t ORDER BY bad")
    exchange(run("INSERT INTO t VALUES(2,NULL)") + bad + sync,
             *inserted, (b"E", [b"C42703", b"P26"]), idle)
    unchanged()

    for sql, code, pos in [
        ("SELECT * FROM nowhere", "42P01", 15),
        ("SELECT * FROM t WHERE bad=1", "42703", 23),
        ("SELECT * FROM t WHERE k='bad'", "22P02", 25),
        ("SELECT * FROM t WHERE v=2", "42883", 24),
        ("UPDATE t SET bad=1", "42703", 14),
        ("UPDATE t SET bad=1 WHERE missing=5", "42703", 26),
        ("UPDATE t SET k='bad'", "22P02", 16),
        ("DELETE FROM t WHERE bad=1", "42703", 21),
        ("DELETE FROM t WHERE v=2", "42883", 22),
        ("INSERT INTO t VALUES('bad','x')", "22P02", 22),
        ("INSERT INTO t VALUES('9223372036854775808')", "22003", 22),
        ("INSERT INTO t VALUES(3,'x',4)", "42601", 28),
        ("INSERT INTO t VALUES(2,'x'),(3)", "42601", 30),
        ("INSERT INTO t VALUES(2,'x'),('bad','y')", "22P02", 30),
    ]:
        exchange(parse("", sql) + sync, (b"E", [f"C{code}".encode(), f"P{pos}".encode()]), idle)

    # An omitted trailing column is legal. Row constraints and casts from
    # numeric constants (unlike unknown strings) do not run during Parse.
    for sql in ["INSERT INTO t VALUES(2)", "INSERT INTO t VALUES(NULL)", "INSERT INTO t VALUES(1)",
                "INSERT INTO t VALUES(9223372036854775808)", "UPDATE t SET k=9223372036854775808"]:
        exchange(parse("", sql) + sync, parsed, idle)
    unchanged()
    exchange(run("BEGIN") + sync, parsed, bound, no_data, complete("BEGIN"), (b"Z", b"T"))
    exchange(bad + run("ROLLBACK") + sync, (b"E", [b"C42703", b"P26"]), (b"Z", b"E"))
    exchange(run("ROLLBACK") + sync, parsed, bound, no_data, complete("ROLLBACK"), idle)
    exchange(run("INSERT INTO t VALUES(2,NULL)") + sync, *inserted, idle)
    execute(observer, "SELECT * FROM t ORDER BY k",
            dict(tag="SELECT 2", fields=FIELDS, rows=[["1", None], ["2", None]]))


def bind_casts(exchange, run, observer):
    # parse_analysis committed keys 1 and 2. Do not Execute the failing
    # statement: a late cast error would publish key 3 at implicit Sync.
    parse, bind = wire["parse"], wire["bind"]("", "")
    parsed, bound, no_data = wire["PARSED"], wire["BOUND"], wire["NO_DATA"]
    sync, idle = wire["message"](b"S"), (b"Z", b"I")
    complete = wire["complete"]
    inserted = parsed, bound, no_data, complete("INSERT 0 1")
    overflow = b"E", [b"C22003"]
    bad = parse("", "INSERT INTO t VALUES(9223372036854775808)") + bind
    insert = run("INSERT INTO t VALUES(3)")

    def unchanged():
        execute(observer, "SELECT * FROM t ORDER BY k",
                dict(tag="SELECT 2", fields=FIELDS, rows=[["1", None], ["2", None]]))

    exchange(insert + bad + sync, *inserted, parsed, overflow, idle)
    unchanged()
    exchange(wire["describe"](b"S", "") + bind + wire["execute"]("") + sync,
             wire["parameters"](), no_data, overflow, idle)
    for sql in [
        "INSERT INTO t VALUES(-9223372036854775809)",
        "INSERT INTO t VALUES(3),(9223372036854775808)",
        "UPDATE t SET k=9223372036854775808 WHERE k=33",
    ]:
        exchange(parse("", sql) + bind + sync, parsed, overflow, idle)
    # Unknown strings fail at Parse with a position, even after a wide numeric.
    exchange(parse("", "INSERT INTO t VALUES(9223372036854775808),('bad')") + bind + sync,
             (b"E", [b"C22P02", b"P44"]), idle)
    exchange(run("DELETE FROM t WHERE k=9223372036854775808") + sync,
             parsed, bound, no_data, complete("DELETE 0"), idle)
    exchange(run("INSERT INTO t VALUES(NULL)") + sync,
             parsed, bound, no_data, (b"E", [b"C23502", b"ck", b"spublic", b"tt"]), idle)
    exchange(run("BEGIN") + sync, parsed, bound, no_data, complete("BEGIN"), (b"Z", b"T"))
    exchange(insert + bad + run("ROLLBACK") + sync, *inserted, parsed, overflow, (b"Z", b"E"))
    exchange(run("ROLLBACK") + sync, parsed, bound, no_data, complete("ROLLBACK"), idle)
    unchanged()
    exchange(run("INSERT INTO t VALUES(3,9223372036854775808)") + sync, *inserted, idle)
    execute(observer, "SELECT * FROM t ORDER BY k",
            dict(tag="SELECT 3", fields=FIELDS, rows=[["1", None], ["2", None], ["3", "9223372036854775808"]]))


def rebind(exchange, observer):
    execute(observer, "CREATE TABLE rebound(k bigint PRIMARY KEY, v text)", {"tag": "CREATE TABLE"})
    execute(observer, "INSERT INTO rebound VALUES(1,NULL)", {"tag": "INSERT 0 1"})
    sql = "SELECT * FROM rebound"
    oid = execute(observer, sql, dict(tag="SELECT 1", fields=FIELDS, rows=[["1", None]])).ftable(0)
    if not oid:
        raise AssertionError("missing rebound origin")
    parse, bind = wire["parse"]("", sql), wire["bind"]("", "")
    statement, portal = (wire["describe"](kind, "") for kind in (b"S", b"P"))
    run, sync = wire["execute"](""), wire["message"](b"S")
    parsed, bound, params = wire["PARSED"], wire["BOUND"], wire["parameters"]()
    idle, active = (b"Z", b"I"), (b"Z", b"T")
    columns = frames["columns"](oid)
    result = columns, wire["row"](b"1", None), wire["complete"]("SELECT 1")
    missing = b"E", [b"C26000"]
    stale = b"E", [b"C0A000"]

    exchange(parse + sync, parsed, idle)
    exchange(bind + portal + run + sync, bound, *result, idle)
    exchange(portal + sync, (b"E", [b"C34000"]), idle)
    for outputs in ([0], [0, 0]):
        exchange(parse + wire["bind"]("", "", outputs=outputs) + portal + run + sync,
                 parsed, bound, *result, idle)
    exchange(wire["bind"]("", "", outputs=[0, 0, 0]) + run + sync, (b"E", [b"C08P01"]), idle)
    exchange(statement + bind + portal + run + sync, params, columns, bound, *result, idle)

    # An explicit Sync preserves the portal, even if a new Parse replaces its source.
    exchange(wire["message"](b"Q", wire["string"]("BEGIN")), wire["complete"]("BEGIN"), active)
    exchange(parse + statement + bind + sync, parsed, params, columns, bound, active)
    exchange(wire["parse"]("", "DELETE FROM rebound") + statement + portal + run + sync,
             parsed, params, wire["NO_DATA"], *result, active)
    exchange(wire["bind"]("", "", outputs=[0, 0]) + portal + sync, bound, wire["NO_DATA"], active)
    exchange(wire["message"](b"Q", wire["string"]("ROLLBACK")), wire["complete"]("ROLLBACK"), idle)
    exchange(statement + sync, missing, idle)
    exchange(parse + wire["parse"]("", "SELCT") + sync, parsed, (b"E", [b"C42601", b"P1"]), idle)
    exchange(bind + sync, missing, idle)

    exchange(parse + sync, parsed, idle)
    execute(observer, "CREATE INDEX rebound_index ON rebound(k)", {"tag": "CREATE INDEX"})
    exchange(bind + portal + run + sync, bound, *result, idle)
    execute(observer, "ALTER TABLE rebound ADD COLUMN w text", {"tag": "ALTER TABLE"})
    exchange(bind + portal + run + sync, stale, idle)
    exchange(statement + sync, params, stale, idle)
    exchange(bind + sync, stale, idle)
    column = wire["column"]
    current = wire["description"](column("k", 20, 8, table=oid, number=1),
                                  column("v", 25, -1, table=oid, number=2),
                                  column("w", 25, -1, table=oid, number=3))
    exchange(parse + bind + portal + run + sync, parsed, bound, current,
             wire["row"](b"1", None, None), wire["complete"]("SELECT 1"), idle)
    return oid


def input_parameters(exchange, run, observer):
    insert = "INSERT INTO vals VALUES($1,$2)"
    by_key = "SELECT * FROM vals WHERE k=$1"
    by_text = "SELECT * FROM vals WHERE v=$1"
    query = "SELECT * FROM vals ORDER BY k"
    literal = "猫'); DELETE FROM vals; -- $2"
    added = {"tag": "INSERT 0 1"}
    execute(observer, "CREATE TABLE vals(k bigint, v text)", {"tag": "CREATE TABLE"})
    execute(observer, insert, added, values=[b"1", b""])
    execute(observer, insert, added, values=[pack("!q", -(2**63)), None], types=[20, 25], formats=[1, 1])
    execute(observer, insert, added, values=[None, b"null key"], formats=[1, 0])
    execute(observer, "INSERT INTO vals VALUES($2,$1)", added,
            values=[literal.encode(), b"0x2a"], types=[25, 0], formats=[1, 0])
    execute(observer, "CREATE INDEX vals_key ON vals(k)", {"tag": "CREATE INDEX"})
    rows = [[str(-(2**63)), None], ["1", ""], ["42", literal], [None, "null key"]]

    def selected(data):
        return dict(tag=f"SELECT {len(data)}", fields=FIELDS, rows=data)

    oid = execute(observer, query, selected(rows)).ftable(0)
    execute(observer, by_key, selected(rows[:1]), values=[pack("!q", -(2**63))], formats=[1])
    execute(observer, by_text, selected(rows[1:2]), values=[b""], formats=[1])
    execute(observer, by_text, selected(rows[2:3]), values=[literal.encode()], types=[25])
    for sql in [by_text, by_key]:
        execute(observer, sql, selected([]), values=[None])
    execute(observer, by_key, {"error": "22P02"}, values=[b"bad"])
    execute(observer, by_key, selected(rows[1:2]), values=[b"+01"])
    execute(observer, "UPDATE vals SET v='same' WHERE k=$1", {"tag": "UPDATE 0"}, values=[b"0"])
    execute(observer, "DELETE FROM vals WHERE v=$1", {"tag": "DELETE 0"}, values=[None])

    def parse(sql, *oids):
        return wire["message"](b"P", b"\0" + wire["string"](sql) + wire["vector"]("I", oids))

    def bind(values, *inputs, outputs=()):
        return wire["bind"]("", "", values, inputs, outputs)

    parsed, bound, params = wire["PARSED"], wire["BOUND"], wire["parameters"]
    row, complete, no_data = wire["row"], wire["complete"], wire["NO_DATA"]
    statement, fetch, sync = wire["describe"](b"S", ""), wire["execute"](""), wire["message"](b"S")
    idle, active, failed = (b"Z", b"I"), (b"Z", b"T"), (b"Z", b"E")
    columns = frames["columns"](oid)
    one = complete("SELECT 1")
    for sql, types, error in [
        (insert, (25, 25), [b"C42804", b"P25"]),
        (by_key, (25,), [b"C42883", b"P27"]),
        (by_text, (20,), [b"C42883", b"P27"]),
        (by_key.replace("$1", "$0"), (), [b"C42P02", b"P28"]),
        (by_key.replace("$1", "$2"), (), [b"C42P18"]),
        (insert.replace("$2", "$1"), (), [b"C42P08", b"P28"]),
        (insert + ",($2,$1)", (), [b"C42804", b"P33"]),
        (by_key.replace("$1", "$65536"), (), [b"C42P18"]),
        ("SELECT * FROM vals WHERE k=$65536 ORDER BY bad", (), [b"C42703", b"P44"]),
        ("INSERT INTO vals VALUES($65536,$65536)", (), [b"C42P08", b"P32"]),
        ("INSERT INTO vals VALUES($65536,NULL),('bad',NULL)", (), [b"C22P02", b"P39"]),
        (by_key.replace("$1", "$2147483647"), (), [b"C42P02", b"P28"]),
    ]:
        exchange(parse(sql, *types) + statement + sync, (b"E", error), idle)
        exchange(statement + sync, (b"E", [b"C26000"]), idle)

    # An empty Parse preserves even an unresolved OID. No expression
    # needs a type until Bind attempts to decode the supplied parameter.
    prior = run("INSERT INTO vals VALUES(9)")
    inserted = parsed, bound, no_data, complete("INSERT 0 1")
    exchange(prior + parse("", 0) + statement + sync, *inserted, parsed, params(0), no_data, idle)
    execute(observer, by_key, selected([["9", None]]), values=[b"9"])
    exchange(bind([]) + sync, (b"E", [b"C08P01"]), idle)
    for value in (None, b"1"):
        exchange(bind([value]) + fetch + sync, (b"E", [b"CXX000"]), idle)
    execute(observer, "DELETE FROM vals WHERE k=9", {"tag": "DELETE 1"})
    exchange(prior + parse("", 23, 26) + statement + sync, *inserted, parsed, params(23, 26), no_data, idle)
    execute(observer, by_key, selected([["9", None]]), values=[b"9"])
    exchange(bind([b"-2147483648", b"4294967295"]) + fetch + sync, bound, (b"I", b""), idle)
    exchange(bind([bytes(4), bytes(4)], 1) + fetch + sync, bound, (b"I", b""), idle)
    for values, fmt, error in [
        ([b"2147483648", None], 0, b"C22003"),
        ([None, b"4294967296"], 0, b"C22003"),
        ([bytes(3), None], 1, b"C08P01"),
        ([None, bytes(5)], 1, b"C22P03"),
    ]:
        exchange(bind(values, fmt) + fetch + sync, (b"E", [error]), idle)
    execute(observer, "DELETE FROM vals WHERE k=9", {"tag": "DELETE 1"})
    exchange(prior + parse("BEGIN", 0) + statement + sync, *inserted, (b"E", [b"C42P18"]), idle)
    execute(observer, query, selected(rows))

    # All operands in one row are transformed before assignment. The
    # following row already knows the first row's inferred parameter type.
    execute(observer, "BEGIN", {"tag": "BEGIN"}, "INTRANS")
    execute(observer, "INSERT INTO vals VALUES($1,NULL),(9,$1)", {"tag": "INSERT 0 2"},
            "INTRANS", values=[b"+08"])
    execute(observer, by_text, selected([["9", "8"]]), "INTRANS", values=[b"8"])
    execute(observer, "ROLLBACK", {"tag": "ROLLBACK"})

    exchange(parse(insert, 0, 25) + statement + sync, parsed, params(20, 25), no_data, idle)
    for values, formats, error in [
        ([None], (), b"C08P01"),
        ([None, None], (1, 0, 1), b"C08P01"),
        ([None, None], (2,), b"C22023"),
        ([b"", None], (), b"C22P02"),
        ([b"9223372036854775808", None], (0,), b"C22003"),
        ([b"1234567", None], (1,), b"C08P01"),
        ([b"123456789", None], (1,), b"C22P03"),
        ([None, b"a\0b"], (0,), b"C22021"),
        ([None, b"\xff"], (1,), b"C22021"),
    ]:
        exchange(bind(values, *formats) + fetch + sync, (b"E", [error]), idle)
    exchange(statement + sync, params(20, 25), no_data, idle)
    write = bind([pack("!q", 7), b"private"], 1) + fetch
    bad = bind([b"bad", b""])
    exchange(write + bad + run("DELETE FROM vals") + sync,
             bound, complete("INSERT 0 1"), (b"E", [b"C22P02"]), idle)
    execute(observer, query, selected(rows))
    exchange(run("BEGIN") + sync, parsed, bound, no_data, complete("BEGIN"), active)
    exchange(parse(insert) + write + sync, parsed, bound, complete("INSERT 0 1"), active)
    exchange(bad + run("ROLLBACK") + sync, (b"E", [b"C22P02"]), failed)
    exchange(run("ROLLBACK") + sync, parsed, bound, no_data, complete("ROLLBACK"), idle)
    execute(observer, query, selected(rows))

    # The same 08P01 can precede or follow replacement of the old portal.
    describe = wire["describe"](b"P", "")
    refused, empty = (b"E", [b"C25P02"]), (b"I", b"")
    truncated = wire["message"](b"B", pack("!HHHI", 0, 0, 1, 4) + b"1")
    for request, error, execution in [
        (bind([]), b"C08P01", refused),
        (bind([b"1"], 0, 1), b"C08P01", refused),
        (truncated, b"C08P01", empty),
        (bind([b"1"], 1), b"C08P01", empty),
        (bind([b"123456789"], 1), b"C22P03", empty),
        (bind([b"bad"]), b"C22P02", empty),
        (bind([b"1"], 2), b"C22023", empty),
    ]:
        exchange(run("BEGIN") + sync, parsed, bound, no_data, complete("BEGIN"), active)
        exchange(parse("ROLLBACK") + bind([]) + sync, parsed, bound, active)
        exchange(parse(by_key) + request + run("ROLLBACK") + sync, parsed, (b"E", [error]), failed)
        exchange(describe + fetch + sync, no_data, execution, failed)
        exchange(run("INSERT INTO vals VALUES(10)") + sync, refused, failed)

        # In E a newly bound recovery command survives both checks. Even
        # an unused declared parameter prevents Bind before input conversion.
        exchange(parse("ROLLBACK") + bind([]) + sync, parsed, bound, failed)
        exchange(parse("ROLLBACK", 20) + bind([]) + sync, parsed, (b"E", [b"C08P01"]), failed)
        exchange(bind([b"bad"]) + sync, refused, failed)
        exchange(bind([b"1"]) + sync, refused, failed)
        exchange(fetch + sync, complete("ROLLBACK"), idle)
    execute(observer, query, selected(rows))

    exchange(parse(by_key) + statement + sync, parsed, params(20), columns, idle)
    exchange(bind([b"42"]) + fetch + sync, bound, row(b"42", literal.encode()), one, idle)
    exchange(bind([pack("!q", 1)], 1, outputs=(1,)) + fetch + sync,
             bound, row(pack("!q", 1), b""), one, idle)
    exchange(run("BEGIN") + sync, parsed, bound, no_data, complete("BEGIN"), active)
    exchange(parse(by_text) + bind([literal.encode()]) + sync, parsed, bound, active)
    exchange(parse(by_key, 20) + statement + fetch + sync,
             parsed, params(20), columns, row(b"42", literal.encode()), one, active)
    exchange(bind([b"1"]) + fetch + sync, bound, row(b"1", b""), one, active)
    exchange(parse(by_key, 25) + fetch + sync, (b"E", [b"C42883", b"P27"]), failed)
    exchange(statement + sync, (b"E", [b"C26000"]), failed)
    exchange(run("ROLLBACK") + sync, parsed, bound, no_data, complete("ROLLBACK"), idle)
    exchange(parse(insert) + bind([b"7", b"retry"]) + fetch + sync, parsed, bound, complete("INSERT 0 1"), idle)
    execute(observer, query, selected(rows[:2] + [["7", "retry"]] + rows[2:]))
    return oid


def failed_portal(exchange, run, observer):
    parse, bind, complete = wire["parse"], wire["bind"]("", ""), wire["complete"]
    parsed, bound, no_data = wire["PARSED"], wire["BOUND"], wire["NO_DATA"]
    describe, fetch, sync = wire["describe"](b"P", ""), wire["execute"](""), wire["message"](b"S")
    idle, active, failed = (b"Z", b"I"), (b"Z", b"T"), (b"Z", b"E")
    refused, empty = (b"E", [b"C25P02"]), (b"I", b"")
    syntax = parse("", "SELCT")
    syntax_error = b"E", [b"C42601", b"P1"]
    overflow = parse("", "INSERT INTO rescue VALUES(9223372036854775808)") + wire["bind"]("", "", outputs=[1])
    select = parse("", "SELECT * FROM rescue ORDER BY k")
    insert = run("INSERT INTO rescue VALUES(2)")
    execute(observer, "CREATE TABLE rescue(k bigint PRIMARY KEY, v text)", {"tag": "CREATE TABLE"})
    execute(observer, "INSERT INTO rescue VALUES(1)", {"tag": "INSERT 0 1"})

    # Simple Query discards the statement first. A missing relation
    # precedes portal replacement, a row constraint follows it.
    missing = (b"E", [b"C42P01", b"P15"])
    duplicate = (b"E", [b"C23505", b"nrescue_pkey", b"spublic", b"trescue"])
    for source, sql, error, metadata in [
        (parse("", "ROLLBACK"), "SELECT * FROM missing", missing, no_data),
        (select, "SELECT * FROM missing", missing, refused),
        (select, "INSERT INTO rescue VALUES(1)", duplicate, no_data),
    ]:
        exchange(wire["message"](b"Q", wire["string"]("BEGIN")), complete("BEGIN"), active)
        exchange(source + bind + sync, parsed, bound, active)
        exchange(wire["message"](b"Q", wire["string"](sql)), error, failed)
        exchange(describe + sync, metadata, failed)
        exchange(fetch + sync, refused, failed)
        exchange(run("ROLLBACK") + sync, parsed, bound, no_data, complete("ROLLBACK"), idle)

    # The failure can precede portal replacement, leave an empty portal,
    # or follow installation of a row descriptor. Check each frame separately.
    for old, request, replies, metadata, execution in [
        ("ROLLBACK", overflow, [parsed, (b"E", [b"C22003"])], no_data, empty),
        ("COMMIT", overflow, [parsed, (b"E", [b"C22003"])], no_data, empty),
        ("ROLLBACK", select + wire["bind"]("", "", outputs=[1, 0, 1]),
         [parsed, (b"E", [b"C08P01"])], refused, refused),
        ("ROLLBACK", syntax, [syntax_error], no_data, refused),
        ("COMMIT", wire["close"](b"S", "") + bind, [wire["CLOSED"], (b"E", [b"C26000"])], no_data, refused),
        ("ROLLBACK", select + wire["bind"]("", "", outputs=[2]) + fetch,
         [parsed, bound, (b"E", [b"C22023"])], refused, refused),
        ("ROLLBACK", parse("", "INSERT INTO rescue VALUES(NULL)") + bind + fetch,
         [parsed, bound, (b"E", [b"C23502", b"ck", b"spublic", b"trescue"])], no_data, refused),
    ]:
        exchange(wire["message"](b"Q", wire["string"]("BEGIN")), complete("BEGIN"), active)
        exchange(parse("", old) + bind + sync, parsed, bound, active)
        exchange(request + run("ROLLBACK") + sync, *replies, failed)
        exchange(describe + sync, metadata, failed)
        exchange(fetch + sync, execution, failed)
        exchange(insert + sync, refused, failed)
        execute(observer, "SELECT * FROM rescue ORDER BY k", dict(tag="SELECT 1", fields=FIELDS, rows=BASE[:1]))

        # A new recovery portal survives both Sync and a further Parse error in E.
        exchange(parse("", "ROLLBACK") + sync, parsed, failed)
        exchange(fetch + sync, execution, failed)
        exchange(bind + sync, bound, failed)
        exchange(syntax + sync, syntax_error, failed)
        exchange(parse("", "") + bind + sync, parsed, refused, failed)
        exchange(wire["message"](b"Q", wire["string"]("INSERT INTO rescue VALUES(2)")), refused, failed)
        exchange(describe + fetch + sync, no_data, complete("ROLLBACK"), idle)
        exchange(fetch + sync, (b"E", [b"C34000"]), idle)

    exchange(insert + sync, parsed, bound, no_data, complete("INSERT 0 1"), idle)
    execute(observer, "SELECT * FROM rescue ORDER BY k",
            dict(tag="SELECT 2", fields=FIELDS, rows=[["1", None], ["2", None]]))


def portal_lifetime(exchange, observer):
    sql = "SELECT * FROM views ORDER BY k"
    execute(observer, "CREATE TABLE views(k bigint PRIMARY KEY, v text)", {"tag": "CREATE TABLE"})
    execute(observer, "INSERT INTO views VALUES(1,NULL)", {"tag": "INSERT 0 1"})
    oid = execute(observer, sql, dict(tag="SELECT 1", fields=FIELDS, rows=BASE[:1])).ftable(0)
    columns = frames["columns"](oid)
    parse, bind = wire["parse"]("", sql), wire["bind"]("", "")
    describe, fetch = wire["describe"](b"P", ""), wire["execute"]("")
    close, closed = wire["close"](b"P", ""), wire["CLOSED"]
    parsed, bound, no_data = wire["PARSED"], wire["BOUND"], wire["NO_DATA"]
    sync, flush = wire["message"](b"S"), wire["message"](b"H")
    idle, active, failed = (b"Z", b"I"), (b"Z", b"T"), (b"Z", b"E")
    complete, row = wire["complete"], wire["row"]
    first, second, third = row(b"1", None), row(b"2", b""), row(b"3", b"x")
    missing = b"E", [b"C34000"]
    empty = b"I", b""

    def query(text):
        return wire["message"](b"Q", wire["string"](text))

    def begin():
        exchange(query("BEGIN"), complete("BEGIN"), active)

    # Describe after Execute must not turn COMMIT into a silent rollback.
    begin()
    insert = wire["parse"]("", "INSERT INTO views VALUES(2,'')") + bind + fetch
    exchange(insert + sync, parsed, bound, complete("INSERT 0 1"), active)
    exchange(parse + bind + sync, parsed, bound, active)
    exchange(fetch + sync, first, second, complete("SELECT 2"), active)
    exchange(describe + sync, columns, active)
    exchange(fetch + describe + fetch + sync, complete("SELECT 0"), columns, complete("SELECT 0"), active)
    exchange(query("COMMIT"), complete("COMMIT"), idle)
    execute(observer, sql, dict(tag="SELECT 2", fields=FIELDS, rows=BASE))
    exchange(describe + sync, missing, idle)

    # Replace a still-bound reader. Parse and Describe statement may look
    # at newer catalog versions but cannot advance or refresh that reader.
    begin()
    exchange(parse + sync, parsed, active)
    execute(observer, "INSERT INTO views VALUES(3,'x')", {"tag": "INSERT 0 1"})
    exchange(bind + sync, bound, active)
    execute(observer, "UPDATE views SET v='new' WHERE k=3", {"tag": "UPDATE 1"})
    exchange(wire["describe"](b"S", "") + describe + describe + fetch + sync,
             wire["parameters"](), columns, columns, columns, first, second, third, complete("SELECT 3"), active)
    exchange(bind + sync, bound, active)
    execute(observer, "DELETE FROM views WHERE k=3", {"tag": "DELETE 1"})
    exchange(bind + flush, bound)
    execute(observer, "INSERT INTO views VALUES(4,NULL)", {"tag": "INSERT 0 1"})
    exchange(wire["close"](b"S", "") + fetch + sync, closed, first, second, complete("SELECT 2"), active)
    exchange(parse + bind + close + close + bind + sync, parsed, bound, closed, closed, bound, active)
    exchange(query(""), empty, active)
    exchange(fetch + sync, first, second, row(b"4", None), complete("SELECT 3"), active)
    exchange(query("ROLLBACK"), complete("ROLLBACK"), idle)
    exchange(fetch + sync, missing, idle)

    # An implicit unit also starts the SELECT at Bind, even without Sync.
    exchange(parse + bind + flush, parsed, bound)
    execute(observer, "DELETE FROM views WHERE k=4", {"tag": "DELETE 1"})
    exchange(fetch + fetch + sync, first, second, row(b"4", None), complete("SELECT 3"), complete("SELECT 0"), idle)
    exchange(bind + close + fetch + sync, bound, closed, missing, idle)
    exchange(wire["parse"]("", "") + bind + fetch + fetch + sync, parsed, bound, empty, empty, idle)

    begin()
    exchange(wire["parse"]("", "DELETE FROM views") + bind + fetch + describe + sync,
             parsed, bound, complete("DELETE 2"), no_data, active)
    exchange(fetch + sync, (b"E", [b"C55000"]), failed)
    exchange(describe + sync, no_data, failed)
    exchange(query("ROLLBACK"), complete("ROLLBACK"), idle)
    begin()
    exchange(parse + bind + sync, parsed, bound, active)
    exchange(wire["parse"]("", "SELCT") + fetch + sync, (b"E", [b"C42601", b"P1"]), failed)
    exchange(describe + sync, (b"E", [b"C25P02"]), failed)
    exchange(query("ROLLBACK"), complete("ROLLBACK"), idle)

    # Leave both a staged deletion and an unexecuted SELECT for Terminate.
    begin()
    exchange(query("DELETE FROM views"), complete("DELETE 2"), active)
    exchange(parse + bind + sync, parsed, bound, active)


def result_formats(exchange, run, observer):
    sql = "SELECT * FROM nums ORDER BY k"
    ids = "SELECT 'nums'::regclass::oid AS x"
    execute(observer, "CREATE TABLE nums(k bigint, v text)", {"tag": "CREATE TABLE"})
    execute(observer, "INSERT INTO nums VALUES(-9223372036854775808,NULL),(-42,''),"
            "(9223372036854775807,'猫'),(NULL,'end')", {"tag": "INSERT 0 4"})
    values = [(-(2**63), None), (-42, b""), (2**63 - 1, "猫".encode()), (None, b"end")]
    text = [(str(k).encode() if k is not None else None, v) for k, v in values]
    binary = [(pack("!q", k) if k is not None else None, v) for k, v in values]
    expected = dict(tag="SELECT 4", fields=FIELDS, rows=[
        [k.decode() if k is not None else None, v.decode() if v is not None else None] for k, v in text])
    oid = execute(observer, sql, expected).ftable(0)
    if not oid:
        raise AssertionError("missing nums origin")

    for query, types, rows in [(sql, [20, 25], binary), (ids, [26], [(pack("!I", oid),)])]:
        result = observer.exec_params(query.encode(), None, result_format=1)
        check(query, result.status, pq.ExecStatus.TUPLES_OK)
        check(query, [(result.ftype(i), result.fformat(i)) for i in range(result.nfields)],
              [(typ, 1) for typ in types])
        check(query, [tuple(result.get_value(i, j) for j in range(result.nfields))
                      for i in range(result.ntuples)], rows)
        check(query, observer.transaction_status, pq.TransactionStatus.IDLE)

    parse, column, row, complete = (wire[k] for k in ("parse", "column", "row", "complete"))
    statement, portal = (wire["describe"](kind, "") for kind in (b"S", b"P"))
    parsed, bound, params = wire["PARSED"], wire["BOUND"], wire["parameters"]()
    fetch, sync = wire["execute"](""), wire["message"](b"S")
    idle, active = (b"Z", b"I"), (b"Z", b"T")

    def bind(*codes):
        return wire["bind"]("", "", outputs=codes)

    def columns(k, v):
        return wire["description"](column("k", 20, 8, fmt=k, table=oid, number=1),
                                   column("v", 25, -1, fmt=v, table=oid, number=2))

    def result(rows):
        return [row(*pair) for pair in rows] + [complete("SELECT 4")]

    exchange(parse("", sql) + bind(1) + statement + portal + fetch + sync,
             parsed, bound, params, columns(0, 0), columns(1, 1), *result(binary), idle)
    exchange(bind(1, 0, 1) + fetch + sync, (b"E", [b"C08P01"]), idle)
    exchange(bind(0, 1) + portal + fetch + sync, bound, columns(0, 1), *result(text), idle)
    exchange(bind(1) + fetch + sync, bound, *result(binary), idle)
    exchange(bind(1) + bind() + portal + fetch + sync, bound, bound, columns(0, 0), *result(text), idle)

    # Empty Simple Query has its own ReadyForQuery before Sync. It drops
    # the statement without releasing the reader or changing its formats.
    exchange(wire["message"](b"Q", wire["string"]("BEGIN")), complete("BEGIN"), active)
    exchange(parse("", sql) + bind(1, 0) + wire["message"](b"H"), parsed, bound)
    exchange(wire["message"](b"Q", wire["string"]("")), (b"I", b""), active)
    exchange(sync, active)
    exchange(portal + fetch + sync, columns(1, 0), *result(binary), active)
    exchange(statement + sync, (b"E", [b"C26000"]), (b"Z", b"E"))
    exchange(run("ROLLBACK") + sync, parsed, bound, wire["NO_DATA"], complete("ROLLBACK"), idle)

    # A new statement with a different result width cannot change the bound formats.
    exchange(run("BEGIN") + sync, parsed, bound, wire["NO_DATA"], complete("BEGIN"), active)
    exchange(parse("", sql) + bind(1, 0) + sync, parsed, bound, active)
    exchange(parse("", ids) + portal + fetch + sync, parsed, columns(1, 0), *result(binary), active)
    exchange(bind(1) + portal + fetch + sync, bound, wire["description"](column("x", 26, fmt=1)),
             row(pack("!I", oid)), complete("SELECT 1"), active)
    exchange(wire["message"](b"Q", wire["string"](sql)), columns(0, 0), *result(text), active)
    exchange(run("ROLLBACK") + sync, parsed, bound, wire["NO_DATA"], complete("ROLLBACK"), idle)

    # PostgreSQL checks the code only while starting the first DataRow.
    exchange(parse("", "SELECT * FROM nums WHERE k=7") + bind(2) + portal + fetch + sync,
             parsed, bound, columns(2, 2), complete("SELECT 0"), idle)
    insert = parse("", "INSERT INTO nums VALUES(7,'private')") + bind(2, 1) + portal + fetch
    invalid = parse("", sql) + bind(1, 256) + portal + fetch
    failure = parsed, bound, columns(1, 256), (b"E", [b"C22023"])
    exchange(insert + invalid + run("ROLLBACK") + sync, parsed, bound, wire["NO_DATA"],
             complete("INSERT 0 1"), *failure, idle)
    execute(observer, sql, expected)
    exchange(run("BEGIN") + sync, parsed, bound, wire["NO_DATA"], complete("BEGIN"), active)
    exchange(invalid + run("ROLLBACK") + sync, *failure, (b"Z", b"E"))
    exchange(run("ROLLBACK") + sync, parsed, bound, wire["NO_DATA"], complete("ROLLBACK"), idle)
    exchange(run(sql) + sync, parsed, bound, columns(0, 0), *result(text), idle)


def mixed_boundaries(exchange, observer, oid, reference):
    parsed, bound, complete = wire["PARSED"], wire["BOUND"], wire["complete"]
    flush, sync = wire["message"](b"H"), wire["message"](b"S")
    idle, active, failed = (b"Z", b"I"), (b"Z", b"T"), (b"Z", b"E")

    def query(sql):
        return wire["message"](b"Q", wire["string"](sql))

    def run(sql):
        return wire["parse"]("", sql) + wire["bind"]("", "") + wire["execute"]("")

    insert = "INSERT INTO cycles VALUES(4)"
    lookup = "SELECT * FROM cycles WHERE k=4"
    absent = dict(tag="SELECT 0", fields=FIELDS, rows=[])
    selected = frames["columns"](oid), complete("SELECT 0")
    exchange(wire["close"](b"P", "") + flush, wire["CLOSED"])
    exchange(query(lookup), *selected, idle)
    exchange(sync, idle)

    def publish_before_sync():
        exchange(query(insert), complete("INSERT 0 1"), idle)
        # The Simple Query must publish before the client even sends Sync.
        execute(observer, lookup, dict(tag="SELECT 1", fields=FIELDS, rows=[["4", None]]))
        exchange(sync, idle)
        exchange(run("DELETE FROM cycles WHERE k=4") + sync, parsed, bound, complete("DELETE 1"), idle)
        execute(observer, lookup, absent)

    # Analysis can acquire locks and bind a snapshot without executing SQL.
    parse, bind = wire["parse"], wire["bind"]("", "")
    for prefix, expected in [
        (parse("", lookup), [parsed]),
        (parse("", lookup) + bind, [parsed, bound]),
        (parse("", insert) + bind, [parsed, bound]),
    ]:
        exchange(prefix + flush, *expected)
        publish_before_sync()
        exchange(prefix + flush, *expected)
        exchange(query("SELECT * FROM nowhere"), (b"E", [b"C42P01", b"P15"]), idle)
        exchange(sync, idle)

    exchange(parse("", lookup) + bind + flush, parsed, bound)
    exchange(query(""), (b"I", b""), idle)
    exchange(wire["execute"]("") + sync, (b"E", [b"C34000"]), idle)

    # A Simple Query ends the implicit portal but preserves the named plan.
    name = "before_execute"
    statement = parse(name, "SELECT * FROM cycles WHERE k=$1")
    for prefix, expected in [
        (statement, [parsed]),
        (statement + wire["bind"](name, name, [b"1"]), [parsed, bound]),
    ]:
        exchange(prefix + flush, *expected)
        exchange(query(insert), complete("INSERT 0 1"), idle)
        execute(observer, lookup, dict(tag="SELECT 1", fields=FIELDS, rows=[["4", None]]))
        exchange(wire["execute"](name) + sync, (b"E", [b"C34000"]), idle)
        exchange(wire["bind"](name, name, [b"4"], outputs=[1, 0]) + wire["execute"](name)
                 + wire["close"](b"S", name) + sync,
                 bound, wire["row"](pack("!q", 4), None), complete("SELECT 1"), wire["CLOSED"], idle)
        exchange(run("DELETE FROM cycles WHERE k=4") + sync, parsed, bound, complete("DELETE 1"), idle)
        execute(observer, lookup, absent)

    for end, abort in [("COMMIT", False), ("ROLLBACK", False), ("COMMIT", True)]:
        exchange(query("BEGIN"), complete("BEGIN"), active)
        if abort:
            exchange(query("SELECT * FROM nowhere"), (b"E", [b"C42P01", b"P15"]), failed)
        exchange(run(end) + flush, parsed, bound, complete("ROLLBACK" if abort else end))
        publish_before_sync()

    for sql, expected in [(lookup, selected), ("", [(b"I", b"")])]:
        exchange(query("BEGIN"), complete("BEGIN"), active)
        exchange(run("ROLLBACK") + flush, parsed, bound, complete("ROLLBACK"))
        exchange(query(sql) + sync, *expected, idle, idle)

    # A rejected Query body never reaches SQL processing. It ends the implicit
    # unit but preserves the unnamed statement, even before the next Sync.
    for prefix, expected in [
        (parse("", insert), [parsed]),
        (run(insert), [parsed, bound, complete("INSERT 0 1")]),
    ]:
        for body, code in [(b"\xff\0", b"C22021"), (b"SELECT\0x", b"C08P01")]:
            exchange(prefix + flush, *expected)
            exchange(wire["message"](b"Q", body), (b"E", [code]), idle)
            exchange(wire["describe"](b"S", "") + flush, wire["parameters"](), wire["NO_DATA"])
            exchange(sync, idle)
            execute(observer, lookup, absent)
            exchange(run(lookup) + sync, parsed, bound, complete("SELECT 0"), idle)

    # A complete Sync ends discard even when the body itself is invalid.
    bad_sync = wire["message"](b"S", b"x")
    invalid = (b"E", [b"C08P01"])
    # An Execute must contain one terminated portal name and exactly one
    # int32 row limit. A malformed frame aborts even an earlier implicit write.
    for body in (b"", b"p", bytes(4), bytes(6), b"p" + bytes(4), b"p" + bytes(6)):
        exchange(run(insert) + wire["message"](b"E", body) + run(insert) + sync,
                 parsed, bound, complete("INSERT 0 1"), invalid, idle)
        execute(observer, lookup, absent)
    exchange(bad_sync + bad_sync, invalid, idle, invalid, idle)
    exchange(run(insert) + flush, parsed, bound, complete("INSERT 0 1"))
    exchange(bad_sync, invalid, idle)
    execute(observer, lookup, absent)
    exchange(bind + sync, bound, idle)
    exchange(query("BEGIN"), complete("BEGIN"), active)
    exchange(run(insert) + flush, parsed, bound, complete("INSERT 0 1"))
    exchange(bad_sync, invalid, failed)
    exchange(bind + flush, (b"E", [b"C25P02"]))
    exchange(run("ROLLBACK") + bad_sync, invalid, failed)
    exchange(run("ROLLBACK") + sync, parsed, bound, complete("ROLLBACK"), idle)
    execute(observer, lookup, absent)

    # Keep the same named plan through both kinds of rollback.
    survivor = "survivor"
    exchange(parse(survivor, "SELECT * FROM cycles WHERE k=$1") + sync, parsed, idle)
    reuse = wire["bind"](survivor, survivor, [b"1"]) + wire["execute"](survivor)
    original = bound, wire["row"](b"1", None), complete("SELECT 1")
    exchange(run(insert) + bad_sync, parsed, bound, complete("INSERT 0 1"), invalid, idle)
    execute(observer, lookup, absent)
    exchange(reuse + sync, *original, idle)

    # Probe Bind first in a separate cycle. PostgreSQL's next Parse has
    # its own failure mode, checked independently below.
    exchange(run(insert) + flush, parsed, bound, complete("INSERT 0 1"))
    switch = query("INSERT INTO cycles VALUES(5)")
    rejected = b"E", [b"C0A000"]
    if reference:
        exchange(switch + sync, complete("INSERT 0 1"), active, idle)
    else:
        exchange(switch + sync, rejected, idle, idle)
    exchange(bind + sync, (b"E", [b"C26000"]), idle)
    execute(observer, lookup, absent)
    execute(observer, "SELECT * FROM cycles WHERE k=5", absent)

    exchange(reuse + wire["close"](b"S", survivor) + sync, *original, wire["CLOSED"], idle)

    if not reference:
        exchange(run(insert) + flush, parsed, bound, complete("INSERT 0 1"))
        exchange(switch, rejected, idle)
        exchange(query(lookup), *selected, idle)
        execute(observer, lookup, absent)
        execute(observer, "SELECT * FROM cycles WHERE k=5", absent)
        exchange(sync, idle)

    # An implicit Execute needs Sync even after replacing its portal.
    for prefix, expected in [
        (run(insert), [parsed, bound, complete("INSERT 0 1")]),
        (run(lookup), [parsed, bound, complete("SELECT 0")]),
        (run(insert) + parse("", lookup) + bind, [parsed, bound, complete("INSERT 0 1"), parsed, bound]),
    ]:
        exchange(query("BEGIN"), complete("BEGIN"), active)
        exchange(run("COMMIT") + flush, parsed, bound, complete("COMMIT"))
        exchange(prefix + flush, *expected)
        execute(observer, lookup, absent)
        if reference:
            # PostgreSQL 18.7 leaves the transaction in STARTED and fails the next Parse.
            exchange(switch, complete("INSERT 0 1"), active)
            exchange(sync, idle)
            execute(observer, lookup, absent)
            execute(observer, "SELECT * FROM cycles WHERE k=5", absent)
            exchange(run(insert) + sync, (b"E", [b"CXX000"]), idle)
        else:
            exchange(switch, rejected, idle)
            exchange(sync, idle)
        execute(observer, "SELECT * FROM cycles WHERE k=5", absent)
        execute(observer, lookup, absent)
        exchange(run(lookup) + sync, parsed, bound, complete("SELECT 0"), idle)


def mixed_settings(exchange, run, observer):
    startup = local["startup"]
    status, complete = startup["status"], wire["complete"]
    idle, active, failed = startup["IDLE"], startup["ACTIVE"], startup["FAILED"]
    ack = wire["PARSED"], wire["BOUND"], wire["NO_DATA"]
    flush, sync = wire["message"](b"H"), wire["message"](b"S")

    def simple(sql, *expected):
        exchange(wire["message"](b"Q", wire["string"](sql)), *expected)

    simple("BEGIN", complete("BEGIN"), active)
    exchange(run("INSERT INTO cycles VALUES(4)") + flush, *ack, complete("INSERT 0 1"))
    simple("SET application_name='label'", complete("SET"), status("label"), active)
    lookup = "SELECT * FROM cycles WHERE k=4"
    execute(observer, lookup, dict(tag="SELECT 0", fields=FIELDS, rows=[]))
    exchange(sync, active)
    execute(observer, lookup, dict(tag="SELECT 0", fields=FIELDS, rows=[]))
    simple("COMMIT", complete("COMMIT"), idle)
    execute(observer, lookup, dict(tag="SELECT 1", fields=FIELDS, rows=[["4", None]]))
    execute(observer, "DELETE FROM cycles WHERE k=4", {"tag": "DELETE 1"})

    simple("SET application_name='before'", complete("SET"), status("before"), idle)
    simple("BEGIN; SET application_name='temp'", complete("BEGIN"), complete("SET"), status("temp"), active)
    exchange(run("BEGIN") + flush, *ack, startup["NESTED"], complete("BEGIN"))
    exchange(sync, active)
    # Flush the rollback completion. The next command's responses must still
    # precede the restored name, which is reported only at Sync.
    exchange(run("ROLLBACK") + flush, *ack, complete("ROLLBACK"))
    exchange(run("COMMIT") + sync, *ack, startup["NO_TX"], complete("COMMIT"), status("before"), idle)
    exchange(run("ROLLBACK") + sync, *ack, startup["NO_TX"], complete("ROLLBACK"), idle)
    simple("BEGIN; SET application_name='kept'", complete("BEGIN"), complete("SET"), status("kept"), active)
    exchange(run("COMMIT") + sync, *ack, complete("COMMIT"), idle)

    parse = wire["parse"]
    for request, responses in [
        (parse("", "SELECT * FROM nowhere"), [(b"E", [b"C42P01", b"P15"])]),
        (parse("", "BEGIN") + wire["bind"]("", "", values=[b"1"]), [wire["PARSED"], (b"E", [b"C08P01"])]),
        (run("INSERT INTO cycles VALUES(1)"), [*ack, (b"E", [b"C23505", b"ncycles_pkey", b"spublic", b"tcycles"])]),
    ]:
        simple("BEGIN; SET application_name='tx'", complete("BEGIN"), complete("SET"), status("tx"), active)
        exchange(request + run("ROLLBACK") + sync, *responses, status("kept"), failed)
        exchange(run("BEGIN") + sync, (b"E", [b"C25P02"]), failed)
        exchange(run("COMMIT") + sync, *ack, complete("ROLLBACK"), idle)
        simple("SET application_name='kept'", complete("SET"), idle)


@contextmanager
def require_mismatch(stage, wrong, observed):
    try:
        yield
    except AssertionError as exc:
        if exc.args != ((stage, wrong, observed),):
            raise
    else:
        raise AssertionError(("accepted incorrect extended result", stage, wrong))


def reject_mutations(exchange, observer, server):
    wrong = [["1", ""], ["2", ""]]
    result = dict(tag="SELECT 2", fields=FIELDS, rows=BASE)
    with require_mismatch(SELECT, dict(result, rows=wrong), result):
        readback(observer, wrong)

    request = (wire["parse"]("", SELECT) + wire["bind"]("", "") +
               wire["execute"]("") + wire["message"](b"S"))
    parsed, bound = wire["PARSED"], wire["BOUND"]
    first, empty = wire["row"](b"1", None), wire["row"](b"1", b"")
    tail = wire["row"](b"2", b""), wire["complete"]("SELECT 2"), (b"Z", b"I")
    exchange(request, parsed, bound, first, *tail)
    # After the first mismatch, check every remaining frame through Sync.
    with require_mismatch(request, empty, first):
        exchange(request, parsed, bound, empty, *tail)
    exchange(b"", *tail)
    with require_mismatch(request, bound, parsed):
        exchange(request, bound, parsed, first, *tail)
    exchange(b"", bound, first, *tail)
    print(f"{server}: unnamed extended controls rejected wrong rows, DataRow and response order.")


def projection(exchange, observer):
    execute(observer, 'CREATE TABLE items(id bigint PRIMARY KEY, "Label" text)', {"tag": "CREATE TABLE"})
    execute(observer, "INSERT INTO items VALUES(2,'猫'),(1,NULL)", {"tag": "INSERT 0 2"})
    execute(observer, "CREATE INDEX by_id ON items(id)", {"tag": "CREATE INDEX"})
    result = execute(observer, "SELECT * FROM items ORDER BY id",
                     dict(tag="SELECT 2", fields=[["id", 20, -1], ["Label", 25, -1]], rows=[["1", None], ["2", "猫"]]))
    oid = result.ftable(0)
    if not oid:
        raise AssertionError("missing items origin")
    column, desc, row, complete = (wire[k] for k in ("column", "description", "row", "complete"))
    key = column("id", 20, 8, table=oid, number=1)
    label = column("Label", 25, -1, table=oid, number=2)
    cat = "猫".encode()
    idle, two = (b"Z", b"I"), complete("SELECT 2")

    def query(sql):
        return wire["message"](b"Q", wire["string"](sql))

    execute(observer, "CREATE TABLE projected(k bigint PRIMARY KEY)", {"tag": "CREATE TABLE"})
    execute(observer, "INSERT INTO projected VALUES(1)", {"tag": "INSERT 0 1"})
    origin = execute(observer, "SELECT k FROM projected",
                     dict(tag="SELECT 1", fields=[["k", 20, -1]], rows=[["1"]])).ftable(0)
    field = desc(column("k", 20, 8, table=origin, number=1))
    exchange(query("SELECT k FROM projected; INSERT INTO projected VALUES(2) RETURNING k"),
             field, row(b"1"), complete("SELECT 1"), field, row(b"2"), complete("INSERT 0 1"), idle)

    exchange(query("SELECT id FROM items ORDER BY id"), desc(key), row(b"1"), row(b"2"), two, idle)
    exchange(query('SELECT "Label" FROM items ORDER BY id'), desc(label), row(None), row(cat), two, idle)
    exchange(query('SELECT "Label", *, ID FROM items ORDER BY id'), desc(label, key, label, key),
             row(None, b"1", None, b"1"), row(cat, b"2", cat, b"2"), two, idle)
    exchange(query("SELECT FROM items ORDER BY id"), desc(), row(), row(), two, idle)
    exchange(query('SELECT "Label" FROM items WHERE id=3'), desc(label), complete("SELECT 0"), idle)

    parse, sync = wire["parse"], wire["message"](b"S")
    statement, portal = (wire["describe"](kind, "") for kind in (b"S", b"P"))
    for sql, code, pos in [
        ("SELECT /*猫*/ id,bad FROM items WHERE nope=1 ORDER BY lost", b"C42703", b"P17"),
        ("SELECT (label) FROM items", b"C42703", b"P9"),
        ("SELECT bad FROM nowhere", b"C42P01", b"P17"),
    ]:
        error = b"E", [code, pos]
        exchange(query(sql), error, idle)
        exchange(parse("", sql) + statement + sync, error, idle)

    # ORDER BY adds a hidden entry only when the source is absent from the target list.
    wide = "SELECT " + "id," * 1663 + "id"
    exchange(parse("", wide + " FROM items ORDER BY id") + sync, wire["PARSED"], idle)
    for suffix in [",id FROM items", ' FROM items ORDER BY "Label"']:
        exchange(parse("", wide + suffix) + sync, (b"E", [b"C54011"]), idle)

    sql = 'SELECT "Label", id, id FROM items WHERE id=$1'
    fields = desc(label, key, key)
    exchange(parse("", sql) + statement + sync, wire["PARSED"], wire["parameters"](20), fields, idle)
    execute(observer, "ALTER TABLE items ADD extra bigint", {"tag": "ALTER TABLE"})
    exchange(statement + sync, wire["parameters"](20), fields, idle)
    exchange(wire["bind"]("", "", values=[b"2"], outputs=[1, 0]) + sync, (b"E", [b"C08P01"]), idle)
    bind = wire["bind"]("", "", values=[b"2"], outputs=[0, 1, 0])
    binary = column("id", 20, 8, table=oid, number=1, fmt=1)
    exchange(bind + portal + wire["execute"]("") + sync, wire["BOUND"], desc(label, binary, key),
             row(cat, pack("!q", 2), b"2"), complete("SELECT 1"), idle)

    # Reuse a bound projection after source Close and across a partial fetch.
    plan = parse("project", 'SELECT "Label", id, id FROM items ORDER BY id')
    start = wire["bind"]("out", "project", outputs=[0, 1, 0])
    show = wire["describe"](b"P", "out")
    exchange(plan + start + wire["close"](b"S", "project") + wire["execute"]("out", 1) +
             show + wire["execute"]("out") + sync,
             wire["PARSED"], wire["BOUND"], wire["CLOSED"], row(None, pack("!q", 1), b"1"), wire["SUSPENDED"],
             desc(label, binary, key), row(cat, pack("!q", 2), b"2"), complete("SELECT 1"), idle)
    for sql, expected, rows in [
        ('SELECT "Label" FROM items WHERE id = NULL', desc(label), []),
        ('SELECT FROM items ORDER BY id', desc(), [row(), row()]),
    ]:
        exchange(parse("", sql) + wire["bind"]("", "") + portal + wire["execute"]("") + sync,
                 wire["PARSED"], wire["BOUND"], expected, *rows, complete(f"SELECT {len(rows)}"), idle)


def metadata_rebind(exchange, observer):
    def parse(sql):
        return wire["parse"]("", sql)

    bind, fetch, sync = wire["bind"]("", ""), wire["execute"](""), wire["message"](b"S")
    statement, portal = (wire["describe"](kind, "") for kind in (b"S", b"P"))
    parsed, bound, params = wire["PARSED"], wire["BOUND"], wire["parameters"]
    complete, idle = wire["complete"], (b"Z", b"I")
    execute(observer, "CREATE TABLE u(k bigint, v text)", {"tag": "CREATE TABLE"})
    sql = "SELECT * FROM u"
    oid = execute(observer, sql, dict(tag="SELECT 0", fields=FIELDS, rows=[])).ftable(0)
    if not oid:
        raise AssertionError("missing u origin")

    def fields(name):
        column = wire["column"]
        return wire["description"](column("k", 20, 8, table=oid, number=1),
                                   column("v", 25, -1, table=oid, number=2),
                                   column(name, 25, -1, table=oid, number=3))

    # Parameter references are transformed before assignment within each row.
    exchange(parse("INSERT INTO u VALUES('1', $1)") + statement + sync,
             parsed, params(25), wire["NO_DATA"], idle)
    for values, code, position in [
        ("('bad', $0)", b"C42P02", b"P29"),
        ("('bad', $2147483647)", b"C42P02", b"P29"),
        ("('bad', $1, $0)", b"C42P02", b"P33"),
        ("('bad', $1),(4,$0)", b"C22P02", b"P22"),
    ]:
        exchange(parse("INSERT INTO u VALUES" + values) + statement + sync, (b"E", [code, position]), idle)
        exchange(statement + sync, (b"E", [b"C26000"]), idle)

    # The unnamed SELECT survives execution of the older ROLLBACK portal.
    exchange(wire["message"](b"Q", wire["string"]("BEGIN; ALTER TABLE u ADD COLUMN draft text")),
             complete("BEGIN"), complete("ALTER TABLE"), (b"Z", b"T"))
    exchange(parse("ROLLBACK") + bind + parse(sql) + statement + fetch + sync,
             parsed, bound, parsed, params(), fields("draft"), complete("ROLLBACK"), idle)
    execute(observer, "ALTER TABLE u ADD COLUMN published text", {"tag": "ALTER TABLE"})
    stale = (b"E", [b"C0A000"])
    exchange(bind + portal + fetch + sync, stale, idle)
    exchange(statement + sync, params(), stale, idle)
    exchange(parse(sql) + bind + portal + fetch + sync,
             parsed, bound, fields("published"), complete("SELECT 0"), idle)


def simple_ddl(exchange, observer):
    message, complete, row = wire["message"], wire["complete"], wire["row"]
    sync, active = message(b"S"), (b"Z", b"T")

    def simple(sql):
        return message(b"Q", wire["string"](sql))

    exchange(simple("BEGIN"), complete("BEGIN"), active)
    exchange(wire["parse"]("", SELECT) + wire["bind"]("", "") + wire["execute"]("", 1) + sync,
             wire["PARSED"], wire["BOUND"], row(b"1", None), wire["SUSPENDED"], active)
    exchange(simple("ALTER TABLE cycles ADD COLUMN w text"), complete("ALTER TABLE"), active)
    exchange(wire["describe"](b"P", "") + sync, (b"E", [b"C34000"]), (b"Z", b"E"))
    exchange(simple("ROLLBACK"), complete("ROLLBACK"), (b"Z", b"I"))
    readback(observer, BASE)


def mixed_named(exchange, observer, oid):
    parse, bind, fetch, describe = (wire[k] for k in ("parse", "bind", "execute", "describe"))
    message, complete, row, column = (wire[k] for k in ("message", "complete", "row", "column"))
    sync, flush = message(b"S"), message(b"H")
    idle, active, failed = ((b"Z", code) for code in (b"I", b"T", b"E"))
    name = "mixed"
    mixed = wire["description"](column("k", 20, 8, fmt=1, table=oid, number=1),
                                column("v", 25, -1, table=oid, number=2))

    def simple(sql):
        return message(b"Q", wire["string"](sql))

    exchange(simple("BEGIN"), complete("BEGIN"), active)
    exchange(parse(name, SELECT) + bind(name, name, outputs=[1, 0]) + fetch(name, 1) + flush,
             wire["PARSED"], wire["BOUND"], row(pack("!q", 1), None), wire["SUSPENDED"])
    exchange(simple("UPDATE cycles SET v='later' WHERE k=2"), complete("UPDATE 1"), active)
    exchange(sync, active)
    readback(observer, BASE)
    exchange(describe(b"P", name) + fetch(name) + wire["close"](b"P", name) + sync,
             mixed, row(pack("!q", 2), b""), complete("SELECT 1"), wire["CLOSED"], active)
    exchange(simple("ALTER TABLE cycles ADD COLUMN w text"), complete("ALTER TABLE"), active)
    exchange(describe(b"S", name) + sync, wire["parameters"](), (b"E", [b"C0A000"]), failed)
    exchange(simple("ROLLBACK"), complete("ROLLBACK"), idle)
    exchange(bind(name, name) + fetch(name) + wire["close"](b"S", name) + sync,
             wire["BOUND"], row(b"1", None), row(b"2", b""), complete("SELECT 2"), wire["CLOSED"], idle)
    readback(observer, BASE)


def fetch_portal(exchange, run, observer):
    parse, bind, fetch, row, complete = (wire[k] for k in ("parse", "bind", "execute", "row", "complete"))
    parsed, bound, suspended, closed = (wire[k] for k in ("PARSED", "BOUND", "SUSPENDED", "CLOSED"))
    portal, close = wire["describe"](b"P", ""), wire["close"](b"P", "")
    sync, flush = wire["message"](b"S"), wire["message"](b"H")
    idle, active, missing = (b"Z", b"I"), (b"Z", b"T"), (b"E", [b"C34000"])
    query = "SELECT * FROM batches ORDER BY k"
    execute(observer, "CREATE TABLE batches(k bigint PRIMARY KEY, v text)", {"tag": "CREATE TABLE"})
    execute(observer, "INSERT INTO batches VALUES(3,'x'),(1,NULL),(2,'x')", {"tag": "INSERT 0 3"})
    oid = execute(observer, query, dict(tag="SELECT 3", fields=FIELDS,
                                       rows=[["1", None], ["2", "x"], ["3", "x"]])).ftable(0)
    first, second, third = row(b"1", None), row(b"2", b"x"), row(b"3", b"x")
    start = parse("", query) + bind("", "")
    one, two, drain = fetch("", 1), fetch("", 2), fetch("")
    zero = complete("SELECT 0")
    exchange(start + two + flush, parsed, bound, first, second, suspended)
    exchange(portal + one + two + drain + sync, frames["columns"](oid), third, suspended, zero, zero, idle)
    exchange(bind("", "") + two + two + sync, bound, first, second, suspended, third, complete("SELECT 1"), idle)
    exchange(bind("", "") + one + drain + sync, bound, first, suspended, second, third, complete("SELECT 2"), idle)
    exchange(bind("", "") + fetch("", 4) + sync, bound, first, second, third, complete("SELECT 3"), idle)
    exchange(bind("", "") + fetch("", 0xffffffff) + sync, bound, first, second, third, complete("SELECT 3"), idle)
    exchange(bind("", "") + one + sync, bound, first, suspended, idle)
    exchange(one + drain + sync, missing, idle)
    exchange(bind("", "") + one + close + one + drain + sync, bound, first, suspended, closed, missing, idle)
    exchange(bind("", "") + one + close + bind("", "") + one + sync,
             bound, first, suspended, closed, bound, first, suspended, idle)

    exchange(run("BEGIN") + sync, parsed, bound, wire["NO_DATA"], complete("BEGIN"), active)
    filtered = parse("", "SELECT * FROM batches WHERE v=$1 ORDER BY k")
    mixed = bind("", "", values=[b"x"], inputs=[1], outputs=[1, 0])
    column = wire["column"]
    description = wire["description"](column("k", 20, 8, fmt=1, table=oid, number=1),
                                      column("v", 25, -1, table=oid, number=2))
    exchange(filtered + mixed + sync, parsed, bound, active)
    execute(observer, "UPDATE batches SET v='y' WHERE k=2", {"tag": "UPDATE 1"})
    exchange(one + sync, row(pack("!q", 2), b"x"), suspended, active)
    execute(observer, "DELETE FROM batches WHERE k=3", {"tag": "DELETE 1"})
    exchange(parse("", query) + portal + sync, parsed, description, active)
    exchange(portal + one + flush, description, row(pack("!q", 3), b"x"), suspended)
    exchange(drain + close + sync, zero, closed, active)
    exchange(bind("", "") + one + close + one + drain + sync,
             bound, first, suspended, closed, missing, (b"Z", b"E"))
    exchange(run("ROLLBACK") + sync, parsed, bound, wire["NO_DATA"], complete("ROLLBACK"), idle)
    exchange(start + drain + sync, parsed, bound, first, row(b"2", b"y"), complete("SELECT 2"), idle)
    exchange(filtered + mixed + one + sync, parsed, bound, zero, idle)
    exchange(start + one + parse("", "SELCT") + one + sync,
             parsed, bound, first, suspended, (b"E", [b"C42601", b"P1"]), idle)
    exchange(drain + sync, missing, idle)
    exchange(parse("", "SELECT 'batches'::regclass::oid AS x") + bind("", "") + one + one + sync,
             parsed, bound, row(str(oid).encode()), suspended, zero, idle)


def insert_returning(exchange, run, observer):
    parse, bind, fetch, describe, close = (wire[k] for k in ("parse", "bind", "execute", "describe", "close"))
    parsed, bound, suspended, closed = (wire[k] for k in ("PARSED", "BOUND", "SUSPENDED", "CLOSED"))
    column, row, complete, send = (wire[k] for k in ("column", "row", "complete", "message"))
    sync, flush, idle, active = send(b"S"), send(b"H"), (b"Z", b"I"), (b"Z", b"T")
    select = "SELECT * FROM gifts ORDER BY k"

    def visible(rows):
        return execute(observer, select, dict(tag=f"SELECT {len(rows)}", fields=FIELDS, rows=rows)).ftable(0)

    execute(observer, "CREATE TABLE gifts(k bigint PRIMARY KEY, v text)", {"tag": "CREATE TABLE"})
    oid = visible([])
    sql = "INSERT INTO gifts VALUES ($1,$2),(1,NULL),(2,'') RETURNING v,*,k"
    statement, portal = describe(b"S", "give"), describe(b"P", "p")
    one, drain = fetch("p", 1), fetch("p")
    zero = complete("INSERT 0 0")

    def fields(binary):
        v = column("v", 25, -1, table=oid, number=2)
        k = column("k", 20, 8, table=oid, number=1)
        return wire["description"](v, column("k", 20, 8, fmt=binary, table=oid, number=1), v, k)

    cat = "猫".encode()
    values = [pack("!q", 3), cat]
    mixed = bind("p", "give", values, [1, 0], [0, 1, 0, 0])
    exchange(parse("give", sql) + statement + mixed + portal + sync,
             parsed, wire["parameters"](20, 25), fields(0), bound, fields(1), idle)
    visible([])
    exchange(bind("p", "give", values, [1], [1, 0]) + drain + sync, (b"E", [b"C08P01"]), idle)
    exchange(run("BEGIN") + mixed + one + sync, parsed, bound, wire["NO_DATA"], complete("BEGIN"),
             bound, row(cat, pack("!q", 3), cat, b"3"), suspended, active)
    visible([])
    # All writes are visible to a later statement before the portal is drained.
    exchange(close(b"S", "give") + run(select) + portal + sync, closed, parsed, bound, frames["columns"](oid),
             row(b"1", None), row(b"2", b""), row(b"3", cat), complete("SELECT 3"), fields(1), active)
    exchange(drain + one + sync, row(None, pack("!q", 1), None, b"1"), row(b"", pack("!q", 2), b"", b"2"),
             complete("INSERT 0 2"), zero, active)
    exchange(run("COMMIT") + sync, parsed, bound, wire["NO_DATA"], complete("COMMIT"), idle)
    rows = [["1", None], ["2", ""], ["3", "猫"]]
    visible(rows)

    def start(values, targets="k", formats=()):
        return parse("", f"INSERT INTO gifts VALUES {values} RETURNING {targets}") + bind("p", "", outputs=formats)

    exchange(start("(4),(5),(6)", formats=[1]) + one + flush, parsed, bound, row(pack("!q", 4)), suspended)
    visible(rows)
    exchange(close(b"P", "p") + sync, closed, idle)
    rows += [[str(i), None] for i in range(4, 7)]
    visible(rows)
    exchange(start("(7),(8),(9)") + fetch("p", 3) + drain + drain + sync,
             parsed, bound, row(b"7"), row(b"8"), row(b"9"), suspended, zero, zero, idle)
    rows += [[str(i), None] for i in range(7, 10)]
    visible(rows)

    duplicate = (b"E", [b"C23505", b"ngifts_pkey", b"spublic", b"tgifts"])
    # A failed Simple Query leaves a row-producing descriptor in the failed block.
    failed = (b"Z", b"E")
    exchange(run("BEGIN") + sync, parsed, bound, wire["NO_DATA"], complete("BEGIN"), active)
    exchange(send(b"Q", wire["string"]("INSERT INTO gifts VALUES (10),(1) RETURNING *")), duplicate, failed)
    exchange(describe(b"P", "") + sync, (b"E", [b"C25P02"]), failed)
    exchange(run("ROLLBACK") + sync, parsed, bound, wire["NO_DATA"], complete("ROLLBACK"), idle)
    visible(rows)
    # A late duplicate produces no prefix, and also aborts an earlier flushed batch.
    exchange(start("(10),(11)") + one + flush, parsed, bound, row(b"10"), suspended)
    exchange(close(b"P", "p") + start("(12),(1)") + one + run("DELETE FROM gifts") + sync,
             closed, parsed, bound, duplicate, idle)
    visible(rows)
    exchange(start("(10),(11)", formats=[2]) + one + sync, parsed, bound, (b"E", [b"C22023"]), idle)
    visible(rows)
    bad = "INSERT INTO gifts VALUES (10,'猫') RETURNING k, missing"
    exchange(parse("", bad) + sync, (b"E", [b"C42703", f"P{bad.index('missing') + 1}".encode()]), idle)
    wide = "INSERT INTO gifts VALUES (10) RETURNING " + ",".join(["k"] * 1665)
    exchange(parse("", wide) + bind("p", "") + drain + sync, parsed, bound, (b"E", [b"C54011"]), idle)
    # The bound INSERT plan does not acquire an active SELECT reader. Local
    # DDL succeeds but invalidates the row to be inserted at Execute.
    exchange(run("BEGIN") + start("(10)", "*") + sync, parsed, bound, wire["NO_DATA"], complete("BEGIN"),
             parsed, bound, active)
    exchange(run("ALTER TABLE gifts ADD extra text") + portal + drain + sync,
             parsed, bound, wire["NO_DATA"], complete("ALTER TABLE"), frames["columns"](oid),
             (b"E", [b"C42804"]), (b"Z", b"E"))
    exchange(run("ROLLBACK") + sync, parsed, bound, wire["NO_DATA"], complete("ROLLBACK"), idle)
    visible(rows)
    query = "INSERT INTO gifts VALUES (10,'retry') RETURNING *"
    exchange(send(b"Q", wire["string"](query)), frames["columns"](oid), row(b"10", b"retry"),
             complete("INSERT 0 1"), idle)
    visible(rows + [["10", "retry"]])
    rows.append(["10", "retry"])

    # A descriptor too wide for Describe is still a valid Parse and Bind.
    # Sync commits the earlier write even though the new statement cannot run.
    prefix = "INSERT INTO gifts VALUES(12) RETURNING "
    almost = prefix + ",".join(["k"] * 32767)
    exchange(parse("", almost) + bind("p", "") + drain + sync, parsed, bound, (b"E", [b"C54011"]), idle)
    huge = prefix + ",".join(["*"] * 16384)
    exchange(run("INSERT INTO gifts VALUES(11)") + parse("huge", huge) + sync,
             parsed, bound, wire["NO_DATA"], complete("INSERT 0 1"), parsed, idle)
    rows.append(["11", None])
    visible(rows)
    oversized = (b"E", [b"CXX000"])
    exchange(describe(b"S", "huge") + sync, wire["parameters"](), oversized, idle)
    exchange(bind("p", "huge", outputs=[1, 0]) + sync, (b"E", [b"C08P01"]), idle)
    exchange(bind("p", "huge", outputs=[1]) + portal + sync, bound, oversized, idle)
    exchange(bind("p", "huge", outputs=[0] * 32768) + drain + sync, bound, oversized, idle)
    exchange(send(b"Q", wire["string"](huge)), oversized, idle)
    missing = huge + ",missing"
    exchange(parse("", missing) + sync, (b"E", [b"C42703", f"P{missing.index('missing') + 1}".encode()]), idle)
    visible(rows)

    # Each statement starts at row zero even after a SELECT or another INSERT.
    desc = wire["description"](column("k", 20, 8, table=oid, number=1))
    inserted = complete("INSERT 0 1")
    batch = ("INSERT INTO gifts VALUES(12) RETURNING k; INSERT INTO gifts VALUES(13) RETURNING k;"
             "SELECT * FROM gifts WHERE k=12; INSERT INTO gifts VALUES(14) RETURNING k")
    exchange(send(b"Q", wire["string"](batch)), desc, row(b"12"), inserted, desc, row(b"13"), inserted,
             frames["columns"](oid), row(b"12", None), complete("SELECT 1"), desc, row(b"14"), inserted, idle)
    visible(rows + [[str(i), None] for i in (12, 13, 14)])


def wide_returning(exchange, run, observer):
    parse, bind, describe, send = (wire[k] for k in ("parse", "bind", "describe", "message"))
    parsed, bound, complete = wire["PARSED"], wire["BOUND"], wire["complete"]
    sync, idle, active = send(b"S"), (b"Z", b"I"), (b"Z", b"T")
    execute(observer, "CREATE TABLE draft(k bigint PRIMARY KEY)", {"tag": "CREATE TABLE"})
    exchange(send(b"Q", wire["string"]("BEGIN; ALTER TABLE draft ADD COLUMN a text")),
             complete("BEGIN"), complete("ALTER TABLE"), active)
    sql = "INSERT INTO draft VALUES(42) RETURNING " + ",".join(["*"] * 16384)
    exchange(parse("wide", sql) + sync, parsed, active)
    exchange(send(b"Q", wire["string"]("ROLLBACK")), complete("ROLLBACK"), idle)
    execute(observer, "ALTER TABLE draft ADD COLUMN b bigint", {"tag": "ALTER TABLE"})
    stale = (b"E", [b"C0A000"])
    # Bind alone must abort the unit. An Execute could hide a missed check.
    exchange(run("INSERT INTO draft VALUES(9)") + bind("p", "wide") + sync,
             parsed, bound, wire["NO_DATA"], complete("INSERT 0 1"), stale, idle)
    execute(observer, "SELECT * FROM draft", dict(tag="SELECT 0", fields=[["k", 20, -1], ["b", 20, -1]], rows=[]))
    exchange(describe(b"S", "wide") + sync, wire["parameters"](), stale, idle)
    exchange(bind("p", "wide") + sync, stale, idle)

    execute(observer, "INSERT INTO draft VALUES(1)", {"tag": "INSERT 0 1"})
    for values, error in [
        ("(1)", [b"C23505", b"ndraft_pkey", b"spublic", b"tdraft"]),
        ("(1),(2)", [b"C23505", b"ndraft_pkey", b"spublic", b"tdraft"]),
        ("(NULL)", [b"C23502", b"ck", b"spublic", b"tdraft"]),
        ("(2),(1)", [b"C54011"]),
    ]:
        sql = f"INSERT INTO draft VALUES{values} RETURNING " + ",".join(["k"] * 1665)
        exchange(parse("", sql) + bind("p", "") + wire["execute"]("p") + sync,
                 parsed, bound, (b"E", error), idle)
        exchange(send(b"Q", wire["string"](sql)), (b"E", error), idle)
    execute(observer, "SELECT * FROM draft", dict(tag="SELECT 1", fields=[["k", 20, -1], ["b", 20, -1]],
                                                 rows=[["1", None]]))


def named_fetch(exchange, observer):
    parse, bind, describe, fetch, close = (wire[k] for k in ("parse", "bind", "describe", "execute", "close"))
    parsed, bound, suspended, closed = (wire[k] for k in ("PARSED", "BOUND", "SUSPENDED", "CLOSED"))
    message, row, complete, column = (wire[k] for k in ("message", "row", "complete", "column"))
    sync, flush = message(b"S"), message(b"H")
    idle, active, failed = ((b"Z", code) for code in (b"I", b"T", b"E"))
    sql = "SELECT * FROM pages ORDER BY k"
    execute(observer, "CREATE TABLE pages(k bigint PRIMARY KEY, v text)", {"tag": "CREATE TABLE"})
    execute(observer, "INSERT INTO pages VALUES(5,'x'),(2,'y'),(1,'x'),(4,'y'),(3,'x')", {"tag": "INSERT 0 5"})
    oid = execute(observer, sql, dict(tag="SELECT 5", fields=FIELDS,
                  rows=[["1", "x"], ["2", "y"], ["3", "x"], ["4", "y"], ["5", "x"]])).ftable(0)
    mixed = wire["description"](column("k", 20, 8, fmt=1, table=oid, number=1),
                                column("v", 25, -1, table=oid, number=2))
    text = frames["columns"](oid)
    a, b = "page", "other"
    left, right = fetch(a, 1), fetch(b, 1)
    exchange(message(b"Q", wire["string"]("BEGIN")), complete("BEGIN"), active)
    exchange(parse(a, "SELECT * FROM pages WHERE v=$1 ORDER BY k")
             + bind(a, a, [b"x"], inputs=[1], outputs=[1, 0]) + flush, parsed, bound)
    execute(observer, "UPDATE pages SET v='y' WHERE k=3", {"tag": "UPDATE 1"})
    exchange(bind(b, a, [b"y"]) + sync, bound, active)
    execute(observer, "DELETE FROM pages WHERE k=4", {"tag": "DELETE 1"})
    exchange(left + right + flush, row(pack("!q", 1), b"x"), suspended, row(b"2", b"y"), suspended)
    # Both suspended plans keep their own version of row 3 after source replacement.
    exchange(close(b"S", a) + parse(a, sql) + bind("", a) + fetch("", 2) + sync,
             closed, parsed, bound, row(b"1", b"x"), row(b"2", b"y"), suspended, active)
    exchange(describe(b"P", b) + describe(b"P", a) + right + left + sync, text, mixed,
             row(b"3", b"y"), suspended, row(pack("!q", 3), b"x"), suspended, active)
    # Replace only the first portal. Neither remaining position may move.
    exchange(close(b"P", a) + bind(a, a) + describe(b"P", a) + left + right + flush,
             closed, bound, text, row(b"1", b"x"), suspended, row(b"4", b"y"), suspended)
    exchange(fetch("") + fetch(b) + sync,
             row(b"3", b"y"), row(b"5", b"x"), complete("SELECT 2"), complete("SELECT 0"), active)
    exchange(bind(a, a) + left + close(b"S", a) + sync, (b"E", [b"C42P03"]), failed)
    exchange(left + sync, (b"E", [b"C25P02"]), failed)
    exchange(message(b"Q", wire["string"]("ROLLBACK")), complete("ROLLBACK"), idle)
    exchange(left + sync, (b"E", [b"C34000"]), idle)
    exchange(bind(a, a) + left + fetch(a) + sync, bound, row(b"1", b"x"), suspended,
             row(b"2", b"y"), row(b"3", b"y"), row(b"5", b"x"), complete("SELECT 3"), idle)


def named_clients(conn, observer):
    name = "取得".encode()
    sql = b"SELECT * FROM cycles WHERE k=$1"
    check("prepare", conn.prepare(name, sql).status, pq.ExecStatus.COMMAND_OK)
    check("duplicate statement", local["response"](conn.prepare(name, b"DELETE FROM cycles")), {"error": "42P05"})
    check("other session", local["response"](observer.exec_prepared(name, [b"1"])), {"error": "26000"})
    for key, value in [(1, None), (2, "")]:
        result = conn.exec_prepared(name, [str(key).encode()])
        check("exec_prepared", local["response"](result),
              dict(tag="SELECT 1", fields=FIELDS, rows=[[str(key), value]]))
    check("bad input", local["response"](conn.exec_prepared(name, [b"x"])), {"error": "22P02"})
    result = conn.exec_prepared(name, [pack("!q", 2)], [1], 1)
    check("binary retry", (result.status, result.get_value(0, 0), result.get_value(0, 1)),
          (pq.ExecStatus.TUPLES_OK, pack("!q", 2), b""))
    check("close", conn.close_prepared(name).status, pq.ExecStatus.COMMAND_OK)
    check("prepared state", conn.transaction_status, pq.TransactionStatus.IDLE)


def protocol_names(exchange, sql, text, mixed):
    parse, bind, describe, fetch, close = (wire[k] for k in ("parse", "bind", "describe", "execute", "close"))
    parsed, bound, closed = wire["PARSED"], wire["BOUND"], wire["CLOSED"]
    sync, idle = wire["message"](b"S"), (b"Z", b"I")
    prefix = "n" * 62
    # 猫 and 献 share E7 at byte 63. 日 starts with E6.
    for name, alias, other in [(prefix + "x", prefix + "xy", prefix + "y"),
                               (prefix + "猫", prefix + "献", prefix + "日")]:
        exchange(parse(name, sql) + sync, parsed, idle)
        exchange(parse(alias, sql) + sync, (b"E", [b"C42P05"]), idle)
        exchange(bind(other, other, [b"1"]) + sync, (b"E", [b"C26000"]), idle)
        first = bind(name, alias, [b"1"], outputs=[1, 0])
        exchange(first + bind(alias, name, [b"2"]) + sync, bound, (b"E", [b"C42P03"]), idle)
        exchange(first + fetch(other) + sync, bound, (b"E", [b"C34000"]), idle)
        exchange(describe(b"S", alias) + first + describe(b"P", alias) + close(b"S", alias)
                 + fetch(alias) + close(b"P", alias) + fetch(name) + sync,
                 wire["parameters"](20), text, bound, mixed, closed, wire["row"](pack("!q", 1), b"a"),
                 wire["complete"]("SELECT 1"), closed, (b"E", [b"C34000"]), idle)
        exchange(describe(b"S", name) + sync, (b"E", [b"C26000"]), idle)


def portal_ddl(exchange, run, observer):
    parse, bind, fetch, close = (wire[k] for k in ("parse", "bind", "execute", "close"))
    parsed, bound, closed = wire["PARSED"], wire["BOUND"], wire["CLOSED"]
    message, complete, row = wire["message"], wire["complete"], wire["row"]
    sync, suspended = message(b"S"), wire["SUSPENDED"]
    idle, active, failed = ((b"Z", code) for code in (b"I", b"T", b"E"))
    first, second = row(b"1", None), row(b"2", b"")

    def query(sql):
        return message(b"Q", wire["string"](sql))

    execute(observer, "CREATE TABLE indexed_portal(k bigint)", {"tag": "CREATE TABLE"})
    index = "CREATE INDEX held_ix ON indexed_portal(k)"
    exchange(parse("scan", "SELECT * FROM indexed_portal") + sync, parsed, idle)
    for phase in ("bound", "drained", "closed"):
        exchange(query("BEGIN"), complete("BEGIN"), active)
        exchange(bind("held", "scan") + sync, bound, active)
        if phase == "closed":
            exchange(close(b"P", "held") + sync, closed, active)
            exchange(query(index), complete("CREATE INDEX"), active)
            exchange(query("COMMIT"), complete("COMMIT"), idle)
            execute(observer, "DROP INDEX held_ix", {"tag": "DROP INDEX"})
            continue
        if phase == "drained":
            exchange(fetch("held") + sync, complete("SELECT 0"), active)
            exchange(run(index) + sync, parsed, bound, wire["NO_DATA"], (b"E", [b"C55006"]), failed)
        else:
            exchange(query(index), (b"E", [b"C55006"]), failed)
        exchange(query("COMMIT"), complete("ROLLBACK"), idle)

    for phase in ("parsed", "bound", "paused", "exact", "drained", "closed"):
        table = "held_" + phase
        sql = f"SELECT * FROM {table} ORDER BY k"
        alter = f"ALTER TABLE {table} ADD COLUMN w text"
        execute(observer, f"CREATE TABLE {table}(k bigint PRIMARY KEY, v text)", {"tag": "CREATE TABLE"})
        execute(observer, f"INSERT INTO {table} VALUES(1,NULL),(2,'')", {"tag": "INSERT 0 2"})
        exchange(query("BEGIN"), complete("BEGIN"), active)
        exchange(parse(table, sql) + sync, parsed, active)
        if phase == "parsed":
            # An open portal on a different table must not prevent this ALTER.
            exchange(parse("", SELECT) + bind("other", "") + sync, parsed, bound, active)
        else:
            exchange(bind("held", table) + close(b"S", table) + sync, bound, closed, active)
        if phase in ("paused", "closed"):
            exchange(fetch("held", 1) + sync, first, suspended, active)
        if phase == "closed":
            exchange(close(b"P", "held") + sync, closed, active)
        if phase == "exact":
            exchange(fetch("held", 2) + sync, first, second, suspended, active)
        if phase == "drained":
            exchange(fetch("held") + sync, first, second, complete("SELECT 2"), active)
        if phase in ("parsed", "closed"):
            exchange(query(alter), complete("ALTER TABLE"), active)
            exchange(query("COMMIT"), complete("COMMIT"), idle)
            execute(observer, sql, dict(tag="SELECT 2", fields=FIELDS + [["w", 25, -1]],
                                        rows=[["1", None, None], ["2", "", None]]))
        else:
            if phase == "bound":
                exchange(run(alter) + sync, parsed, bound, wire["NO_DATA"], (b"E", [b"C55006"]), failed)
            else:
                exchange(query(alter), (b"E", [b"C55006"]), failed)
            exchange(query("COMMIT"), complete("ROLLBACK"), idle)
            execute(observer, sql, dict(tag="SELECT 2", fields=FIELDS, rows=BASE))


def bound_plans(exchange, run, observer, reference):
    parse, bind, fetch, close = (wire[k] for k in ("parse", "bind", "execute", "close"))
    parsed, bound, closed = wire["PARSED"], wire["BOUND"], wire["CLOSED"]
    message, complete, row = wire["message"], wire["complete"], wire["row"]
    sync, suspended = message(b"S"), wire["SUSPENDED"]
    idle, active, failed = ((b"Z", code) for code in (b"I", b"T", b"E"))
    busy = b"E", [b"C55006"]

    def query(sql):
        return message(b"Q", wire["string"](sql))

    def begin(sql, portal="held", values=()):
        exchange(query("BEGIN"), complete("BEGIN"), active)
        exchange(parse("", sql) + bind(portal, "", values) + close(b"S", "") + sync, parsed, bound, closed, active)

    def rollback():
        exchange(query("ROLLBACK"), complete("ROLLBACK"), idle)

    def uses_index(sql):
        if reference:
            plan = observer.exec_(("EXPLAIN " + sql).encode())
            lines = [plan.get_value(i, 0) for i in range(plan.ntuples)]
            check(sql, any(b"Index Scan" in line and b"plan_ix" in line for line in lines), True)

    execute(observer, "CREATE TABLE planned(k bigint, v text)", {"tag": "CREATE TABLE"})
    execute(observer, "CREATE INDEX plan_ix ON planned(k)", {"tag": "CREATE INDEX"})
    execute(observer, "CREATE INDEX other_ix ON planned(v)", {"tag": "CREATE INDEX"})
    execute(observer, "INSERT INTO planned VALUES(1,'a'),(1,'b')", {"tag": "INSERT 0 2"})
    sql = "SELECT * FROM planned WHERE k=1 ORDER BY v"
    drop = "DROP INDEX plan_ix"
    original = dict(tag="SELECT 2", fields=FIELDS, rows=[["1", "a"], ["1", "b"]])
    first, second = row(b"1", b"a"), row(b"1", b"b")
    uses_index(sql)
    for phase in ("bound", "paused", "exact", "drained"):
        begin(sql)
        if phase == "paused":
            exchange(fetch("held", 1) + sync, first, suspended, active)
        if phase == "exact":
            exchange(fetch("held", 2) + sync, first, second, suspended, active)
        if phase == "drained":
            exchange(fetch("held") + sync, first, second, complete("SELECT 2"), active)
        exchange(query("DROP INDEX other_ix"), complete("DROP INDEX"), active)
        if phase in ("bound", "exact"):
            exchange(run(drop) + sync, parsed, bound, wire["NO_DATA"], busy, failed)
        else:
            exchange(query(drop), busy, failed)
        exchange(query("COMMIT"), complete("ROLLBACK"), idle)
        execute(observer, sql, original)

    begin(sql)
    exchange(fetch("held", 1) + close(b"P", "held") + sync, first, suspended, closed, active)
    exchange(query(drop), complete("DROP INDEX"), active)
    rollback()
    begin(sql, "")
    exchange(fetch("", 1) + sync, first, suspended, active)
    exchange(query(drop), complete("DROP INDEX"), active)
    exchange(fetch("") + sync, (b"E", [b"C34000"]), failed)
    rollback()
    alter = "ALTER TABLE planned ADD w text"
    create = "CREATE INDEX added_ix ON planned(k)"
    uses_index("SELECT * FROM planned WHERE k=77")
    for ddl in (drop, create, alter):
        begin("SELECT * FROM planned WHERE k=$1", values=[b"77"])
        exchange(fetch("held") + sync, complete("SELECT 0"), active)
        exchange(query(ddl), busy, failed)
        rollback()

    # A numeric outside bigint range cannot match, but PG's cast still
    # scans the table without consulting the bigint index.
    begin("SELECT * FROM planned WHERE k=9223372036854775808")
    exchange(query(drop), complete("DROP INDEX"), active)
    exchange(fetch("held") + sync, complete("SELECT 0"), active)
    exchange(query(alter), busy, failed)
    rollback()

    ordered = "SELECT * FROM planned ORDER BY k"
    uses_index(ordered)
    begin(ordered)
    exchange(query(drop), busy, failed)
    rollback()
    begin(ordered)
    exchange(query("DROP INDEX other_ix"), complete("DROP INDEX"), active)
    exchange(close(b"P", "held") + sync, closed, active)
    exchange(query(drop), complete("DROP INDEX"), active)
    rollback()
    begin("SELECT * FROM planned")
    exchange(query(drop), complete("DROP INDEX"), active)
    rollback()

    commands = [("UPDATE planned SET v='z'", "UPDATE 2"), ("DELETE FROM planned", "DELETE 2")]
    for command, tag in commands:
        predicate = command + " WHERE k=1"
        uses_index(predicate)
        for ddl in (alter, "DROP INDEX other_ix"):
            begin(predicate)
            exchange(query(ddl), complete("ALTER TABLE" if ddl == alter else "DROP INDEX"), active)
            exchange(fetch("held") + sync, complete(tag), active)
            rollback()
        for suffix, expected in [("", tag), (" WHERE k=NULL", tag.split()[0] + " 0")]:
            begin(command + suffix)
            exchange(query(drop), complete("DROP INDEX"), active)
            exchange(fetch("held") + sync, complete(expected), active)
            rollback()
        begin(predicate)
        exchange(query(drop), complete("DROP INDEX"), active)
        exchange(fetch("held") + run("COMMIT") + sync, (b"E", [b"CXX000"]), failed)
        exchange(query("COMMIT"), complete("ROLLBACK"), idle)
        execute(observer, sql, original)

    begin("DELETE FROM planned WHERE k=$1", values=[b"1"])
    exchange(query(drop), complete("DROP INDEX"), active)
    exchange(query("CREATE INDEX plan_ix ON planned(k)"), complete("CREATE INDEX"), active)
    exchange(fetch("held") + sync, (b"E", [b"CXX000"]), failed)
    exchange(query("COMMIT"), complete("ROLLBACK"), idle)
    execute(observer, sql, original)

    # Building an index can update planner statistics even across ROLLBACK.
    # Run these controls after the cases that require a specific PG scan.
    for operand, values in [("NULL", []), ("$1", [None])]:
        begin("SELECT * FROM planned WHERE k=" + operand, values=values)
        exchange(query(drop), complete("DROP INDEX"), active)
        exchange(query(create), complete("CREATE INDEX"), active)
        exchange(query(alter), complete("ALTER TABLE"), active)
        exchange(fetch("held") + sync, complete("SELECT 0"), active)
        rollback()
    execute(observer, sql, original)
    execute(observer, drop, {"tag": "DROP INDEX"})
    execute(observer, "DROP INDEX other_ix", {"tag": "DROP INDEX"})

    # Keep the unanalysed index statistics independent of the DDL above.
    execute(observer, "CREATE TABLE reuse(k bigint, v text)", {"tag": "CREATE TABLE"})
    execute(observer, "CREATE INDEX reuse_ix ON reuse(k)", {"tag": "CREATE INDEX"})
    execute(observer, "INSERT INTO reuse VALUES(1)", {"tag": "INSERT 0 1"})
    for nulls, generic in [(0, True), (1, True), (2, False), (5, False)]:
        exchange(query("BEGIN"), complete("BEGIN"), active)
        exchange(parse("repeat", "SELECT * FROM reuse WHERE k=$1") + sync, parsed, active)
        for i in range(5):
            value = None if i < nulls else b"1"
            result = [complete("SELECT 0")] if value is None else [row(b"1", None), complete("SELECT 1")]
            exchange(bind("", "repeat", [value]) + fetch("") + sync, bound, *result, active)
        exchange(bind("held", "repeat", [None]) + close(b"S", "repeat") + sync, bound, closed, active)
        ddl = "ALTER TABLE reuse ADD w text" if nulls == 0 else "DROP INDEX reuse_ix"
        if generic:
            if nulls:
                exchange(fetch("held") + sync, complete("SELECT 0"), active)
            exchange(query(ddl), busy, failed)
        else:
            exchange(query(ddl), complete("DROP INDEX"), active)
            exchange(query("ALTER TABLE reuse ADD w text"), complete("ALTER TABLE"), active)
            exchange(fetch("held") + sync, complete("SELECT 0"), active)
        rollback()

    # A fresh Parse under the same name has no cost history.
    exchange(query("BEGIN"), complete("BEGIN"), active)
    exchange(parse("repeat", "SELECT * FROM reuse WHERE k=$1") + bind("held", "repeat", [None]) + sync,
             parsed, bound, active)
    exchange(query("ALTER TABLE reuse ADD w text"), complete("ALTER TABLE"), active)
    rollback()

    insert = "INSERT INTO planned VALUES(2)"
    for statement in (insert, "INSERT INTO planned VALUES(2,'x'),(3,'y')"):
        begin(statement)
        exchange(query(alter), complete("ALTER TABLE"), active)
        exchange(fetch("held") + run("COMMIT") + sync, (b"E", [b"C42804"]), failed)
        exchange(query("COMMIT"), complete("ROLLBACK"), idle)
        execute(observer, "SELECT * FROM planned ORDER BY v", original)

    exchange(query("BEGIN"), complete("BEGIN"), active)
    exchange(parse("append", insert) + bind("before", "append") + fetch("before") + sync,
             parsed, bound, complete("INSERT 0 1"), active)
    exchange(run(alter) + sync, parsed, bound, wire["NO_DATA"], complete("ALTER TABLE"), active)
    exchange(bind("after", "append") + fetch("after") + sync, bound, complete("INSERT 0 1"), active)
    exchange(query("COMMIT"), complete("COMMIT"), idle)
    execute(observer, "SELECT * FROM planned WHERE k=2",
            dict(tag="SELECT 2", fields=FIELDS + [["w", 25, -1]], rows=[["2", None, None]] * 2))


def named_portals(exchange, observer, sock):
    parse, bind, describe, fetch, close = (wire[k] for k in ("parse", "bind", "describe", "execute", "close"))
    parsed, bound, closed = wire["PARSED"], wire["BOUND"], wire["CLOSED"]
    message, row, complete, column = (wire[k] for k in ("message", "row", "complete", "column"))
    sync, flush = message(b"S"), message(b"H")
    idle, active, failed = ((b"Z", code) for code in (b"I", b"T", b"E"))
    missing, absent = (b"E", [b"C34000"]), (b"E", [b"C26000"])
    one = complete("SELECT 1")
    sql = "SELECT * FROM bindings WHERE k=$1"
    execute(observer, "CREATE TABLE bindings(k bigint PRIMARY KEY, v text)", {"tag": "CREATE TABLE"})
    execute(observer, "INSERT INTO bindings VALUES(1,'a'),(2,'b')", {"tag": "INSERT 0 2"})
    oid = execute(observer, "SELECT * FROM bindings ORDER BY k",
                  dict(tag="SELECT 2", fields=FIELDS, rows=[["1", "a"], ["2", "b"]])).ftable(0)
    if not oid:
        raise AssertionError("missing bindings origin")
    text = frames["columns"](oid)
    mixed = wire["description"](column("k", 20, 8, fmt=1, table=oid, number=1),
                                column("v", 25, -1, table=oid, number=2))
    protocol_names(exchange, sql, text, mixed)
    a, b = "取得", "B"
    first = bind(a, a, [b"1"], outputs=[1, 0])
    second = bind(b, a, [pack("!q", 2)], inputs=[1])
    statement = describe(b"S", a)
    drop = close(b"S", a)
    begin = message(b"Q", wire["string"]("BEGIN"))
    exchange(parse(a, sql) + statement + parse(b, "INSERT INTO bindings VALUES($1,$2)") + sync,
             parsed, wire["parameters"](20), text, parsed, idle)
    for name, error in [("missing", absent), (a, (b"E", [b"C08P01"]))]:
        for malformed in (bind(a, name, [b"1"], inputs=[0, 0]),
                          message(b"B", wire["string"](a) + wire["string"](name))):
            exchange(malformed + fetch(a) + sync, error, idle)
    exchange(first + fetch(a) + sync, bound, row(pack("!q", 1), b"a"), one, idle)
    exchange(parse(a, "DELETE FROM bindings") + drop + sync, (b"E", [b"C42P05"]), idle)
    # Flush an acknowledgement before the blocked Bind. A native executor
    # test also requires the wait state, independent of network timing.
    execute(observer, "BEGIN", {"tag": "BEGIN"}, "INTRANS")
    execute(observer, "ALTER TABLE bindings ADD COLUMN delayed text", {"tag": "ALTER TABLE"}, "INTRANS")
    exchange(close(b"P", "absent") + flush, closed)
    exchange(first + fetch(a) + sync)
    check("Bind blocked behind DDL", select.select([sock], [], [], 0.1)[0], [])
    execute(observer, "ROLLBACK", {"tag": "ROLLBACK"})
    exchange(b"", bound, row(pack("!q", 1), b"a"), one, idle)
    exchange(begin, complete("BEGIN"), active)
    exchange(first + flush, bound)
    execute(observer, "UPDATE bindings SET v='new'", {"tag": "UPDATE 2"})
    exchange(second + bind("", a, [b"1"]) + statement + sync,
             bound, bound, wire["parameters"](20), text, active)
    execute(observer, "DELETE FROM bindings", {"tag": "DELETE 2"})
    # Source close and reuse must leave all three existing plans untouched.
    exchange(drop + drop + parse(a, "DELETE FROM bindings") + describe(b"P", b) + describe(b"P", a)
             + fetch(b) + fetch("") + fetch(a) + fetch(a) + sync,
             closed, closed, parsed, text, mixed, row(b"2", b"new"), one, row(b"1", b"new"), one,
             row(pack("!q", 1), b"a"), one, complete("SELECT 0"), active)
    release = close(b"P", a)
    exchange(release + release + bind(a, b, [b"3", b"local"]) + fetch(a) + sync,
             closed, closed, bound, complete("INSERT 0 1"), active)
    exchange(bind(b, a) + drop + sync, (b"E", [b"C42P03"]), failed)
    exchange(fetch(b) + sync, (b"E", [b"C25P02"]), failed)
    exchange(message(b"Q", wire["string"]("ROLLBACK")), complete("ROLLBACK"), idle)
    exchange(fetch(b) + sync, missing, idle)
    exchange(statement + drop + sync, wire["parameters"](), wire["NO_DATA"], closed, idle)
    exchange(statement + sync, absent, idle)
    exchange(first + sync, absent, idle)

    # A private write after Bind is absent from the earlier view only.
    exchange(begin, complete("BEGIN"), active)
    exchange(parse(a, sql) + bind("old", a, [b"3"]) + bind("write", b, [b"3", b"x"]) + fetch("write")
             + bind("new", a, [b"3"]) + sync, parsed, bound, bound, complete("INSERT 0 1"), bound, active)
    exchange(message(b"Q", wire["string"]("INSERT INTO bindings VALUES(4,'y')")), complete("INSERT 0 1"), active)
    exchange(fetch("new") + fetch("old") + sync, row(b"3", b"x"), one, complete("SELECT 0"), active)
    exchange(parse("end", "COMMIT") + bind("end", "end") + fetch("end") + sync,
             parsed, bound, complete("COMMIT"), idle)
    exchange(describe(b"P", "new") + sync, missing, idle)
    exchange(bind("new", a, [b"3"]) + fetch("new") + sync, bound, row(b"3", b"x"), one, idle)
    exchange(fetch("new") + sync, missing, idle)
    execute(observer, "SELECT * FROM bindings ORDER BY k",
            dict(tag="SELECT 2", fields=FIELDS, rows=[["3", "x"], ["4", "y"]]))

    # Even a completed portal still occupies its name until Close or transaction end.
    exchange(first + fetch(a) + first + drop + sync, bound, complete("SELECT 0"), (b"E", [b"C42P03"]), idle)
    execute(observer, "ALTER TABLE bindings ADD COLUMN w text", {"tag": "ALTER TABLE"})
    stale = b"E", [b"C0A000"]
    exchange(first + sync, stale, idle)
    exchange(statement + sync, wire["parameters"](20), stale, idle)
    exchange(drop + parse(a, sql) + bind(a, a, [b"4"]) + fetch(a) + sync,
             closed, parsed, bound, row(b"4", b"y", None), one, idle)


def transcript(conn, observer, oid, reference):
    server = "PostgreSQL 18.7" if reference else "Blood"
    # Split Describe / Execute / Sync with Flush. Reading the next response
    # also detects a premature ReadyForQuery or duplicate RowDescription.
    parse, bind, describe, execute_portal = (wire[k] for k in ("parse", "bind", "describe", "execute"))
    send, complete, row = wire["message"], wire["complete"], wire["row"]
    parsed, bound, no_data = wire["PARSED"], wire["BOUND"], wire["NO_DATA"]
    flush, sync, idle = send(b"H"), send(b"S"), (b"Z", b"I")

    def portal(sql):
        return parse("", sql) + bind("", "") + describe(b"P", "")

    def run(sql):
        return portal(sql) + execute_portal("")

    with socket.socket(fileno=os.dup(conn.socket)) as sock, sock.makefile("rb") as reader:
        sock.settimeout(5)

        def exchange(request, *expected):
            sock.sendall(request)
            for frame in expected:
                check(request, frames["receive"](reader), frame)

        exchange(portal(SELECT) + flush, parsed, bound, frames["columns"](oid))
        exchange(execute_portal("") + sync, row(b"1", None), row(b"2", b""), complete("SELECT 2"), idle)
        reject_mutations(exchange, observer, server)
        simple_ddl(exchange, observer)
        mixed_named(exchange, observer, oid)
        insert = run("INSERT INTO cycles VALUES(3,'猫')")
        exchange(insert + flush, parsed, bound, no_data, complete("INSERT 0 1"))
        readback(observer, BASE)
        # A premature ReadyForQuery must not satisfy the next Sync.
        exchange(describe(b"P", "") + flush, no_data)
        exchange(sync, idle)
        published = BASE + [["3", "猫"]]
        readback(observer, published)

        # A successful Execute in a failing implicit unit must also roll back.
        duplicate = (b"E", [b"C23505", b"ncycles_pkey", b"spublic", b"tcycles"])
        exchange(run("DELETE FROM cycles WHERE k=2") + insert + run("DELETE FROM cycles") + sync,
                 parsed, bound, no_data, complete("DELETE 1"), parsed, bound, no_data, duplicate, idle)
        readback(observer, published)
        exchange(parse("", "DELETE FROM cycles; DELETE FROM cycles") + run("DELETE FROM cycles") + sync,
                 (b"E", [b"C42601"]), idle)
        exchange(parse("", SELECT) + bind("", "", values=[b"x"]) + execute_portal("") + sync,
                 parsed, (b"E", [b"C08P01"]), idle)
        exchange(run("BEGIN") + sync, parsed, bound, no_data, complete("BEGIN"), (b"Z", b"T"))
        exchange(insert + run("ROLLBACK") + sync, parsed, bound, no_data, duplicate, (b"Z", b"E"))
        exchange(run(SELECT) + sync, (b"E", [b"C25P02"]), (b"Z", b"E"))
        exchange(run("ROLLBACK") + sync, parsed, bound, no_data, complete("ROLLBACK"), idle)
        exchange(run(SELECT) + sync, parsed, bound, frames["columns"](oid),
                 row(b"1", None), row(b"2", b""), row(b"3", "猫".encode()), complete("SELECT 3"), idle)
        catalog_cycles(exchange, run, observer)
        parse_analysis(exchange, run, observer)
        bind_casts(exchange, run, observer)
        rebound = rebind(exchange, observer)
        result_formats(exchange, run, observer)
        vals = input_parameters(exchange, run, observer)
        check("distinct relation origins", len({oid, rebound, vals}), 3)
        check("nonzero parameter relation", bool(vals), True)
        failed_portal(exchange, run, observer)
        mixed_boundaries(exchange, observer, oid, reference)
        mixed_settings(exchange, run, observer)
        projection(exchange, observer)
        metadata_rebind(exchange, observer)
        fetch_portal(exchange, run, observer)
        insert_returning(exchange, run, observer)
        wide_returning(exchange, run, observer)
        print(f"{server}: INSERT RETURNING batches, Close and rollback matched.")
        named_fetch(exchange, observer)
        named_portals(exchange, observer, sock)
        portal_ddl(exchange, run, observer)
        bound_plans(exchange, run, observer, reference)
        print(f"{server}: named portals, mixed fetches and DDL matched.")
        portal_lifetime(exchange, observer)
        exchange(bind("left", "取得", [b"3"]) + bind("right", "取得", [b"4"]) + sync,
                 bound, bound, (b"Z", b"T"))
        conn.finish()
        check("after Terminate", reader.read(1), b"")


def check_committed(conn, rows):
    execute(conn, "SELECT * FROM fin ORDER BY k", dict(tag=f"SELECT {len(rows)}", fields=FIELDS[:1], rows=rows))


def half_close(dsn, observer):
    execute(observer, "CREATE TABLE fin(k bigint PRIMARY KEY)", {"tag": "CREATE TABLE"})
    flush, sync = wire["message"](b"H"), wire["message"](b"S")
    idle = (b"Z", b"I")
    bad = wire["parse"]("", "SELECT * FROM nowhere")
    name = "fin"
    batches = (wire["parse"](name, SELECT) + wire["bind"](name, name, outputs=[1])
               + wire["execute"](name, 1) + flush + wire["execute"](name) + sync)
    row = wire["row"]
    committed = []
    for key, (prefix, tail, responses, publish) in enumerate([
        (b"", sync, [idle], True),
        (b"", flush + sync, [idle], True),
        (flush, flush * 2 + wire["close"](b"P", "") + sync, [wire["CLOSED"], idle], True),
        (b"", flush + bad + sync, [(b"E", [b"C42P01", b"P15"]), idle], False),
        (b"", flush, [], False),
        (b"", flush + sync[:-1], [], False),
        (b"", flush + bad[:-1], [], False),
        (b"", flush + sync + sync[:-1], [idle], True),
        (b"", batches, [wire["PARSED"], wire["BOUND"], row(pack("!q", 1), None), wire["SUSPENDED"],
                        row(pack("!q", 2), b""), row(pack("!q", 3), "猫".encode()),
                        wire["complete"]("SELECT 2"), idle], True),
    ], 1):
        insert = (wire["parse"]("", f"INSERT INTO fin VALUES({key})")
                  + wire["bind"]("", "") + wire["execute"](""))
        with (
            closing(psycopg.connect(dsn, autocommit=True)) as conn,
            socket.socket(fileno=os.dup(conn.pgconn.socket)) as sock,
            sock.makefile("rb") as reader,
        ):
            sock.settimeout(5)
            sock.sendall(prefix + insert + tail)
            sock.shutdown(socket.SHUT_WR)
            expected = [wire["PARSED"], wire["BOUND"], wire["complete"]("INSERT 0 1"), *responses]
            for frame in expected:
                check(("half-close", key), frames["receive"](reader) if reader.peek(1) else None, frame)
            check(("EOF", key), reader.read(1), b"")
        if publish:
            committed.append([str(key)])
        check_committed(observer, committed)
    return committed


def scenario(dsn, reference):
    check("libpq", pq.version(), 180007)
    with closing(psycopg.connect(dsn, autocommit=True)) as other:
        observer = other.pgconn
        if reference:
            check("PostgreSQL", observer.server_version, 180007)
        execute(observer, "CREATE TABLE cycles(k bigint PRIMARY KEY, v text)", {"tag": "CREATE TABLE"})
        readback(observer, [])
        execute(observer, "INSERT INTO cycles VALUES(1,NULL),(2,'old'),(4,'gone')", {"tag": "INSERT 0 3"})
        execute(observer, "UPDATE cycles SET v='' WHERE k=2", {"tag": "UPDATE 1"})
        execute(observer, "DELETE FROM cycles WHERE k=4", {"tag": "DELETE 1"})
        execute(observer, "DELETE FROM cycles; SELECT * FROM cycles", {"error": "42601"})
        execute(observer, "SELCT 1", {"error": "42601", "statement_position": "1"})
        execute(observer, " -- empty", {"empty": True})
        oid = readback(observer, BASE)
        conn = pq.PGconn.connect(dsn.encode())
        try:
            check("connection", conn.status, pq.ConnStatus.OK)
            check("protocol", conn.full_protocol_version, 30000)
            named_clients(conn, observer)
            transcript(conn, observer, oid, reference)
        finally:
            conn.finish()
        readback(observer, BASE + [["3", "猫"]])
        execute(observer, "SELECT * FROM views ORDER BY k", dict(tag="SELECT 2", fields=FIELDS, rows=BASE))
        # A snapshot read can still see both rows while the DELETE holds their locks.
        observer.send_query(b"UPDATE views SET v='released'")
        local["completion"](other, [{"tag": "UPDATE 2"}], "IDLE")
        execute(observer, "SELECT * FROM views ORDER BY k",
                dict(tag="SELECT 2", fields=FIELDS, rows=[["1", "released"], ["2", "released"]]))
        return half_close(dsn, observer)


if __name__ == "__main__":
    dsn = local["client"]["local_dsn"]
    if len(sys.argv) == 1:
        scenario(dsn(os.environ["ZDB_REFERENCE_SOCKET"], 5432, dbname="extended_cycles"), True)
        print("PostgreSQL 18.7: unnamed extended cycles matched.")
    else:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local["configure"](root)
            data = root / "data"
            data.mkdir(mode=0o700)
            port = local["free_port"]()
            with local["running"](sys.argv[1], data, port):
                committed = scenario(dsn(local["HOST"], port), False)
            with local["running"](sys.argv[1], data, port) as (_, conn):
                check_committed(conn.pgconn, committed)
            print("Blood: unnamed extended cycles matched.")
            print("Known difference after implicit Execute: Blood rejects Simple Query with 0A000 and I before Sync, then I. "
                  "PostgreSQL 18.7 reports T, I and XX000 at the next Parse.")
