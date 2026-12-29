"""Compare scalar conversions and all UUID text/binary format combinations."""
from pathlib import Path
import runpy
import sys

probe = runpy.run_path(str(Path(__file__).parents[1] / "bytea_process.py"))
response = runpy.run_path(str(Path(__file__).with_name("queries.py")))["response"]
reference = []


def exercise(conn):
    observed = []
    for sql in [
        "SELECT (1,NULL) = (1,NULL), (1,NULL) <> (2,NULL), (1,3) >= (1,4), 1=ALL('{}'::int[])",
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
            probe["check"]("UUID", b"SELECT 1", result.command_status)
            observed.append((result.ftype(0), result.fsize(0), result.fformat(0), result.get_value(0, 0)))
    if not reference:
        reference.extend(observed)
    else:
        probe["check"]("scalar wire formats", reference, observed)


if __name__ == "__main__":
    probe["run"](sys.argv[1], exercise, lambda _: None)
