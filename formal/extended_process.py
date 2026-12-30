"""Named and unnamed protocol 3.0 exchanges on one connection, with a separate libpq observer.

The transcript steps share session and database state. For example, parse_analysis
creates and populates t before bind_casts, and portal_lifetime leaves a DELETE
open for the observer to check after Terminate.
"""
import os
import select
import socket
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from struct import pack

import psycopg
from psycopg import pq

from harness import local, wire
from harness.extended import FIELDS, SELECT, check, execute, readback
from harness.sql import completion, expect_raises, local_dsn, response
from harness.wire import (ACTIVE, BOUND, CLOSED, FAILED, IDLE, NO_DATA, PARSED, SUSPENDED,
                          bind, close, column, complete, describe, execute as fetch, message, parse, row)

SYNC, FLUSH = message(b"S"), message(b"H")
ACK = PARSED, BOUND, NO_DATA
INSERTED = *ACK, complete("INSERT 0 1")
BASE = [["1", None], ["2", ""]]


def unnamed_portal(sql):
    return parse("", sql) + bind("", "") + describe(b"P", "")


def run(sql):
    return unnamed_portal(sql) + fetch("")


def completed(tag):
    return *ACK, complete(tag)


def sql_error(code, position=None):
    fields = [f"C{code}".encode()]
    if position is not None:
        fields.append(f"P{position}".encode())
    return b"E", fields


def selected_rows(rows):
    return dict(tag=f"SELECT {len(rows)}", fields=FIELDS, rows=rows)


def check_t(observer, count):
    execute(observer, "SELECT * FROM t ORDER BY k", selected_rows([[str(i), None] for i in range(1, count + 1)]))


def parse_analysis(session, observer):
    execute(observer, "CREATE TABLE t(k bigint PRIMARY KEY, v text)", {"tag": "CREATE TABLE"})
    session.sync(run("INSERT INTO t VALUES(1,NULL)"), *INSERTED)
    check_t(observer, 1)
    # No Bind or Execute for the invalid statement. Its analysis alone
    # aborts the preceding Execute, preserving the earlier successful Sync.
    bad = parse("", "SELECT * FROM t ORDER BY bad")
    session.sync(run("INSERT INTO t VALUES(2,NULL)") + bad, *INSERTED, sql_error("42703", 26))
    check_t(observer, 1)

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
        session.sync(parse("", sql), sql_error(code, pos))

    # An omitted trailing column is legal. Row constraints and casts from
    # numeric constants (unlike unknown strings) do not run during Parse.
    for sql in ["INSERT INTO t VALUES(2)", "INSERT INTO t VALUES(NULL)", "INSERT INTO t VALUES(1)",
                "INSERT INTO t VALUES(9223372036854775808)", "UPDATE t SET k=9223372036854775808"]:
        session.sync(parse("", sql), PARSED)
    check_t(observer, 1)
    session.sync(run("BEGIN"), *completed("BEGIN"), status=b"T")
    session.sync(bad + run("ROLLBACK"), sql_error("42703", 26), status=b"E")
    session.sync(run("ROLLBACK"), *completed("ROLLBACK"))
    session.sync(run("INSERT INTO t VALUES(2,NULL)"), *INSERTED)
    check_t(observer, 2)


def bind_casts(session, observer):
    # parse_analysis committed keys 1 and 2. Do not Execute the failing
    # statement: a late cast error would publish key 3 at implicit Sync.
    bind = wire.bind("", "")
    overflow = sql_error("22003")
    bad = parse("", "INSERT INTO t VALUES(9223372036854775808)") + bind
    insert = run("INSERT INTO t VALUES(3)")

    session.sync(insert + bad, *INSERTED, PARSED, overflow)
    check_t(observer, 2)
    session.sync(wire.describe(b"S", "") + bind + wire.execute(""), wire.parameters(), NO_DATA, overflow)
    for sql in [
        "INSERT INTO t VALUES(-9223372036854775809)",
        "INSERT INTO t VALUES(3),(9223372036854775808)",
        "UPDATE t SET k=9223372036854775808 WHERE k=33",
    ]:
        session.sync(parse("", sql) + bind, PARSED, overflow)
    # Unknown strings fail at Parse with a position, even after a wide numeric.
    session.sync(parse("", "INSERT INTO t VALUES(9223372036854775808),('bad')") + bind, sql_error("22P02", 44))
    session.sync(run("DELETE FROM t WHERE k=9223372036854775808"), *completed("DELETE 0"))
    session.sync(run("INSERT INTO t VALUES(NULL)"), *ACK, (b"E", [b"C23502", b"ck", b"spublic", b"tt"]))
    session.sync(run("BEGIN"), *completed("BEGIN"), status=b"T")
    session.sync(insert + bad + run("ROLLBACK"), *INSERTED, PARSED, overflow, status=b"E")
    session.sync(run("ROLLBACK"), *completed("ROLLBACK"))
    check_t(observer, 2)
    session.sync(run("INSERT INTO t VALUES(3,9223372036854775808)"), *INSERTED)
    execute(observer, "SELECT * FROM t ORDER BY k",
            selected_rows([["1", None], ["2", None], ["3", "9223372036854775808"]]))


def rebind(session, observer):
    execute(observer, "CREATE TABLE rebound(k bigint PRIMARY KEY, v text)", {"tag": "CREATE TABLE"})
    execute(observer, "INSERT INTO rebound VALUES(1,NULL)", {"tag": "INSERT 0 1"})
    sql = "SELECT * FROM rebound"
    oid = execute(observer, sql, selected_rows([["1", None]])).ftable(0)
    if not oid:
        raise AssertionError("missing rebound origin")
    parse, bind = wire.parse("", sql), wire.bind("", "")
    statement, portal = (wire.describe(kind, "") for kind in (b"S", b"P"))
    run = wire.execute("")
    params = wire.parameters()
    columns = wire.columns(oid)
    result = columns, row(b"1", None), complete("SELECT 1")
    missing = sql_error("26000")
    stale = sql_error("0A000")

    session.sync(parse, PARSED)
    session.sync(bind + portal + run, BOUND, *result)
    session.sync(portal, sql_error("34000"))
    for outputs in ([0], [0, 0]):
        session.sync(parse + wire.bind("", "", outputs=outputs) + portal + run, PARSED, BOUND, *result)
    session.sync(wire.bind("", "", outputs=[0, 0, 0]) + run, sql_error("08P01"))
    session.sync(statement + bind + portal + run, params, columns, BOUND, *result)

    # An explicit Sync preserves the portal, even if a new Parse replaces its source.
    session.command("BEGIN", "BEGIN", status=b"T")
    session.sync(parse + statement + bind, PARSED, params, columns, BOUND, status=b"T")
    session.sync(wire.parse("", "DELETE FROM rebound") + statement + portal + run,
                 PARSED, params, NO_DATA, *result, status=b"T")
    session.sync(wire.bind("", "", outputs=[0, 0]) + portal, BOUND, NO_DATA, status=b"T")
    session.command("ROLLBACK", "ROLLBACK")
    session.sync(statement, missing)
    session.sync(parse + wire.parse("", "SELCT"), PARSED, sql_error("42601", 1))
    session.sync(bind, missing)

    session.sync(parse, PARSED)
    execute(observer, "CREATE INDEX rebound_index ON rebound(k)", {"tag": "CREATE INDEX"})
    session.sync(bind + portal + run, BOUND, *result)
    execute(observer, "ALTER TABLE rebound ADD COLUMN w text", {"tag": "ALTER TABLE"})
    session.sync(bind + portal + run, stale)
    session.sync(statement, params, stale)
    session.sync(bind, stale)
    current = wire.description(column("k", 20, 8, table=oid, number=1),
                                  column("v", 25, -1, table=oid, number=2),
                                  column("w", 25, -1, table=oid, number=3))
    session.sync(parse + bind + portal + run, PARSED, BOUND, current, row(b"1", None, None), complete("SELECT 1"))
    return oid


