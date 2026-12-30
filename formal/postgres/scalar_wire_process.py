"""Compare scalar conversions and all UUID text/binary format combinations."""
import socket
import struct
import sys

from harness import wire
from harness.probe import run
from harness.sql import check, response


def exercise(conn):
    observed = []
    for sql in [
        "SELECT -1.25::numeric(3,1), 1.25::numeric(3,1), round(-2.5::numeric), round(2.5::float8)",
        "SELECT 0.1+0.2, 0.5-0.75, 2.0*1.25, 1.0/3, 10.0/2, 1.25%0.30, 1.500=1.5",
        "SELECT 12345678901234567890.123456789*0.0001, 10::numeric(2,-1), ARRAY[1,2.5]",
        "SELECT 'Infinity'::float8 < 'NaN'::float8, 'NaN'::numeric = 'NaN'::numeric",
        "SELECT (1,NULL) = (1,NULL), (1,NULL) <> (2,NULL), (1,3) >= (1,4), 1=ALL('{}'::int[])",
        """SELECT '{"zz":1,"a":1.2300,"zz":[null,2]}'::jsonb, '[0,null]'::jsonb->>1,
                  '{"a":[1,2]}'::jsonb @> '{"a":1}'::jsonb, '[1,2]'::jsonb @> '2'::jsonb""",
        """SELECT jsonb_set('{"x":[1]}'::jsonb,'{x,-1}','true'), '["a",1]'::jsonb ? '1',
                  '{"k":[null]}'::jsonb #> '{k,0}', '{"k":[null]}'::jsonb #>> '{k,0}'""",
        """SELECT * FROM jsonb_array_elements('[1,2,null,{"a":"b"}]'::jsonb)""",
        "SELECT timestamp(0) '1999-12-31 23:59:59.5', time '24:00' - time '00:00'",
        "SELECT date '2000-02-29'+1, timestamp '2024-01-31' + interval '2 months', "
        "extract(epoch FROM timestamp '2024-03-01')",
        "SELECT timestamp '2025-03-09 02:30' AT TIME ZONE 'America/New_York', "
        "timestamp '2025-11-02 01:30' AT TIME ZONE 'America/New_York'",
        "SELECT timestamptz '2024-01-01 00:00+00' AT TIME ZONE 'Asia/Tokyo'",
        "SELECT 'bad'::uuid",
        "SELECT length('🐈'), octet_length('🐈'), 'あ'::char(4), 'あ '::char(5)::text",
        "SELECT 'あいう' LIKE '_い_', 'あいう' LIKE '%い%', 'Ay' ILIKE 'a_'",
        "SELECT decode('0A 2B','hex'), encode('hello'::bytea,'hex')",
    ]:
        result = response(conn.pgconn.exec_(sql.encode()))
        assert result.get("error") == ("22P02" if "bad" in sql else None)
        observed.append(result)
    for fmt in (0, 1):
        for output in (0, 1):
            data = bytes(range(16))
            value = data if fmt else data.hex().encode()
            result = conn.pgconn.exec_params(b"SELECT $1::uuid", [value], [2950], [fmt], output)
            check("UUID", b"SELECT 1", result.command_status)
            observed.append((result.ftype(0), result.fsize(0), result.fformat(0), result.get_value(0, 0)))
            doc = b'{"x":123456789012345678.0001,"a":false}'
            result = conn.pgconn.exec_params(b"SELECT $1::jsonb", [b"\x01" + doc if fmt else doc], [3802], [fmt], output)
            check("JSONB", b"SELECT 1", result.command_status)
            observed.append((result.ftype(0), result.fsize(0), result.fformat(0), result.get_value(0, 0)))
    conn.execute("CREATE TABLE wire_rel(k integer, b bytea)")
    conn.execute("INSERT INTO wire_rel VALUES (1, 'a'), (2, 'b')")
    rel_oid = int(conn.execute("SELECT oid FROM pg_class WHERE relname='wire_rel'").fetchone()[0])
    for oid, expected_name in ((1259, b"pg_class"), (rel_oid, b"wire_rel")):
        raw_oid = struct.pack("!I", oid)
        for sql in (b"SELECT $1", b"SELECT $1 FROM wire_rel WHERE k=1", b"SELECT $1::text", b"SELECT $1::text FROM wire_rel WHERE k=1"):
            result = conn.pgconn.exec_params(sql, [raw_oid], [2205], [1], 0)
            check("regclass param", (b"SELECT 1", expected_name), (result.command_status, result.get_value(0, 0)))
            observed.append((sql.decode(), result.ftype(0), result.get_value(0, 0)))
    conn.execute("PREPARE wire_exec(integer) AS SELECT k + $1, b, k, b FROM wire_rel ORDER BY k")
    for binary in (False, True):
        observed.append(("psycopg_execute", binary, conn.execute("EXECUTE wire_exec(6)", binary=binary).fetchall()))
    with socket.fromfd(conn.pgconn.socket, socket.AF_INET, socket.SOCK_STREAM) as raw, raw.makefile("rb") as reader:
        raw.settimeout(4)
        for fmt, lim in (([1, 0, 0, 1], 1), ([1], 0)):
            raw.sendall(
                wire.parse("", "EXECUTE wire_exec(6)")
                + wire.bind("", "", outputs=fmt)
                + wire.describe(b"P", "")
                + wire.execute("", lim) * (3 if lim else 1)
                + wire.message(b"S")
            )
            frames = []
            while True:
                tag, body = wire.receive(reader)
                frames.append((tag, body if tag != b"T" else body[-2:]))
                if tag == b"Z":
                    break
            observed.append(("EXECUTE", fmt, lim, frames))
    return observed


if __name__ == "__main__":
    run(sys.argv[1], exercise)