def input_parameters(session, observer):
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

    oid = execute(observer, query, selected_rows(rows)).ftable(0)
    execute(observer, by_key, selected_rows(rows[:1]), values=[pack("!q", -(2**63))], formats=[1])
    execute(observer, by_text, selected_rows(rows[1:2]), values=[b""], formats=[1])
    execute(observer, by_text, selected_rows(rows[2:3]), values=[literal.encode()], types=[25])
    for sql in [by_text, by_key]:
        execute(observer, sql, selected_rows([]), values=[None])
    execute(observer, by_key, {"error": "22P02"}, values=[b"bad"])
    execute(observer, by_key, selected_rows(rows[1:2]), values=[b"+01"])
    execute(observer, "UPDATE vals SET v='same' WHERE k=$1", {"tag": "UPDATE 0"}, values=[b"0"])
    execute(observer, "DELETE FROM vals WHERE v=$1", {"tag": "DELETE 0"}, values=[None])

    def parse(sql, *oids):
        return message(b"P", b"\0" + wire.string(sql) + wire.vector("I", oids))

    def bind(values, *inputs, outputs=()):
        return wire.bind("", "", values, inputs, outputs)

    params = wire.parameters
    statement, fetch = wire.describe(b"S", ""), wire.execute("")
    columns = wire.columns(oid)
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
        session.sync(parse(sql, *types) + statement, (b"E", error))
        session.sync(statement, sql_error("26000"))

    # An empty Parse preserves even an unresolved OID. No expression
    # needs a type until Bind attempts to decode the supplied parameter.
    prior = run("INSERT INTO vals VALUES(9)")
    session.sync(prior + parse("", 0) + statement, *INSERTED, PARSED, params(0), NO_DATA)
    execute(observer, by_key, selected_rows([["9", None]]), values=[b"9"])
    session.sync(bind([]), sql_error("08P01"))
    for value in (None, b"1"):
        session.sync(bind([value]) + fetch, sql_error("XX000"))
    execute(observer, "DELETE FROM vals WHERE k=9", {"tag": "DELETE 1"})
    session.sync(prior + parse("", 23, 26) + statement, *INSERTED, PARSED, params(23, 26), NO_DATA)
    execute(observer, by_key, selected_rows([["9", None]]), values=[b"9"])
    for values, formats in [([b"-2147483648", b"4294967295"], ()), ([bytes(4), bytes(4)], (1,))]:
        session.sync(bind(values, *formats) + fetch, BOUND, (b"I", b""))
    for values, fmt, error in [
        ([b"2147483648", None], 0, b"C22003"),
        ([None, b"4294967296"], 0, b"C22003"),
        ([bytes(3), None], 1, b"C08P01"),
        ([None, bytes(5)], 1, b"C22P03"),
    ]:
        session.sync(bind(values, fmt) + fetch, (b"E", [error]))
    execute(observer, "DELETE FROM vals WHERE k=9", {"tag": "DELETE 1"})
    session.sync(prior + parse("BEGIN", 0) + statement, *INSERTED, sql_error("42P18"))
    execute(observer, query, selected_rows(rows))

    # All operands in one row are transformed before assignment. The
    # following row already knows the first row's inferred parameter type.
    execute(observer, "BEGIN", {"tag": "BEGIN"}, "INTRANS")
    execute(observer, "INSERT INTO vals VALUES($1,NULL),(9,$1)", {"tag": "INSERT 0 2"},
            "INTRANS", values=[b"+08"])
    execute(observer, by_text, selected_rows([["9", "8"]]), "INTRANS", values=[b"8"])
    execute(observer, "ROLLBACK", {"tag": "ROLLBACK"})

    session.sync(parse(insert, 0, 25) + statement, PARSED, params(20, 25), NO_DATA)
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
        session.sync(bind(values, *formats) + fetch, (b"E", [error]))
    session.sync(statement, params(20, 25), NO_DATA)
    write = bind([pack("!q", 7), b"private"], 1) + fetch
    bad = bind([b"bad", b""])
    session.sync(write + bad + run("DELETE FROM vals"), BOUND, complete("INSERT 0 1"), sql_error("22P02"))
    execute(observer, query, selected_rows(rows))
    session.sync(run("BEGIN"), *completed("BEGIN"), status=b"T")
    session.sync(parse(insert) + write, PARSED, BOUND, complete("INSERT 0 1"), status=b"T")
    session.sync(bad + run("ROLLBACK"), sql_error("22P02"), status=b"E")
    session.sync(run("ROLLBACK"), *completed("ROLLBACK"))
    execute(observer, query, selected_rows(rows))

    # The same 08P01 can precede or follow replacement of the old portal.
    describe = wire.describe(b"P", "")
    refused, empty = sql_error("25P02"), (b"I", b"")
    truncated = message(b"B", pack("!HHHI", 0, 0, 1, 4) + b"1")
    for request, error, execution in [
        (bind([]), b"C08P01", refused),
        (bind([b"1"], 0, 1), b"C08P01", refused),
        (truncated, b"C08P01", empty),
        (bind([b"1"], 1), b"C08P01", empty),
        (bind([b"123456789"], 1), b"C22P03", empty),
        (bind([b"bad"]), b"C22P02", empty),
        (bind([b"1"], 2), b"C22023", empty),
    ]:
        session.sync(run("BEGIN"), *completed("BEGIN"), status=b"T")
        session.sync(parse("ROLLBACK") + bind([]), PARSED, BOUND, status=b"T")
        session.sync(parse(by_key) + request + run("ROLLBACK"), PARSED, (b"E", [error]), status=b"E")
        session.sync(describe + fetch, NO_DATA, execution, status=b"E")
        session.sync(run("INSERT INTO vals VALUES(10)"), refused, status=b"E")

        # In E a newly bound recovery command survives both checks. Even
        # an unused declared parameter prevents Bind before input conversion.
        session.sync(parse("ROLLBACK") + bind([]), PARSED, BOUND, status=b"E")
        session.sync(parse("ROLLBACK", 20) + bind([]), PARSED, sql_error("08P01"), status=b"E")
        for value in (b"bad", b"1"):
            session.sync(bind([value]), refused, status=b"E")
        session.sync(fetch, complete("ROLLBACK"))
    execute(observer, query, selected_rows(rows))

    session.sync(parse(by_key) + statement, PARSED, params(20), columns)
    session.sync(bind([b"42"]) + fetch, BOUND, row(b"42", literal.encode()), one)
    session.sync(bind([pack("!q", 1)], 1, outputs=(1,)) + fetch, BOUND, row(pack("!q", 1), b""), one)
    session.sync(run("BEGIN"), *completed("BEGIN"), status=b"T")
    session.sync(parse(by_text) + bind([literal.encode()]), PARSED, BOUND, status=b"T")
    session.sync(parse(by_key, 20) + statement + fetch,
                 PARSED, params(20), columns, row(b"42", literal.encode()), one, status=b"T")
    session.sync(bind([b"1"]) + fetch, BOUND, row(b"1", b""), one, status=b"T")
    session.sync(parse(by_key, 25) + fetch, sql_error("42883", 27), status=b"E")
    session.sync(statement, sql_error("26000"), status=b"E")
    session.sync(run("ROLLBACK"), *completed("ROLLBACK"))
    session.sync(parse(insert) + bind([b"7", b"retry"]) + fetch, PARSED, BOUND, complete("INSERT 0 1"))
    execute(observer, query, selected_rows(rows[:2] + [["7", "retry"]] + rows[2:]))
    return oid


def failed_portal(session, observer):
    bind = wire.bind("", "")
    describe, fetch = wire.describe(b"P", ""), wire.execute("")
    refused, empty = sql_error("25P02"), (b"I", b"")
    syntax = parse("", "SELCT")
    syntax_error = sql_error("42601", 1)
    overflow = parse("", "INSERT INTO rescue VALUES(9223372036854775808)") + wire.bind("", "", outputs=[1])
    select = parse("", "SELECT * FROM rescue ORDER BY k")
    insert = run("INSERT INTO rescue VALUES(2)")
    execute(observer, "CREATE TABLE rescue(k bigint PRIMARY KEY, v text)", {"tag": "CREATE TABLE"})
    execute(observer, "INSERT INTO rescue VALUES(1)", {"tag": "INSERT 0 1"})

    # Simple Query discards the statement first. A missing relation
    # precedes portal replacement, a row constraint follows it.
    missing = sql_error("42P01", 15)
    duplicate = (b"E", [b"C23505", b"nrescue_pkey", b"spublic", b"trescue"])
    for source, sql, error, metadata in [
        (parse("", "ROLLBACK"), "SELECT * FROM missing", missing, NO_DATA),
        (select, "SELECT * FROM missing", missing, refused),
        (select, "INSERT INTO rescue VALUES(1)", duplicate, NO_DATA),
    ]:
        session.command("BEGIN", "BEGIN", status=b"T")
        session.sync(source + bind, PARSED, BOUND, status=b"T")
        session.exchange(wire.query(sql), error, FAILED)
        session.sync(describe, metadata, status=b"E")
        session.sync(fetch, refused, status=b"E")
        session.sync(run("ROLLBACK"), *completed("ROLLBACK"))

    # The failure can precede portal replacement, leave an empty portal,
    # or follow installation of a row descriptor. Check each frame separately.
    for old, request, replies, metadata, execution in [
        ("ROLLBACK", overflow, [PARSED, sql_error("22003")], NO_DATA, empty),
        ("COMMIT", overflow, [PARSED, sql_error("22003")], NO_DATA, empty),
        ("ROLLBACK", select + wire.bind("", "", outputs=[1, 0, 1]),
         [PARSED, sql_error("08P01")], refused, refused),
        ("ROLLBACK", syntax, [syntax_error], NO_DATA, refused),
        ("COMMIT", wire.close(b"S", "") + bind, [CLOSED, sql_error("26000")], NO_DATA, refused),
        ("ROLLBACK", select + wire.bind("", "", outputs=[2]) + fetch,
         [PARSED, BOUND, sql_error("22023")], refused, refused),
        ("ROLLBACK", parse("", "INSERT INTO rescue VALUES(NULL)") + bind + fetch,
         [PARSED, BOUND, (b"E", [b"C23502", b"ck", b"spublic", b"trescue"])], NO_DATA, refused),
    ]:
        session.command("BEGIN", "BEGIN", status=b"T")
        session.sync(parse("", old) + bind, PARSED, BOUND, status=b"T")
        session.sync(request + run("ROLLBACK"), *replies, status=b"E")
        session.sync(describe, metadata, status=b"E")
        session.sync(fetch, execution, status=b"E")
        session.sync(insert, refused, status=b"E")
        execute(observer, "SELECT * FROM rescue ORDER BY k", selected_rows(BASE[:1]))

        # A new recovery portal survives both Sync and a further Parse error in E.
        session.sync(parse("", "ROLLBACK"), PARSED, status=b"E")
        session.sync(fetch, execution, status=b"E")
        session.sync(bind, BOUND, status=b"E")
        session.sync(syntax, syntax_error, status=b"E")
        session.sync(parse("", "") + bind, PARSED, refused, status=b"E")
        session.exchange(wire.query("INSERT INTO rescue VALUES(2)"), refused, FAILED)
        session.sync(describe + fetch, NO_DATA, complete("ROLLBACK"))
        session.sync(fetch, sql_error("34000"))

    session.sync(insert, *INSERTED)
    execute(observer, "SELECT * FROM rescue ORDER BY k",
            selected_rows([["1", None], ["2", None]]))


def portal_lifetime(session, observer):
    sql = "SELECT * FROM views ORDER BY k"
    execute(observer, "CREATE TABLE views(k bigint PRIMARY KEY, v text)", {"tag": "CREATE TABLE"})
    execute(observer, "INSERT INTO views VALUES(1,NULL)", {"tag": "INSERT 0 1"})
    oid = execute(observer, sql, selected_rows(BASE[:1])).ftable(0)
    columns = wire.columns(oid)
    parse, bind = wire.parse("", sql), wire.bind("", "")
    describe, fetch = wire.describe(b"P", ""), wire.execute("")
    close = wire.close(b"P", "")
    first, second, third = row(b"1", None), row(b"2", b""), row(b"3", b"x")
    missing = sql_error("34000")
    empty = b"I", b""

    query = wire.query

    # Describe after Execute must not turn COMMIT into a silent rollback.
    session.command("BEGIN", "BEGIN", status=b"T")
    insert = wire.parse("", "INSERT INTO views VALUES(2,'')") + bind + fetch
    session.sync(insert, PARSED, BOUND, complete("INSERT 0 1"), status=b"T")
    session.sync(parse + bind, PARSED, BOUND, status=b"T")
    session.sync(fetch, first, second, complete("SELECT 2"), status=b"T")
    session.sync(describe, columns, status=b"T")
    session.sync(fetch + describe + fetch, complete("SELECT 0"), columns, complete("SELECT 0"), status=b"T")
    session.command("COMMIT", "COMMIT")
    execute(observer, sql, selected_rows(BASE))
    session.sync(describe, missing)

    # Replace a still-bound reader. Parse and Describe statement may look
    # at newer catalog versions but cannot advance or refresh that reader.
    session.command("BEGIN", "BEGIN", status=b"T")
    session.sync(parse, PARSED, status=b"T")
    execute(observer, "INSERT INTO views VALUES(3,'x')", {"tag": "INSERT 0 1"})
    session.sync(bind, BOUND, status=b"T")
    execute(observer, "UPDATE views SET v='new' WHERE k=3", {"tag": "UPDATE 1"})
    session.sync(wire.describe(b"S", "") + describe + describe + fetch,
                 wire.parameters(), columns, columns, columns, first, second, third, complete("SELECT 3"), status=b"T")
    session.sync(bind, BOUND, status=b"T")
    execute(observer, "DELETE FROM views WHERE k=3", {"tag": "DELETE 1"})
    session.flush(bind, BOUND)
    execute(observer, "INSERT INTO views VALUES(4,NULL)", {"tag": "INSERT 0 1"})
    session.sync(wire.close(b"S", "") + fetch, CLOSED, first, second, complete("SELECT 2"), status=b"T")
    session.sync(parse + bind + close + close + bind, PARSED, BOUND, CLOSED, CLOSED, BOUND, status=b"T")
    session.exchange(query(""), empty, ACTIVE)
    session.sync(fetch, first, second, row(b"4", None), complete("SELECT 3"), status=b"T")
    session.command("ROLLBACK", "ROLLBACK")
    session.sync(fetch, missing)

    # An implicit unit also starts the SELECT at Bind, even without Sync.
    session.flush(parse + bind, PARSED, BOUND)
    execute(observer, "DELETE FROM views WHERE k=4", {"tag": "DELETE 1"})
    session.sync(fetch + fetch, first, second, row(b"4", None), complete("SELECT 3"), complete("SELECT 0"))
    session.sync(bind + close + fetch, BOUND, CLOSED, missing)
    session.sync(wire.parse("", "") + bind + fetch + fetch, PARSED, BOUND, empty, empty)

    session.command("BEGIN", "BEGIN", status=b"T")
    session.sync(wire.parse("", "DELETE FROM views") + bind + fetch + describe,
                 PARSED, BOUND, complete("DELETE 2"), NO_DATA, status=b"T")
    session.sync(fetch, sql_error("55000"), status=b"E")
    session.sync(describe, NO_DATA, status=b"E")
    session.command("ROLLBACK", "ROLLBACK")
    session.command("BEGIN", "BEGIN", status=b"T")
    session.sync(parse + bind, PARSED, BOUND, status=b"T")
    session.sync(wire.parse("", "SELCT") + fetch, sql_error("42601", 1), status=b"E")
    session.sync(describe, sql_error("25P02"), status=b"E")
    session.command("ROLLBACK", "ROLLBACK")

    # Leave both a staged deletion and an unexecuted SELECT for Terminate.
    session.command("BEGIN", "BEGIN", status=b"T")
    session.command("DELETE FROM views", "DELETE 2", status=b"T")
    session.sync(parse + bind, PARSED, BOUND, status=b"T")


def result_formats(session, observer):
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

    statement, portal = (wire.describe(kind, "") for kind in (b"S", b"P"))
    params = wire.parameters()
    fetch = wire.execute("")

    def bind(*codes):
        return wire.bind("", "", outputs=codes)

    def columns(k, v):
        return wire.description(column("k", 20, 8, fmt=k, table=oid, number=1),
                                   column("v", 25, -1, fmt=v, table=oid, number=2))

    def result(rows):
        return [row(*pair) for pair in rows] + [complete("SELECT 4")]

    session.sync(parse("", sql) + bind(1) + statement + portal + fetch,
                 PARSED, BOUND, params, columns(0, 0), columns(1, 1), *result(binary))
    session.sync(bind(1, 0, 1) + fetch, sql_error("08P01"))
    session.sync(bind(0, 1) + portal + fetch, BOUND, columns(0, 1), *result(text))
    session.sync(bind(1) + fetch, BOUND, *result(binary))
    session.sync(bind(1) + bind() + portal + fetch, BOUND, BOUND, columns(0, 0), *result(text))

    # Empty Simple Query has its own ReadyForQuery before Sync. It drops
    # the statement without releasing the reader or changing its formats.
    session.command("BEGIN", "BEGIN", status=b"T")
    session.flush(parse("", sql) + bind(1, 0), PARSED, BOUND)
    session.exchange(wire.query(""), (b"I", b""), ACTIVE)
    session.exchange(SYNC, ACTIVE)
    session.sync(portal + fetch, columns(1, 0), *result(binary), status=b"T")
    session.sync(statement, sql_error("26000"), status=b"E")
    session.sync(run("ROLLBACK"), *completed("ROLLBACK"))

    # A new statement with a different result width cannot change the bound formats.
    session.sync(run("BEGIN"), *completed("BEGIN"), status=b"T")
    session.sync(parse("", sql) + bind(1, 0), PARSED, BOUND, status=b"T")
    session.sync(parse("", ids) + portal + fetch, PARSED, columns(1, 0), *result(binary), status=b"T")
    session.sync(bind(1) + portal + fetch, BOUND, wire.description(column("x", 26, fmt=1)),
                 row(pack("!I", oid)), complete("SELECT 1"), status=b"T")
    session.exchange(wire.query(sql), columns(0, 0), *result(text), ACTIVE)
    session.sync(run("ROLLBACK"), *completed("ROLLBACK"))

    # PostgreSQL checks the code only while starting the first DataRow.
    session.sync(parse("", "SELECT * FROM nums WHERE k=7") + bind(2) + portal + fetch,
                 PARSED, BOUND, columns(2, 2), complete("SELECT 0"))
    insert = parse("", "INSERT INTO nums VALUES(7,'private')") + bind(2, 1) + portal + fetch
    invalid = parse("", sql) + bind(1, 256) + portal + fetch
    failure = PARSED, BOUND, columns(1, 256), sql_error("22023")
    session.sync(insert + invalid + run("ROLLBACK"), *ACK, complete("INSERT 0 1"), *failure)
    execute(observer, sql, expected)
    session.sync(run("BEGIN"), *completed("BEGIN"), status=b"T")
    session.sync(invalid + run("ROLLBACK"), *failure, status=b"E")
    session.sync(run("ROLLBACK"), *completed("ROLLBACK"))
    session.sync(run(sql), PARSED, BOUND, columns(0, 0), *result(text))


def mixed_boundaries(session, observer, oid, reference):
    query = wire.query

    def without_describe(sql):
        return wire.parse("", sql) + wire.bind("", "") + wire.execute("")

    insert = "INSERT INTO cycles VALUES(4)"
    inserted = PARSED, BOUND, complete("INSERT 0 1")
    lookup = "SELECT * FROM cycles WHERE k=4"
    absent = selected_rows([])
    selected = wire.columns(oid), complete("SELECT 0")
    session.flush(wire.close(b"P", ""), CLOSED)
    session.exchange(query(lookup), *selected, IDLE)
    session.exchange(SYNC, IDLE)

    def remove_insert():
        session.sync(without_describe("DELETE FROM cycles WHERE k=4"), PARSED, BOUND, complete("DELETE 1"))
        execute(observer, lookup, absent)

    def publish_before_sync():
        session.command(insert, "INSERT 0 1")
        # The Simple Query must publish before the client even sends Sync.
        execute(observer, lookup, selected_rows([["4", None]]))
        session.exchange(SYNC, IDLE)
        remove_insert()

    # Analysis can acquire locks and bind a snapshot without executing SQL.
    bind = wire.bind("", "")
    for prefix, expected in [
        (parse("", lookup), [PARSED]),
        (parse("", lookup) + bind, [PARSED, BOUND]),
        (parse("", insert) + bind, [PARSED, BOUND]),
    ]:
        session.flush(prefix, *expected)
        publish_before_sync()
        session.flush(prefix, *expected)
        session.exchange(query("SELECT * FROM nowhere"), sql_error("42P01", 15), IDLE)
        session.exchange(SYNC, IDLE)

    session.flush(parse("", lookup) + bind, PARSED, BOUND)
    session.exchange(query(""), (b"I", b""), IDLE)
    session.sync(wire.execute(""), sql_error("34000"))

    # A Simple Query ends the implicit portal but preserves the named plan.
    name = "before_execute"
    statement = parse(name, "SELECT * FROM cycles WHERE k=$1")
    for prefix, expected in [
        (statement, [PARSED]),
        (statement + wire.bind(name, name, [b"1"]), [PARSED, BOUND]),
    ]:
        session.flush(prefix, *expected)
        session.command(insert, "INSERT 0 1")
        execute(observer, lookup, selected_rows([["4", None]]))
        session.sync(wire.execute(name), sql_error("34000"))
        session.sync(wire.bind(name, name, [b"4"], outputs=[1, 0]) + wire.execute(name)
                     + wire.close(b"S", name),
                     BOUND, row(pack("!q", 4), None), complete("SELECT 1"), CLOSED)
        remove_insert()

    for end, abort in [("COMMIT", False), ("ROLLBACK", False), ("COMMIT", True)]:
        session.command("BEGIN", "BEGIN", status=b"T")
        if abort:
            session.exchange(query("SELECT * FROM nowhere"), sql_error("42P01", 15), FAILED)
        session.flush(without_describe(end), PARSED, BOUND, complete("ROLLBACK" if abort else end))
        publish_before_sync()

    for sql, expected in [(lookup, selected), ("", [(b"I", b"")])]:
        session.command("BEGIN", "BEGIN", status=b"T")
        session.flush(without_describe("ROLLBACK"), PARSED, BOUND, complete("ROLLBACK"))
        session.sync(query(sql), *expected, IDLE)

    # A rejected Query body never reaches SQL processing. It ends the implicit
    # unit but preserves the unnamed statement, even before the next Sync.
    for prefix, expected in [
        (parse("", insert), [PARSED]),
        (without_describe(insert), inserted),
    ]:
        for body, code in [(b"\xff\0", b"C22021"), (b"SELECT\0x", b"C08P01")]:
            session.flush(prefix, *expected)
            session.exchange(message(b"Q", body), (b"E", [code]), IDLE)
            session.flush(wire.describe(b"S", ""), wire.parameters(), NO_DATA)
            session.exchange(SYNC, IDLE)
            execute(observer, lookup, absent)
            session.sync(without_describe(lookup), PARSED, BOUND, complete("SELECT 0"))

    # A complete Sync ends discard even when the body itself is invalid.
    bad_sync = message(b"S", b"x")
    invalid = sql_error("08P01")
    # An Execute must contain one terminated portal name and exactly one
    # int32 row limit. A malformed frame aborts even an earlier implicit write.
    for body in (b"", b"p", bytes(4), bytes(6), b"p" + bytes(4), b"p" + bytes(6)):
        session.sync(without_describe(insert) + message(b"E", body) + without_describe(insert), *inserted, invalid)
        execute(observer, lookup, absent)
    session.exchange(bad_sync + bad_sync, invalid, IDLE, invalid, IDLE)
    session.flush(without_describe(insert), *inserted)
    session.exchange(bad_sync, invalid, IDLE)
    execute(observer, lookup, absent)
    session.sync(bind, BOUND)
    session.command("BEGIN", "BEGIN", status=b"T")
    session.flush(without_describe(insert), *inserted)
    session.exchange(bad_sync, invalid, FAILED)
    session.flush(bind, sql_error("25P02"))
    session.exchange(without_describe("ROLLBACK") + bad_sync, invalid, FAILED)
    session.sync(without_describe("ROLLBACK"), PARSED, BOUND, complete("ROLLBACK"))
    execute(observer, lookup, absent)

    # Keep the same named plan through both kinds of rollback.
    survivor = "survivor"
    session.sync(parse(survivor, "SELECT * FROM cycles WHERE k=$1"), PARSED)
    reuse = wire.bind(survivor, survivor, [b"1"]) + wire.execute(survivor)
    original = BOUND, row(b"1", None), complete("SELECT 1")
    session.exchange(without_describe(insert) + bad_sync, *inserted, invalid, IDLE)
    execute(observer, lookup, absent)
    session.sync(reuse, *original)

    # Probe Bind first in a separate cycle. PostgreSQL's next Parse has
    # its own failure mode, checked independently below.
    session.flush(without_describe(insert), *inserted)
    switch = query("INSERT INTO cycles VALUES(5)")
    rejected = sql_error("0A000")
    if reference:
        session.sync(switch, complete("INSERT 0 1"), ACTIVE)
    else:
        session.sync(switch, rejected, IDLE)
    session.sync(bind, sql_error("26000"))
    execute(observer, lookup, absent)
    execute(observer, "SELECT * FROM cycles WHERE k=5", absent)

    session.sync(reuse + wire.close(b"S", survivor), *original, CLOSED)

    if not reference:
        session.flush(without_describe(insert), *inserted)
        session.exchange(switch, rejected, IDLE)
        session.exchange(query(lookup), *selected, IDLE)
        execute(observer, lookup, absent)
        execute(observer, "SELECT * FROM cycles WHERE k=5", absent)
        session.exchange(SYNC, IDLE)

    # An implicit Execute needs Sync even after replacing its portal.
    for prefix, expected in [
        (without_describe(insert), inserted),
        (without_describe(lookup), [PARSED, BOUND, complete("SELECT 0")]),
        (without_describe(insert) + parse("", lookup) + bind, [*inserted, PARSED, BOUND]),
    ]:
        session.command("BEGIN", "BEGIN", status=b"T")
        session.flush(without_describe("COMMIT"), PARSED, BOUND, complete("COMMIT"))
        session.flush(prefix, *expected)
        execute(observer, lookup, absent)
        if reference:
            # PostgreSQL 18.7 leaves the transaction in STARTED and fails the next Parse.
            session.exchange(switch, complete("INSERT 0 1"), ACTIVE)
            session.exchange(SYNC, IDLE)
            execute(observer, lookup, absent)
            execute(observer, "SELECT * FROM cycles WHERE k=5", absent)
            session.sync(without_describe(insert), sql_error("XX000"))
        else:
            session.exchange(switch, rejected, IDLE)
            session.exchange(SYNC, IDLE)
        execute(observer, "SELECT * FROM cycles WHERE k=5", absent)
        execute(observer, lookup, absent)
        session.sync(without_describe(lookup), PARSED, BOUND, complete("SELECT 0"))


def mixed_settings(session, observer):
    status = wire.status

    def simple(sql, *expected):
        session.exchange(wire.query(sql), *expected)

    simple("BEGIN", complete("BEGIN"), ACTIVE)
    session.flush(run("INSERT INTO cycles VALUES(4)"), *INSERTED)
    simple("SET application_name='label'", complete("SET"), status("label"), ACTIVE)
    lookup = "SELECT * FROM cycles WHERE k=4"
    execute(observer, lookup, dict(tag="SELECT 0", fields=FIELDS, rows=[]))
    session.exchange(SYNC, ACTIVE)
    execute(observer, lookup, dict(tag="SELECT 0", fields=FIELDS, rows=[]))
    simple("COMMIT", complete("COMMIT"), IDLE)
    execute(observer, lookup, selected_rows([["4", None]]))
    execute(observer, "DELETE FROM cycles WHERE k=4", {"tag": "DELETE 1"})

    simple("SET application_name='before'", complete("SET"), status("before"), IDLE)
    simple("BEGIN; SET application_name='temp'", complete("BEGIN"), complete("SET"), status("temp"), ACTIVE)
    session.flush(run("BEGIN"), *ACK, wire.NESTED, complete("BEGIN"))
    session.exchange(SYNC, ACTIVE)
    # Flush the rollback completion. The next command's responses must still
    # precede the restored name, which is reported only at Sync.
    session.flush(run("ROLLBACK"), *completed("ROLLBACK"))
    session.sync(run("COMMIT"), *ACK, wire.NO_TX, complete("COMMIT"), status("before"))
    session.sync(run("ROLLBACK"), *ACK, wire.NO_TX, complete("ROLLBACK"))
    simple("BEGIN; SET application_name='kept'", complete("BEGIN"), complete("SET"), status("kept"), ACTIVE)
    session.sync(run("COMMIT"), *completed("COMMIT"))

    for request, responses in [
        (parse("", "SELECT * FROM nowhere"), [sql_error("42P01", 15)]),
        (parse("", "BEGIN") + wire.bind("", "", values=[b"1"]), [PARSED, sql_error("08P01")]),
        (run("INSERT INTO cycles VALUES(1)"), [*ACK, (b"E", [b"C23505", b"ncycles_pkey", b"spublic", b"tcycles"])]),
    ]:
        simple("BEGIN; SET application_name='tx'", complete("BEGIN"), complete("SET"), status("tx"), ACTIVE)
        session.sync(request + run("ROLLBACK"), *responses, status("kept"), status=b"E")
        session.sync(run("BEGIN"), sql_error("25P02"), status=b"E")
        session.sync(run("COMMIT"), *completed("ROLLBACK"))
        simple("SET application_name='kept'", complete("SET"), IDLE)


def reject_mutations(session, observer, server):
    wrong = [["1", ""], ["2", ""]]
    result = selected_rows(BASE)
    error = expect_raises(AssertionError, readback, observer, wrong)
    check("wrong rows", error.args, ((SELECT, dict(result, rows=wrong), result),))

    request = (wire.parse("", SELECT) + wire.bind("", "") +
               wire.execute("") + SYNC)
    first, empty = row(b"1", None), row(b"1", b"")
    tail = row(b"2", b""), complete("SELECT 2"), IDLE
    session.exchange(request, PARSED, BOUND, first, *tail)
    # After the first mismatch, check every remaining frame through Sync.
    for expected, actual, wrong_frame, remaining in [
        ((PARSED, BOUND, empty, *tail), first, empty, tail),
        ((BOUND, PARSED, first, *tail), PARSED, BOUND, (BOUND, first, *tail)),
    ]:
        error = expect_raises(AssertionError, session.exchange, request, *expected)
        index = len(expected) - len(remaining)
        check("wrong frame", error.args, ((f"response {index}", actual, wrong_frame, request),))
        session.exchange(b"", *remaining)
    print(f"{server}: unnamed extended controls rejected wrong rows, DataRow and response order.")


def projection(session, observer):
    execute(observer, 'CREATE TABLE items(id bigint PRIMARY KEY, "Label" text)', {"tag": "CREATE TABLE"})
    execute(observer, "INSERT INTO items VALUES(2,'猫'),(1,NULL)", {"tag": "INSERT 0 2"})
    execute(observer, "CREATE INDEX by_id ON items(id)", {"tag": "CREATE INDEX"})
    result = execute(observer, "SELECT * FROM items ORDER BY id",
                     dict(tag="SELECT 2", fields=[["id", 20, -1], ["Label", 25, -1]], rows=[["1", None], ["2", "猫"]]))
    oid = result.ftable(0)
    if not oid:
        raise AssertionError("missing items origin")
    desc = wire.description
    key = column("id", 20, 8, table=oid, number=1)
    label = column("Label", 25, -1, table=oid, number=2)
    cat = "猫".encode()
    two = complete("SELECT 2")

    query = wire.query

    execute(observer, "CREATE TABLE projected(k bigint PRIMARY KEY)", {"tag": "CREATE TABLE"})
    execute(observer, "INSERT INTO projected VALUES(1)", {"tag": "INSERT 0 1"})
    origin = execute(observer, "SELECT k FROM projected",
                     dict(tag="SELECT 1", fields=[["k", 20, -1]], rows=[["1"]])).ftable(0)
    field = desc(column("k", 20, 8, table=origin, number=1))
    session.exchange(query("SELECT k FROM projected; INSERT INTO projected VALUES(2) RETURNING k"),
                     field, row(b"1"), complete("SELECT 1"), field, row(b"2"), complete("INSERT 0 1"), IDLE)

    session.exchange(query("SELECT id FROM items ORDER BY id"), desc(key), row(b"1"), row(b"2"), two, IDLE)
    session.exchange(query('SELECT "Label" FROM items ORDER BY id'), desc(label), row(None), row(cat), two, IDLE)
    session.exchange(query('SELECT "Label", *, ID FROM items ORDER BY id'), desc(label, key, label, key),
                     row(None, b"1", None, b"1"), row(cat, b"2", cat, b"2"), two, IDLE)
    session.exchange(query("SELECT FROM items ORDER BY id"), desc(), row(), row(), two, IDLE)
    session.exchange(query('SELECT "Label" FROM items WHERE id=3'), desc(label), complete("SELECT 0"), IDLE)

    statement, portal = (wire.describe(kind, "") for kind in (b"S", b"P"))
    for sql, code, pos in [
        ("SELECT /*猫*/ id,bad FROM items WHERE nope=1 ORDER BY lost", b"C42703", b"P17"),
        ("SELECT (label) FROM items", b"C42703", b"P9"),
        ("SELECT bad FROM nowhere", b"C42P01", b"P17"),
    ]:
        error = b"E", [code, pos]
        session.exchange(query(sql), error, IDLE)
        session.sync(parse("", sql) + statement, error)

    # ORDER BY adds a hidden entry only when the source is absent from the target list.
    wide = "SELECT " + "id," * 1663 + "id"
    session.sync(parse("", wide + " FROM items ORDER BY id"), PARSED)
    for suffix in [",id FROM items", ' FROM items ORDER BY "Label"']:
        session.sync(parse("", wide + suffix), sql_error("54011"))

    sql = 'SELECT "Label", id, id FROM items WHERE id=$1'
    fields = desc(label, key, key)
    session.sync(parse("", sql) + statement, PARSED, wire.parameters(20), fields)
    execute(observer, "ALTER TABLE items ADD extra bigint", {"tag": "ALTER TABLE"})
    session.sync(statement, wire.parameters(20), fields)
    session.sync(wire.bind("", "", values=[b"2"], outputs=[1, 0]), sql_error("08P01"))
    bind = wire.bind("", "", values=[b"2"], outputs=[0, 1, 0])
    binary = column("id", 20, 8, table=oid, number=1, fmt=1)
    session.sync(bind + portal + wire.execute(""), BOUND, desc(label, binary, key),
                 row(cat, pack("!q", 2), b"2"), complete("SELECT 1"))

    # Reuse a bound projection after source Close and across a partial fetch.
    plan = parse("project", 'SELECT "Label", id, id FROM items ORDER BY id')
    start = wire.bind("out", "project", outputs=[0, 1, 0])
    show = wire.describe(b"P", "out")
    session.sync(plan + start + wire.close(b"S", "project") + wire.execute("out", 1) +
                 show + wire.execute("out"),
                 PARSED, BOUND, CLOSED, row(None, pack("!q", 1), b"1"), SUSPENDED,
                 desc(label, binary, key), row(cat, pack("!q", 2), b"2"), complete("SELECT 1"))
    for sql, expected, rows in [
        ('SELECT "Label" FROM items WHERE id = NULL', desc(label), []),
        ('SELECT FROM items ORDER BY id', desc(), [row(), row()]),
    ]:
        session.sync(parse("", sql) + wire.bind("", "") + portal + wire.execute(""),
                     PARSED, BOUND, expected, *rows, complete(f"SELECT {len(rows)}"))


def metadata_rebind(session, observer):
    def parse(sql):
        return wire.parse("", sql)

    bind, fetch = wire.bind("", ""), wire.execute("")
    statement, portal = (wire.describe(kind, "") for kind in (b"S", b"P"))
    params = wire.parameters
    execute(observer, "CREATE TABLE u(k bigint, v text)", {"tag": "CREATE TABLE"})
    sql = "SELECT * FROM u"
    oid = execute(observer, sql, dict(tag="SELECT 0", fields=FIELDS, rows=[])).ftable(0)
    if not oid:
        raise AssertionError("missing u origin")

    def fields(name):
        return wire.description(column("k", 20, 8, table=oid, number=1),
                                   column("v", 25, -1, table=oid, number=2),
                                   column(name, 25, -1, table=oid, number=3))

    # Parameter references are transformed before assignment within each row.
    session.sync(parse("INSERT INTO u VALUES('1', $1)") + statement, PARSED, params(25), NO_DATA)
    for values, code, position in [
        ("('bad', $0)", b"C42P02", b"P29"),
        ("('bad', $2147483647)", b"C42P02", b"P29"),
        ("('bad', $1, $0)", b"C42P02", b"P33"),
        ("('bad', $1),(4,$0)", b"C22P02", b"P22"),
    ]:
        session.sync(parse("INSERT INTO u VALUES" + values) + statement, (b"E", [code, position]))
        session.sync(statement, sql_error("26000"))

    # The unnamed SELECT survives execution of the older ROLLBACK portal.
    session.exchange(wire.query("BEGIN; ALTER TABLE u ADD COLUMN draft text"),
                     complete("BEGIN"), complete("ALTER TABLE"), ACTIVE)
    session.sync(parse("ROLLBACK") + bind + parse(sql) + statement + fetch,
                 PARSED, BOUND, PARSED, params(), fields("draft"), complete("ROLLBACK"))
    execute(observer, "ALTER TABLE u ADD COLUMN published text", {"tag": "ALTER TABLE"})
    stale = sql_error("0A000")
    session.sync(bind + portal + fetch, stale)
    session.sync(statement, params(), stale)
    session.sync(parse(sql) + bind + portal + fetch, PARSED, BOUND, fields("published"), complete("SELECT 0"))


def simple_ddl(session, observer):
    session.command("BEGIN", "BEGIN", status=b"T")
    session.sync(wire.parse("", SELECT) + wire.bind("", "") + wire.execute("", 1),
                 PARSED, BOUND, row(b"1", None), SUSPENDED, status=b"T")
    session.command("ALTER TABLE cycles ADD COLUMN w text", "ALTER TABLE", status=b"T")
    session.sync(wire.describe(b"P", ""), sql_error("34000"), status=b"E")
    session.command("ROLLBACK", "ROLLBACK")
    readback(observer, BASE)


def mixed_named(session, observer, oid):
    name = "mixed"
    mixed = wire.description(column("k", 20, 8, fmt=1, table=oid, number=1),
                                column("v", 25, -1, table=oid, number=2))

    session.command("BEGIN", "BEGIN", status=b"T")
    session.flush(parse(name, SELECT) + bind(name, name, outputs=[1, 0]) + fetch(name, 1),
                  PARSED, BOUND, row(pack("!q", 1), None), SUSPENDED)
    session.command("UPDATE cycles SET v='later' WHERE k=2", "UPDATE 1", status=b"T")
    session.exchange(SYNC, ACTIVE)
    readback(observer, BASE)
    session.sync(describe(b"P", name) + fetch(name) + wire.close(b"P", name),
                 mixed, row(pack("!q", 2), b""), complete("SELECT 1"), CLOSED, status=b"T")
    session.command("ALTER TABLE cycles ADD COLUMN w text", "ALTER TABLE", status=b"T")
    session.sync(describe(b"S", name), wire.parameters(), sql_error("0A000"), status=b"E")
    session.command("ROLLBACK", "ROLLBACK")
    session.sync(bind(name, name) + fetch(name) + wire.close(b"S", name),
                 BOUND, row(b"1", None), row(b"2", b""), complete("SELECT 2"), CLOSED)
    readback(observer, BASE)


def fetch_portal(session, observer):
    portal, close = wire.describe(b"P", ""), wire.close(b"P", "")
    missing = sql_error("34000")
    query = "SELECT * FROM batches ORDER BY k"
    execute(observer, "CREATE TABLE batches(k bigint PRIMARY KEY, v text)", {"tag": "CREATE TABLE"})
    execute(observer, "INSERT INTO batches VALUES(3,'x'),(1,NULL),(2,'x')", {"tag": "INSERT 0 3"})
    oid = execute(observer, query, dict(tag="SELECT 3", fields=FIELDS,
                                       rows=[["1", None], ["2", "x"], ["3", "x"]])).ftable(0)
    first, second, third = row(b"1", None), row(b"2", b"x"), row(b"3", b"x")
    start = parse("", query) + bind("", "")
    one, two, drain = fetch("", 1), fetch("", 2), fetch("")
    zero = complete("SELECT 0")
    session.flush(start + two, PARSED, BOUND, first, second, SUSPENDED)
    session.sync(portal + one + two + drain, wire.columns(oid), third, SUSPENDED, zero, zero)
    session.sync(bind("", "") + two + two, BOUND, first, second, SUSPENDED, third, complete("SELECT 1"))
    session.sync(bind("", "") + one + drain, BOUND, first, SUSPENDED, second, third, complete("SELECT 2"))
    session.sync(bind("", "") + fetch("", 4), BOUND, first, second, third, complete("SELECT 3"))
    session.sync(bind("", "") + fetch("", 0xffffffff), BOUND, first, second, third, complete("SELECT 3"))
    session.sync(bind("", "") + one, BOUND, first, SUSPENDED)
    session.sync(one + drain, missing)
    session.sync(bind("", "") + one + close + one + drain, BOUND, first, SUSPENDED, CLOSED, missing)
    session.sync(bind("", "") + one + close + bind("", "") + one,
                 BOUND, first, SUSPENDED, CLOSED, BOUND, first, SUSPENDED)

    session.sync(run("BEGIN"), *completed("BEGIN"), status=b"T")
    filtered = parse("", "SELECT * FROM batches WHERE v=$1 ORDER BY k")
    mixed = bind("", "", values=[b"x"], inputs=[1], outputs=[1, 0])
    description = wire.description(column("k", 20, 8, fmt=1, table=oid, number=1),
                                      column("v", 25, -1, table=oid, number=2))
    session.sync(filtered + mixed, PARSED, BOUND, status=b"T")
    execute(observer, "UPDATE batches SET v='y' WHERE k=2", {"tag": "UPDATE 1"})
    session.sync(one, row(pack("!q", 2), b"x"), SUSPENDED, status=b"T")
    execute(observer, "DELETE FROM batches WHERE k=3", {"tag": "DELETE 1"})
    session.sync(parse("", query) + portal, PARSED, description, status=b"T")
    session.flush(portal + one, description, row(pack("!q", 3), b"x"), SUSPENDED)
    session.sync(drain + close, zero, CLOSED, status=b"T")
    session.sync(bind("", "") + one + close + one + drain, BOUND, first, SUSPENDED, CLOSED, missing, status=b"E")
    session.sync(run("ROLLBACK"), *completed("ROLLBACK"))
    session.sync(start + drain, PARSED, BOUND, first, row(b"2", b"y"), complete("SELECT 2"))
    session.sync(filtered + mixed + one, PARSED, BOUND, zero)
    session.sync(start + one + parse("", "SELCT") + one, PARSED, BOUND, first, SUSPENDED, sql_error("42601", 1))
    session.sync(drain, missing)
    session.sync(parse("", "SELECT 'batches'::regclass::oid AS x") + bind("", "") + one + one,
                 PARSED, BOUND, row(str(oid).encode()), SUSPENDED, zero)


def insert_returning(session, observer):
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
        return wire.description(v, column("k", 20, 8, fmt=binary, table=oid, number=1), v, k)

    cat = "猫".encode()
    values = [pack("!q", 3), cat]
    mixed = bind("p", "give", values, [1, 0], [0, 1, 0, 0])
    session.sync(parse("give", sql) + statement + mixed + portal,
                 PARSED, wire.parameters(20, 25), fields(0), BOUND, fields(1))
    visible([])
    session.sync(bind("p", "give", values, [1], [1, 0]) + drain, sql_error("08P01"))
    session.sync(run("BEGIN") + mixed + one, *completed("BEGIN"),
                 BOUND, row(cat, pack("!q", 3), cat, b"3"), SUSPENDED, status=b"T")
    visible([])
    # All writes are visible to a later statement before the portal is drained.
    session.sync(close(b"S", "give") + run(select) + portal, CLOSED, PARSED, BOUND, wire.columns(oid),
                 row(b"1", None), row(b"2", b""), row(b"3", cat), complete("SELECT 3"), fields(1), status=b"T")
    session.sync(drain + one, row(None, pack("!q", 1), None, b"1"), row(b"", pack("!q", 2), b"", b"2"),
                 complete("INSERT 0 2"), zero, status=b"T")
    session.sync(run("COMMIT"), *completed("COMMIT"))
    rows = [["1", None], ["2", ""], ["3", "猫"]]
    visible(rows)

    def start(values, targets="k", formats=()):
        return parse("", f"INSERT INTO gifts VALUES {values} RETURNING {targets}") + bind("p", "", outputs=formats)

    session.flush(start("(4),(5),(6)", formats=[1]) + one, PARSED, BOUND, row(pack("!q", 4)), SUSPENDED)
    visible(rows)
    session.sync(close(b"P", "p"), CLOSED)
    rows += [[str(i), None] for i in range(4, 7)]
    visible(rows)
    session.sync(start("(7),(8),(9)") + fetch("p", 3) + drain + drain,
                 PARSED, BOUND, row(b"7"), row(b"8"), row(b"9"), SUSPENDED, zero, zero)
    rows += [[str(i), None] for i in range(7, 10)]
    visible(rows)

    duplicate = (b"E", [b"C23505", b"ngifts_pkey", b"spublic", b"tgifts"])
    # A failed Simple Query leaves a row-producing descriptor in the failed block.
    session.sync(run("BEGIN"), *completed("BEGIN"), status=b"T")
    session.exchange(wire.query("INSERT INTO gifts VALUES (10),(1) RETURNING *"), duplicate, FAILED)
    session.sync(describe(b"P", ""), sql_error("25P02"), status=b"E")
    session.sync(run("ROLLBACK"), *completed("ROLLBACK"))
    visible(rows)
    # A late duplicate produces no prefix, and also aborts an earlier flushed batch.
    session.flush(start("(10),(11)") + one, PARSED, BOUND, row(b"10"), SUSPENDED)
    session.sync(close(b"P", "p") + start("(12),(1)") + one + run("DELETE FROM gifts"),
                 CLOSED, PARSED, BOUND, duplicate)
    visible(rows)
    session.sync(start("(10),(11)", formats=[2]) + one, PARSED, BOUND, sql_error("22023"))
    visible(rows)
    bad = "INSERT INTO gifts VALUES (10,'猫') RETURNING k, missing"
    session.sync(parse("", bad), (b"E", [b"C42703", f"P{bad.index('missing') + 1}".encode()]))
    wide = "INSERT INTO gifts VALUES (10) RETURNING " + ",".join(["k"] * 1665)
    session.sync(parse("", wide) + bind("p", "") + drain, PARSED, BOUND, sql_error("54011"))
    # The bound INSERT plan does not acquire an active SELECT reader. Local
    # DDL succeeds but invalidates the row to be inserted at Execute.
    session.sync(run("BEGIN") + start("(10)", "*"), *completed("BEGIN"), PARSED, BOUND, status=b"T")
    session.sync(run("ALTER TABLE gifts ADD extra text") + portal + drain,
                 *completed("ALTER TABLE"), wire.columns(oid),
                 sql_error("42804"), status=b"E")
    session.sync(run("ROLLBACK"), *completed("ROLLBACK"))
    visible(rows)
    query = "INSERT INTO gifts VALUES (10,'retry') RETURNING *"
    session.exchange(wire.query(query), wire.columns(oid), row(b"10", b"retry"), complete("INSERT 0 1"), IDLE)
    visible(rows + [["10", "retry"]])
    rows.append(["10", "retry"])

    # A descriptor too wide for Describe is still a valid Parse and Bind.
    # Sync commits the earlier write even though the new statement cannot run.
    prefix = "INSERT INTO gifts VALUES(12) RETURNING "
    almost = prefix + ",".join(["k"] * 32767)
    session.sync(parse("", almost) + bind("p", "") + drain, PARSED, BOUND, sql_error("54011"))
    huge = prefix + ",".join(["*"] * 16384)
    session.sync(run("INSERT INTO gifts VALUES(11)") + parse("huge", huge), *INSERTED, PARSED)
    rows.append(["11", None])
    visible(rows)
    oversized = sql_error("XX000")
    session.sync(describe(b"S", "huge"), wire.parameters(), oversized)
    session.sync(bind("p", "huge", outputs=[1, 0]), sql_error("08P01"))
    session.sync(bind("p", "huge", outputs=[1]) + portal, BOUND, oversized)
    session.sync(bind("p", "huge", outputs=[0] * 32768) + drain, BOUND, oversized)
    session.exchange(wire.query(huge), oversized, IDLE)
    missing = huge + ",missing"
    session.sync(parse("", missing), (b"E", [b"C42703", f"P{missing.index('missing') + 1}".encode()]))
    visible(rows)

    # Each statement starts at row zero even after a SELECT or another INSERT.
    desc = wire.description(column("k", 20, 8, table=oid, number=1))
    inserted = complete("INSERT 0 1")
    batch = ("INSERT INTO gifts VALUES(12) RETURNING k; INSERT INTO gifts VALUES(13) RETURNING k;"
             "SELECT * FROM gifts WHERE k=12; INSERT INTO gifts VALUES(14) RETURNING k")
    session.exchange(wire.query(batch), desc, row(b"12"), inserted, desc, row(b"13"), inserted,
                     wire.columns(oid), row(b"12", None), complete("SELECT 1"), desc, row(b"14"), inserted, IDLE)
    visible(rows + [[str(i), None] for i in (12, 13, 14)])


def wide_returning(session, observer):
    execute(observer, "CREATE TABLE draft(k bigint PRIMARY KEY)", {"tag": "CREATE TABLE"})
    session.exchange(wire.query("BEGIN; ALTER TABLE draft ADD COLUMN a text"),
                     complete("BEGIN"), complete("ALTER TABLE"), ACTIVE)
    sql = "INSERT INTO draft VALUES(42) RETURNING " + ",".join(["*"] * 16384)
    session.sync(parse("wide", sql), PARSED, status=b"T")
    session.command("ROLLBACK", "ROLLBACK")
    execute(observer, "ALTER TABLE draft ADD COLUMN b bigint", {"tag": "ALTER TABLE"})
    stale = sql_error("0A000")
    # Bind alone must abort the unit. An Execute could hide a missed check.
    session.sync(run("INSERT INTO draft VALUES(9)") + bind("p", "wide"), *INSERTED, stale)
    execute(observer, "SELECT * FROM draft", dict(tag="SELECT 0", fields=[["k", 20, -1], ["b", 20, -1]], rows=[]))
    session.sync(describe(b"S", "wide"), wire.parameters(), stale)
    session.sync(bind("p", "wide"), stale)

    execute(observer, "INSERT INTO draft VALUES(1)", {"tag": "INSERT 0 1"})
    for values, error in [
        ("(1)", [b"C23505", b"ndraft_pkey", b"spublic", b"tdraft"]),
        ("(1),(2)", [b"C23505", b"ndraft_pkey", b"spublic", b"tdraft"]),
        ("(NULL)", [b"C23502", b"ck", b"spublic", b"tdraft"]),
        ("(2),(1)", [b"C54011"]),
    ]:
        sql = f"INSERT INTO draft VALUES{values} RETURNING " + ",".join(["k"] * 1665)
        session.sync(parse("", sql) + bind("p", "") + wire.execute("p"), PARSED, BOUND, (b"E", error))
        session.exchange(wire.query(sql), (b"E", error), IDLE)
    execute(observer, "SELECT * FROM draft", dict(tag="SELECT 1", fields=[["k", 20, -1], ["b", 20, -1]],
                                                 rows=[["1", None]]))


def named_fetch(session, observer):
    sql = "SELECT * FROM pages ORDER BY k"
    execute(observer, "CREATE TABLE pages(k bigint PRIMARY KEY, v text)", {"tag": "CREATE TABLE"})
    execute(observer, "INSERT INTO pages VALUES(5,'x'),(2,'y'),(1,'x'),(4,'y'),(3,'x')", {"tag": "INSERT 0 5"})
    oid = execute(observer, sql, dict(tag="SELECT 5", fields=FIELDS,
                  rows=[["1", "x"], ["2", "y"], ["3", "x"], ["4", "y"], ["5", "x"]])).ftable(0)
    mixed = wire.description(column("k", 20, 8, fmt=1, table=oid, number=1),
                                column("v", 25, -1, table=oid, number=2))
    text = wire.columns(oid)
    a, b = "page", "other"
    left, right = fetch(a, 1), fetch(b, 1)
    session.command("BEGIN", "BEGIN", status=b"T")
    session.flush(parse(a, "SELECT * FROM pages WHERE v=$1 ORDER BY k")
                  + bind(a, a, [b"x"], inputs=[1], outputs=[1, 0]), PARSED, BOUND)
    execute(observer, "UPDATE pages SET v='y' WHERE k=3", {"tag": "UPDATE 1"})
    session.sync(bind(b, a, [b"y"]), BOUND, status=b"T")
    execute(observer, "DELETE FROM pages WHERE k=4", {"tag": "DELETE 1"})
    session.flush(left + right, row(pack("!q", 1), b"x"), SUSPENDED, row(b"2", b"y"), SUSPENDED)
    # Both suspended plans keep their own version of row 3 after source replacement.
    session.sync(close(b"S", a) + parse(a, sql) + bind("", a) + fetch("", 2),
                 CLOSED, PARSED, BOUND, row(b"1", b"x"), row(b"2", b"y"), SUSPENDED, status=b"T")
    session.sync(describe(b"P", b) + describe(b"P", a) + right + left, text, mixed,
                 row(b"3", b"y"), SUSPENDED, row(pack("!q", 3), b"x"), SUSPENDED, status=b"T")
    # Replace only the first portal. Neither remaining position may move.
    session.flush(close(b"P", a) + bind(a, a) + describe(b"P", a) + left + right,
                  CLOSED, BOUND, text, row(b"1", b"x"), SUSPENDED, row(b"4", b"y"), SUSPENDED)
    session.sync(fetch("") + fetch(b),
                 row(b"3", b"y"), row(b"5", b"x"), complete("SELECT 2"), complete("SELECT 0"), status=b"T")
    session.sync(bind(a, a) + left + close(b"S", a), sql_error("42P03"), status=b"E")
    session.sync(left, sql_error("25P02"), status=b"E")
    session.command("ROLLBACK", "ROLLBACK")
    session.sync(left, sql_error("34000"))
    session.sync(bind(a, a) + left + fetch(a), BOUND, row(b"1", b"x"), SUSPENDED,
                 row(b"2", b"y"), row(b"3", b"y"), row(b"5", b"x"), complete("SELECT 3"))


def named_clients(conn, observer):
    name = "取得".encode()
    sql = b"SELECT * FROM cycles WHERE k=$1"
    check("prepare", conn.prepare(name, sql).status, pq.ExecStatus.COMMAND_OK)
    check("duplicate statement", response(conn.prepare(name, b"DELETE FROM cycles")), {"error": "42P05"})
    check("other session", response(observer.exec_prepared(name, [b"1"])), {"error": "26000"})
    for key, value in [(1, None), (2, "")]:
        result = conn.exec_prepared(name, [str(key).encode()])
        check("exec_prepared", response(result),
              selected_rows([[str(key), value]]))
    check("bad input", response(conn.exec_prepared(name, [b"x"])), {"error": "22P02"})
    result = conn.exec_prepared(name, [pack("!q", 2)], [1], 1)
    check("binary retry", (result.status, result.get_value(0, 0), result.get_value(0, 1)),
          (pq.ExecStatus.TUPLES_OK, pack("!q", 2), b""))
    check("close", conn.close_prepared(name).status, pq.ExecStatus.COMMAND_OK)
    check("prepared state", conn.transaction_status, pq.TransactionStatus.IDLE)


def protocol_names(session, sql, text, mixed):
    prefix = "n" * 62
    # 猫 and 献 share E7 at byte 63. 日 starts with E6.
    for name, alias, other in [(prefix + "x", prefix + "xy", prefix + "y"),
                               (prefix + "猫", prefix + "献", prefix + "日")]:
        session.sync(parse(name, sql), PARSED)
        session.sync(parse(alias, sql), sql_error("42P05"))
        session.sync(bind(other, other, [b"1"]), sql_error("26000"))
        first = bind(name, alias, [b"1"], outputs=[1, 0])
        session.sync(first + bind(alias, name, [b"2"]), BOUND, sql_error("42P03"))
        session.sync(first + fetch(other), BOUND, sql_error("34000"))
        session.sync(describe(b"S", alias) + first + describe(b"P", alias) + close(b"S", alias)
                     + fetch(alias) + close(b"P", alias) + fetch(name),
                     wire.parameters(20), text, BOUND, mixed, CLOSED, row(pack("!q", 1), b"a"),
                     complete("SELECT 1"), CLOSED, sql_error("34000"))
        session.sync(describe(b"S", name), sql_error("26000"))


def portal_ddl(session, observer):
    first, second = row(b"1", None), row(b"2", b"")

    query = wire.query

    execute(observer, "CREATE TABLE indexed_portal(k bigint)", {"tag": "CREATE TABLE"})
    # Even an empty heap scan pins the table until its named portal closes.
    for predicate in ("k IN (1,2)", "k IS NULL", "k IS NOT NULL"):
        session.command("BEGIN", "BEGIN", status=b"T")
        session.sync(parse("", f"SELECT * FROM indexed_portal WHERE {predicate}") + bind("held", ""),
                     PARSED, BOUND, status=b"T")
        session.exchange(query("DROP TABLE indexed_portal"), sql_error("55006"), FAILED)
        session.command("ROLLBACK", "ROLLBACK")
    index = "CREATE INDEX held_ix ON indexed_portal(k)"
    session.sync(parse("scan", "SELECT * FROM indexed_portal"), PARSED)
    for phase in ("bound", "drained", "closed"):
        session.command("BEGIN", "BEGIN", status=b"T")
        session.sync(bind("held", "scan"), BOUND, status=b"T")
        if phase == "closed":
            session.sync(close(b"P", "held"), CLOSED, status=b"T")
            session.command(index, "CREATE INDEX", status=b"T")
            session.command("COMMIT", "COMMIT")
            execute(observer, "DROP INDEX held_ix", {"tag": "DROP INDEX"})
            continue
        if phase == "drained":
            session.sync(fetch("held"), complete("SELECT 0"), status=b"T")
            session.sync(run(index), *ACK, sql_error("55006"), status=b"E")
        else:
            session.exchange(query(index), sql_error("55006"), FAILED)
        session.command("COMMIT", "ROLLBACK")

    for phase in ("parsed", "bound", "paused", "exact", "drained", "closed"):
        table = "held_" + phase
        sql = f"SELECT * FROM {table} ORDER BY k"
        alter = f"ALTER TABLE {table} ADD COLUMN w text"
        execute(observer, f"CREATE TABLE {table}(k bigint PRIMARY KEY, v text)", {"tag": "CREATE TABLE"})
        execute(observer, f"INSERT INTO {table} VALUES(1,NULL),(2,'')", {"tag": "INSERT 0 2"})
        session.command("BEGIN", "BEGIN", status=b"T")
        session.sync(parse(table, sql), PARSED, status=b"T")
        if phase == "parsed":
            # An open portal on a different table must not prevent this ALTER.
            session.sync(parse("", SELECT) + bind("other", ""), PARSED, BOUND, status=b"T")
        else:
            session.sync(bind("held", table) + close(b"S", table), BOUND, CLOSED, status=b"T")
        if phase in ("paused", "closed"):
            session.sync(fetch("held", 1), first, SUSPENDED, status=b"T")
        if phase == "closed":
            session.sync(close(b"P", "held"), CLOSED, status=b"T")
        if phase == "exact":
            session.sync(fetch("held", 2), first, second, SUSPENDED, status=b"T")
        if phase == "drained":
            session.sync(fetch("held"), first, second, complete("SELECT 2"), status=b"T")
        if phase in ("parsed", "closed"):
            session.command(alter, "ALTER TABLE", status=b"T")
            session.command("COMMIT", "COMMIT")
            execute(observer, sql, dict(tag="SELECT 2", fields=FIELDS + [["w", 25, -1]],
                                        rows=[["1", None, None], ["2", "", None]]))
        else:
            if phase == "bound":
                session.sync(run(alter), *ACK, sql_error("55006"), status=b"E")
            else:
                session.exchange(query(alter), sql_error("55006"), FAILED)
            session.command("COMMIT", "ROLLBACK")
            execute(observer, sql, selected_rows(BASE))


def bound_plans(session, observer, reference):
    busy = sql_error("55006")

    query = wire.query

    def begin(sql, portal="held", values=()):
        session.command("BEGIN", "BEGIN", status=b"T")
        session.sync(parse("", sql) + bind(portal, "", values) + close(b"S", ""), PARSED, BOUND, CLOSED, status=b"T")

    def rollback():
        session.command("ROLLBACK", "ROLLBACK")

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
    original = selected_rows([["1", "a"], ["1", "b"]])
    first, second = row(b"1", b"a"), row(b"1", b"b")
    uses_index(sql)
    for phase in ("bound", "paused", "exact", "drained"):
        begin(sql)
        if phase == "paused":
            session.sync(fetch("held", 1), first, SUSPENDED, status=b"T")
        if phase == "exact":
            session.sync(fetch("held", 2), first, second, SUSPENDED, status=b"T")
        if phase == "drained":
            session.sync(fetch("held"), first, second, complete("SELECT 2"), status=b"T")
        session.command("DROP INDEX other_ix", "DROP INDEX", status=b"T")
        if phase in ("bound", "exact"):
            session.sync(run(drop), *ACK, busy, status=b"E")
        else:
            session.exchange(query(drop), busy, FAILED)
        session.command("COMMIT", "ROLLBACK")
        execute(observer, sql, original)

    begin(sql)
    session.sync(fetch("held", 1) + close(b"P", "held"), first, SUSPENDED, CLOSED, status=b"T")
    session.command(drop, "DROP INDEX", status=b"T")
    rollback()
    begin(sql, "")
    session.sync(fetch("", 1), first, SUSPENDED, status=b"T")
    session.command(drop, "DROP INDEX", status=b"T")
    session.sync(fetch(""), sql_error("34000"), status=b"E")
    rollback()
    alter = "ALTER TABLE planned ADD w text"
    create = "CREATE INDEX added_ix ON planned(k)"
    uses_index("SELECT * FROM planned WHERE k=77")
    for ddl in (drop, create, alter):
        begin("SELECT * FROM planned WHERE k=$1", values=[b"77"])
        session.sync(fetch("held"), complete("SELECT 0"), status=b"T")
        session.exchange(query(ddl), busy, FAILED)
        rollback()

    # A numeric outside bigint range cannot match, but PG's cast still
    # scans the table without consulting the bigint index.
    begin("SELECT * FROM planned WHERE k=9223372036854775808")
    session.command(drop, "DROP INDEX", status=b"T")
    session.sync(fetch("held"), complete("SELECT 0"), status=b"T")
    session.exchange(query(alter), busy, FAILED)
    rollback()

    ordered = "SELECT * FROM planned ORDER BY k"
    uses_index(ordered)
    begin(ordered)
    session.exchange(query(drop), busy, FAILED)
    rollback()
    begin(ordered)
    session.command("DROP INDEX other_ix", "DROP INDEX", status=b"T")
    session.sync(close(b"P", "held"), CLOSED, status=b"T")
    session.command(drop, "DROP INDEX", status=b"T")
    rollback()
    begin("SELECT * FROM planned")
    session.command(drop, "DROP INDEX", status=b"T")
    rollback()

    commands = [("UPDATE planned SET v='z'", "UPDATE 2"), ("DELETE FROM planned", "DELETE 2")]
    for command, tag in commands:
        predicate = command + " WHERE k=1"
        uses_index(predicate)
        for ddl in (alter, "DROP INDEX other_ix"):
            begin(predicate)
            session.command(ddl, "ALTER TABLE" if ddl == alter else "DROP INDEX", status=b"T")
            session.sync(fetch("held"), complete(tag), status=b"T")
            rollback()
        for suffix, expected in [("", tag), (" WHERE k=NULL", tag.split()[0] + " 0")]:
            begin(command + suffix)
            session.command(drop, "DROP INDEX", status=b"T")
            session.sync(fetch("held"), complete(expected), status=b"T")
            rollback()
        begin(predicate)
        session.command(drop, "DROP INDEX", status=b"T")
        session.sync(fetch("held") + run("COMMIT"), sql_error("XX000"), status=b"E")
        session.command("COMMIT", "ROLLBACK")
        execute(observer, sql, original)

    begin("DELETE FROM planned WHERE k=$1", values=[b"1"])
    session.command(drop, "DROP INDEX", status=b"T")
    session.command("CREATE INDEX plan_ix ON planned(k)", "CREATE INDEX", status=b"T")
    session.sync(fetch("held"), sql_error("XX000"), status=b"E")
    session.command("COMMIT", "ROLLBACK")
    execute(observer, sql, original)

    # Building an index can update planner statistics even across ROLLBACK.
    # Run these controls after the cases that require a specific PG scan.
    for operand, values in [("NULL", []), ("$1", [None])]:
        begin("SELECT * FROM planned WHERE k=" + operand, values=values)
        session.command(drop, "DROP INDEX", status=b"T")
        session.command(create, "CREATE INDEX", status=b"T")
        session.command(alter, "ALTER TABLE", status=b"T")
        session.sync(fetch("held"), complete("SELECT 0"), status=b"T")
        rollback()
    execute(observer, sql, original)
    execute(observer, drop, {"tag": "DROP INDEX"})
    execute(observer, "DROP INDEX other_ix", {"tag": "DROP INDEX"})

    # Keep the unanalysed index statistics independent of the DDL above.
    execute(observer, "CREATE TABLE reuse(k bigint, v text)", {"tag": "CREATE TABLE"})
    execute(observer, "CREATE INDEX reuse_ix ON reuse(k)", {"tag": "CREATE INDEX"})
    execute(observer, "INSERT INTO reuse VALUES(1)", {"tag": "INSERT 0 1"})
    for nulls, generic in [(0, True), (1, True), (2, False), (5, False)]:
        session.command("BEGIN", "BEGIN", status=b"T")
        session.sync(parse("repeat", "SELECT * FROM reuse WHERE k=$1"), PARSED, status=b"T")
        for i in range(5):
            value = None if i < nulls else b"1"
            result = [complete("SELECT 0")] if value is None else [row(b"1", None), complete("SELECT 1")]
            session.sync(bind("", "repeat", [value]) + fetch(""), BOUND, *result, status=b"T")
        session.sync(bind("held", "repeat", [None]) + close(b"S", "repeat"), BOUND, CLOSED, status=b"T")
        ddl = "ALTER TABLE reuse ADD w text" if nulls == 0 else "DROP INDEX reuse_ix"
        if generic:
            if nulls:
                session.sync(fetch("held"), complete("SELECT 0"), status=b"T")
            session.exchange(query(ddl), busy, FAILED)
        else:
            session.command(ddl, "DROP INDEX", status=b"T")
            session.command("ALTER TABLE reuse ADD w text", "ALTER TABLE", status=b"T")
            session.sync(fetch("held"), complete("SELECT 0"), status=b"T")
        rollback()

    # A fresh Parse under the same name has no cost history.
    session.command("BEGIN", "BEGIN", status=b"T")
    session.sync(parse("repeat", "SELECT * FROM reuse WHERE k=$1") + bind("held", "repeat", [None]),
                 PARSED, BOUND, status=b"T")
    session.command("ALTER TABLE reuse ADD w text", "ALTER TABLE", status=b"T")
    rollback()

    insert = "INSERT INTO planned VALUES(2)"
    for statement in (insert, "INSERT INTO planned VALUES(2,'x'),(3,'y')"):
        begin(statement)
        session.command(alter, "ALTER TABLE", status=b"T")
        session.sync(fetch("held") + run("COMMIT"), sql_error("42804"), status=b"E")
        session.command("COMMIT", "ROLLBACK")
        execute(observer, "SELECT * FROM planned ORDER BY v", original)

    session.command("BEGIN", "BEGIN", status=b"T")
    session.sync(parse("append", insert) + bind("before", "append") + fetch("before"),
                 PARSED, BOUND, complete("INSERT 0 1"), status=b"T")
    session.sync(run(alter), *completed("ALTER TABLE"), status=b"T")
    session.sync(bind("after", "append") + fetch("after"), BOUND, complete("INSERT 0 1"), status=b"T")
    session.command("COMMIT", "COMMIT")
    execute(observer, "SELECT * FROM planned WHERE k=2",
            dict(tag="SELECT 2", fields=FIELDS + [["w", 25, -1]], rows=[["2", None, None]] * 2))


def named_portals(session, observer):
    missing, absent = sql_error("34000"), sql_error("26000")
    one = complete("SELECT 1")
    sql = "SELECT * FROM bindings WHERE k=$1"
    execute(observer, "CREATE TABLE bindings(k bigint PRIMARY KEY, v text)", {"tag": "CREATE TABLE"})
    execute(observer, "INSERT INTO bindings VALUES(1,'a'),(2,'b')", {"tag": "INSERT 0 2"})
    oid = execute(observer, "SELECT * FROM bindings ORDER BY k",
                  selected_rows([["1", "a"], ["2", "b"]])).ftable(0)
    if not oid:
        raise AssertionError("missing bindings origin")
    text = wire.columns(oid)
    mixed = wire.description(column("k", 20, 8, fmt=1, table=oid, number=1),
                                column("v", 25, -1, table=oid, number=2))
    protocol_names(session, sql, text, mixed)
    a, b = "取得", "B"
    first = bind(a, a, [b"1"], outputs=[1, 0])
    second = bind(b, a, [pack("!q", 2)], inputs=[1])
    statement = describe(b"S", a)
    drop = close(b"S", a)
    begin = wire.query("BEGIN")
    session.sync(parse(a, sql) + statement + parse(b, "INSERT INTO bindings VALUES($1,$2)"),
                 PARSED, wire.parameters(20), text, PARSED)
    for name, error in [("missing", absent), (a, sql_error("08P01"))]:
        for malformed in (bind(a, name, [b"1"], inputs=[0, 0]),
                          message(b"B", wire.string(a) + wire.string(name))):
            session.sync(malformed + fetch(a), error)
    session.sync(first + fetch(a), BOUND, row(pack("!q", 1), b"a"), one)
    session.sync(parse(a, "DELETE FROM bindings") + drop, sql_error("42P05"))
    # Flush an acknowledgement before the blocked Bind. A native executor
    # test also requires the wait state, independent of network timing.
    execute(observer, "BEGIN", {"tag": "BEGIN"}, "INTRANS")
    execute(observer, "ALTER TABLE bindings ADD COLUMN delayed text", {"tag": "ALTER TABLE"}, "INTRANS")
    session.flush(close(b"P", "absent"), CLOSED)
    session.exchange(first + fetch(a) + SYNC)
    check("Bind blocked behind DDL", select.select([session.sock], [], [], 0.1)[0], [])
    execute(observer, "ROLLBACK", {"tag": "ROLLBACK"})
    session.exchange(b"", BOUND, row(pack("!q", 1), b"a"), one, IDLE)
    session.exchange(begin, complete("BEGIN"), ACTIVE)
    session.flush(first, BOUND)
    execute(observer, "UPDATE bindings SET v='new'", {"tag": "UPDATE 2"})
    session.sync(second + bind("", a, [b"1"]) + statement, BOUND, BOUND, wire.parameters(20), text, status=b"T")
    execute(observer, "DELETE FROM bindings", {"tag": "DELETE 2"})
    # Source close and reuse must leave all three existing plans untouched.
    session.sync(drop + drop + parse(a, "DELETE FROM bindings") + describe(b"P", b) + describe(b"P", a)
                 + fetch(b) + fetch("") + fetch(a) + fetch(a),
                 CLOSED, CLOSED, PARSED, text, mixed, row(b"2", b"new"), one, row(b"1", b"new"), one,
                 row(pack("!q", 1), b"a"), one, complete("SELECT 0"), status=b"T")
    release = close(b"P", a)
    session.sync(release + release + bind(a, b, [b"3", b"local"]) + fetch(a),
                 CLOSED, CLOSED, BOUND, complete("INSERT 0 1"), status=b"T")
    session.sync(bind(b, a) + drop, sql_error("42P03"), status=b"E")
    session.sync(fetch(b), sql_error("25P02"), status=b"E")
    session.command("ROLLBACK", "ROLLBACK")
    session.sync(fetch(b), missing)
    session.sync(statement + drop, wire.parameters(), NO_DATA, CLOSED)
    session.sync(statement, absent)
    session.sync(first, absent)

    # A private write after Bind is absent from the earlier view only.
    session.exchange(begin, complete("BEGIN"), ACTIVE)
    session.sync(parse(a, sql) + bind("old", a, [b"3"]) + bind("write", b, [b"3", b"x"]) + fetch("write")
                 + bind("new", a, [b"3"]), PARSED, BOUND, BOUND, complete("INSERT 0 1"), BOUND, status=b"T")
    session.command("INSERT INTO bindings VALUES(4,'y')", "INSERT 0 1", status=b"T")
    session.sync(fetch("new") + fetch("old"), row(b"3", b"x"), one, complete("SELECT 0"), status=b"T")
    session.sync(parse("end", "COMMIT") + bind("end", "end") + fetch("end"), PARSED, BOUND, complete("COMMIT"))
    session.sync(describe(b"P", "new"), missing)
    session.sync(bind("new", a, [b"3"]) + fetch("new"), BOUND, row(b"3", b"x"), one)
    session.sync(fetch("new"), missing)
    execute(observer, "SELECT * FROM bindings ORDER BY k",
            selected_rows([["3", "x"], ["4", "y"]]))

    # Even a completed portal still occupies its name until Close or transaction end.
    session.sync(first + fetch(a) + first + drop, BOUND, complete("SELECT 0"), sql_error("42P03"))
    execute(observer, "ALTER TABLE bindings ADD COLUMN w text", {"tag": "ALTER TABLE"})
    stale = sql_error("0A000")
    session.sync(first, stale)
    session.sync(statement, wire.parameters(20), stale)
    session.sync(drop + parse(a, sql) + bind(a, a, [b"4"]) + fetch(a),
                 CLOSED, PARSED, BOUND, row(b"4", b"y", None), one)


def transcript(conn, observer, oid, reference):
    server = "PostgreSQL 18.7" if reference else "Blood"
    # Split Describe / Execute / Sync with Flush. Reading the next response
    # also detects a premature ReadyForQuery or duplicate RowDescription.

    session = wire.WireSession(socket.socket(fileno=os.dup(conn.socket)), handshake=False)
    try:
        session.sock.settimeout(5)
        session.flush(unnamed_portal(SELECT), PARSED, BOUND, wire.columns(oid))
        session.sync(fetch(""), row(b"1", None), row(b"2", b""), complete("SELECT 2"))
        reject_mutations(session, observer, server)
        simple_ddl(session, observer)
        mixed_named(session, observer, oid)
        insert = run("INSERT INTO cycles VALUES(3,'猫')")
        session.flush(insert, *INSERTED)
        readback(observer, BASE)
        # A premature ReadyForQuery must not satisfy the next Sync.
        session.flush(describe(b"P", ""), NO_DATA)
        session.exchange(SYNC, IDLE)
        published = BASE + [["3", "猫"]]
        readback(observer, published)

        # A successful Execute in a failing implicit unit must also roll back.
        duplicate = (b"E", [b"C23505", b"ncycles_pkey", b"spublic", b"tcycles"])
        session.sync(run("DELETE FROM cycles WHERE k=2") + insert + run("DELETE FROM cycles"),
                     *completed("DELETE 1"), *ACK, duplicate)
        readback(observer, published)
        session.sync(parse("", "DELETE FROM cycles; DELETE FROM cycles") + run("DELETE FROM cycles"),
                     sql_error("42601"))
        session.sync(parse("", SELECT) + bind("", "", values=[b"x"]) + fetch(""), PARSED, sql_error("08P01"))
        session.sync(run("BEGIN"), *completed("BEGIN"), status=b"T")
        session.sync(insert + run("ROLLBACK"), *ACK, duplicate, status=b"E")
        session.sync(run(SELECT), sql_error("25P02"), status=b"E")
        session.sync(run("ROLLBACK"), *completed("ROLLBACK"))
        session.sync(run(SELECT), PARSED, BOUND, wire.columns(oid),
                     row(b"1", None), row(b"2", b""), row(b"3", "猫".encode()), complete("SELECT 3"))
        parse_analysis(session, observer)
        bind_casts(session, observer)
        rebound = rebind(session, observer)
        result_formats(session, observer)
        vals = input_parameters(session, observer)
        check("distinct relation origins", len({oid, rebound, vals}), 3)
        check("nonzero parameter relation", bool(vals), True)
        failed_portal(session, observer)
        mixed_boundaries(session, observer, oid, reference)
        mixed_settings(session, observer)
        projection(session, observer)
        metadata_rebind(session, observer)
        fetch_portal(session, observer)
        insert_returning(session, observer)
        wide_returning(session, observer)
        print(f"{server}: INSERT RETURNING batches, Close and rollback matched.")
        named_fetch(session, observer)
        named_portals(session, observer)
        portal_ddl(session, observer)
        bound_plans(session, observer, reference)
        print(f"{server}: named portals, mixed fetches and DDL matched.")
        portal_lifetime(session, observer)
        session.sync(bind("left", "取得", [b"3"]) + bind("right", "取得", [b"4"]), BOUND, BOUND, status=b"T")
        conn.finish()
        check("after Terminate", session.reader.read(1), b"")
    finally:
        session.close(terminate=False)


def check_committed(conn, rows):
    execute(conn, "SELECT * FROM fin ORDER BY k", dict(tag=f"SELECT {len(rows)}", fields=FIELDS[:1], rows=rows))


def half_close(dsn, observer):
    execute(observer, "CREATE TABLE fin(k bigint PRIMARY KEY)", {"tag": "CREATE TABLE"})
    bad = wire.parse("", "SELECT * FROM nowhere")
    name = "fin"
    batches = (wire.parse(name, SELECT) + wire.bind(name, name, outputs=[1])
               + wire.execute(name, 1) + FLUSH + wire.execute(name) + SYNC)
    committed = []
    for key, (prefix, tail, responses, publish) in enumerate([
        (b"", SYNC, [IDLE], True),
        (b"", FLUSH + SYNC, [IDLE], True),
        (FLUSH, FLUSH * 2 + wire.close(b"P", "") + SYNC, [CLOSED, IDLE], True),
        (b"", FLUSH + bad + SYNC, [sql_error("42P01", 15), IDLE], False),
        (b"", FLUSH, [], False),
        (b"", FLUSH + SYNC[:-1], [], False),
        (b"", FLUSH + bad[:-1], [], False),
        (b"", FLUSH + SYNC + SYNC[:-1], [IDLE], True),
        (b"", batches, [PARSED, BOUND, row(pack("!q", 1), None), SUSPENDED,
                        row(pack("!q", 2), b""), row(pack("!q", 3), "猫".encode()),
                        complete("SELECT 2"), IDLE], True),
    ], 1):
        insert = (wire.parse("", f"INSERT INTO fin VALUES({key})")
                  + wire.bind("", "") + wire.execute(""))
        with (
            closing(psycopg.connect(dsn, autocommit=True)) as conn,
            socket.socket(fileno=os.dup(conn.pgconn.socket)) as sock,
            sock.makefile("rb") as reader,
        ):
            sock.settimeout(5)
            sock.sendall(prefix + insert + tail)
            sock.shutdown(socket.SHUT_WR)
            expected = [PARSED, BOUND, complete("INSERT 0 1"), *responses]
            for frame in expected:
                check(("half-close", key), wire.receive(reader) if reader.peek(1) else None, frame)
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
        execute(observer, "SELECT * FROM views ORDER BY k", selected_rows(BASE))
        # A snapshot read can still see both rows while the DELETE holds their locks.
        observer.send_query(b"UPDATE views SET v='released'")
        completion(other, [{"tag": "UPDATE 2"}], "IDLE")
        execute(observer, "SELECT * FROM views ORDER BY k",
                selected_rows([["1", "released"], ["2", "released"]]))
        return half_close(dsn, observer)


if __name__ == "__main__":
    dsn = local_dsn
    if len(sys.argv) == 1:
        scenario(dsn(os.environ["ZDB_REFERENCE_SOCKET"], 5432, dbname="extended_cycles"), True)
        print("PostgreSQL 18.7: unnamed extended cycles matched.")
    else:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local.configure(root)
            data = root / "data"
            data.mkdir(mode=0o700)
            port = local.free_port()
            with local.running(sys.argv[1], data, port):
                committed = scenario(dsn(local.HOST, port), False)
            with local.running(sys.argv[1], data, port) as (_, conn):
                check_committed(conn.pgconn, committed)
            print("Blood: unnamed extended cycles matched.")
            print("Known difference after implicit Execute: Blood rejects Simple Query with 0A000 and I before Sync, then I. "
                  "PostgreSQL 18.7 reports T, I and XX000 at the next Parse.")
