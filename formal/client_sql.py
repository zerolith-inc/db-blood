"""Compare client SQL, output labels, types, SQLSTATEs and session reuse on fresh databases."""
from pathlib import Path
import runpy
import sys
import tempfile

import psycopg
from psycopg.types import TypeInfo
import sqlalchemy as sa
from sqlalchemy.orm import DeclarativeBase, Session, joinedload, relationship

local = runpy.run_path(str(Path(__file__).with_name("local_process.py")))


class Base(DeclarativeBase):
    pass


class Parent(Base):
    __tablename__ = "p"
    id = sa.Column(sa.Integer, primary_key=True)
    name = sa.Column(sa.Text)


class Child(Base):
    __tablename__ = "c"
    id = sa.Column(sa.Integer, primary_key=True)
    pid = sa.Column(sa.ForeignKey("p.id"))
    note = sa.Column(sa.Text)
    parent = relationship(Parent)


# Features outside the local SQL subset. PostgreSQL remains the oracle for
# successful results. Only an explicit unsupported error can stand in for
# one of these observations, never an incorrect answer or an unknown column.
KNOWN_UNSUPPORTED = (
    "SELECT typname, oid FROM pg_type WHERE typname='p'",
    "SELECT extname FROM pg_catalog.pg_extension",
    "SELECT pg_catalog.pg_advisory_lock(1)",
    "SELECT pg_catalog.pg_advisory_unlock(1)",
    "SELECT pg_catalog.pg_advisory_unlock_all()",
    "SELECT relpages, relowner FROM pg_class",
    "SELECT attlen, attstorage FROM pg_attribute",
    "SELECT typcategory FROM pg_type",
    "SELECT connoinherit FROM pg_constraint",
    "SELECT nspowner FROM pg_namespace",
    "SELECT * FROM pg_namespace",
    "SELECT * FROM information_schema.columns",
)


def observe(port):
    kw = dict(host=local["HOST"], port=port, user="postgres", dbname="main")
    observations = {}
    with psycopg.connect(**kw, autocommit=True, prepare_threshold=None) as conn:
        def query(sql, *params):
            cur = conn.execute(sql, params or None)
            observations[len(observations), sql] = (
                cur.statusmessage, [(f.name, f.type_code) for f in cur.description or ()],
                cur.fetchall() if cur.description else None,
            )

        def error(sql, expected):
            try:
                query(sql)
            except psycopg.Error as exc:
                assert exc.sqlstate == expected, (sql, exc)
                observations[len(observations), sql] = exc.sqlstate
            else:
                raise AssertionError(sql)

        query("CREATE TABLE p(id integer PRIMARY KEY, name text UNIQUE)")
        query("CREATE TABLE c(id integer PRIMARY KEY, pid integer REFERENCES p(id), note text)")
        query("INSERT INTO p VALUES (1,'zeta'), (2,'alpha')")
        query("INSERT INTO c VALUES (10,1,'a'), (11,2,'b'), (12,NULL,NULL)")
        query("SELECT p.name AS note FROM c JOIN p ON c.pid=p.id ORDER BY note LIMIT 1")
        query("SELECT c.id, p.name AS label FROM c LEFT JOIN p ON c.pid=p.id ORDER BY label")
        query("SELECT c.pid AS id, p.name FROM c JOIN p ON c.pid=p.id ORDER BY id")
        error("SELECT p.name FROM c JOIN p ON c.pid=p.id ORDER BY id", "42702")
        query("SELECT c.id AS cid, p.name FROM c LEFT JOIN p ON c.pid=p.id WHERE p.name IS NULL")
        query("SELECT note AS id FROM c WHERE id IN (%s,%s,NULL) ORDER BY id DESC", 10, 11)
        query("UPDATE c SET note=%s, pid=%s WHERE id=%s", "changed", 2, 10)
        query("SELECT c.id AS c_id, c.pid AS c_pid, c.note AS c_note FROM c WHERE note IS NOT NULL ORDER BY c_id")
        query("SELECT current_database()")
        query("SELECT to_regtype('int')::oid, to_regtype('char')::oid, to_regtype('float')::oid")
        query("SELECT 1 AS one")
        query("SELECT count(*) AS n FROM c")
        query("SELECT attname, attnum, atttypid FROM pg_attribute WHERE attrelid='c'::regclass AND attnum < 0 ORDER BY attnum")
        query("SELECT oid, relname FROM pg_catalog.pg_class WHERE oid=1259")
        query("SELECT attname FROM pg_attribute WHERE attrelid='pg_class'::regclass AND attnum=2")
        query("SELECT typname, typinput FROM pg_type WHERE typname IN ('int4','int2','text','bool','oid') ORDER BY typinput")
        for name in ("int int4 integer smallint int2 bigint int8 float float8 real float4 decimal dec numeric "
                     'char character bpchar "char" varchar bool boolean').split() + ["double precision", "character varying"]:
            observations[name] = TypeInfo.fetch(conn, name).oid
        query("CREATE TABLE flags(id integer PRIMARY KEY, b boolean, v varchar(3))")
        query("INSERT INTO flags VALUES (1,true,'猫猫猫'),(2,false,NULL)")
        error("INSERT INTO flags VALUES (3,true,'long')", "22001")
        error("UPDATE flags SET b=false,v='too long' WHERE id=1", "22001")
        error("UPDATE flags SET v='1',v='2'", "42601")
        # PostgreSQL folds the custom plan's parameter casts at Bind. A
        # generic plan evaluates target expressions only for matching rows.
        for target, oid, value in (("id", 20, b"99999999999"), ("v", 1043, b"long")):
            name = target.encode()
            sql = f"UPDATE flags SET b=$1, {target}=$2 WHERE id=$3"
            raw = conn.pgconn
            assert raw.prepare(name, sql.encode(), [16, oid, 23]).status == psycopg.pq.ExecStatus.COMMAND_OK
            for _ in range(6):
                assert raw.exec_prepared(name, [b"t", b"1", b"99"]).command_status == b"UPDATE 0"
            assert raw.exec_prepared(name, [b"t", value, b"99"]).command_status == b"UPDATE 0"
            hit = raw.exec_prepared(name, [b"t", value, b"1"])
            assert hit.error_field(psycopg.pq.DiagnosticField.SQLSTATE) == (b"22003" if oid == 20 else b"22001")
        query("CREATE INDEX ix ON flags(v)")
        error("DROP TABLE ix", "42809")
        query("BEGIN")
        query("DROP TABLE flags")
        query("ROLLBACK")
        query("SELECT b,v FROM flags ORDER BY id")
        query("SELECT v AS caption FROM flags WHERE b=%s", True)
        query("SELECT id AS label, id AS label FROM c ORDER BY label")
        error("SELECT id AS label, pid AS label FROM c ORDER BY label", "42702")
        query("SELECT p.name AS note FROM c JOIN p ON c.pid=p.id ORDER BY c.note LIMIT 1")
        query("SELECT * FROM information_schema.tables WHERE table_name='flags'")
        query("SELECT column_name, ordinal_position, data_type, is_nullable, character_maximum_length "
              "FROM information_schema.columns WHERE table_name='flags' ORDER BY ordinal_position")
        engine = sa.create_engine("postgresql+psycopg://", connect_args=kw)
        try:
            observations["indexes"] = sa.inspect(engine).get_indexes("p")
            observations["columns"] = [col["name"] for col in sa.inspect(engine).get_columns("c")]
            with Session(engine) as session:
                item = session.get(Child, 10)
                observations["lazy"] = item.parent.name
                item.pid, item.note = 1, "after commit"
                session.commit()
                observations["reload"] = (item.pid, item.note)
            with Session(engine) as session:
                observations["joined"] = session.get(Child, 10, options=[joinedload(Child.parent)]).parent.name
        finally:
            engine.dispose()
        assert conn.pgconn.prepare(b"named", b"SELECT id FROM p").status == psycopg.pq.ExecStatus.COMMAND_OK
        query("DEALLOCATE named")
        error("DEALLOCATE named", "26000")
        assert conn.pgconn.prepare(b"second", b"SELECT id FROM p").status == psycopg.pq.ExecStatus.COMMAND_OK
        query("DEALLOCATE ALL")
        error("DEALLOCATE second", "26000")
        for sql in KNOWN_UNSUPPORTED:
            try:
                query(sql)
            except psycopg.errors.FeatureNotSupported:
                observations[len(observations), sql] = "0A000"
        error("SELECT nonexistent FROM pg_class", "42703")
        error("SELECT nonexistent FROM information_schema.columns", "42703")
        error("DROP TABLE absent.t", "3F000")
        error("DROP TABLE pg_catalog.pg_class", "42501")
        query("CREATE INDEX flags_text ON flags(v text_pattern_ops)")
        query("CREATE INDEX flags_varchar ON flags(v varchar_pattern_ops)")
        query("SELECT indisready, indnatts, indimmediate, indisexclusion, indislive, indcheckxmin "
              "FROM pg_index WHERE indexrelid='flags_varchar'::regclass")
        query("SELECT pg_get_indexdef('flags_varchar'::regclass), pg_get_indexdef('flags_text'::regclass)")
        query("SELECT c.id FROM c LEFT JOIN p ON c.pid=p.id WHERE p.ctid IS NULL")
        query("SELECT to_regtype('double  precision'), to_regtype('nchar'), to_regtype('national character varying')")
        query("BEGIN")
        query("SAVEPOINT before_drop")
        query("DROP TABLE flags")
        query("CREATE TABLE flags(id serial PRIMARY KEY, v text)")
        query("INSERT INTO flags(v) VALUES ('new') RETURNING id")
        query("ROLLBACK TO before_drop")
        query("SELECT id, v FROM flags ORDER BY id")
        query("COMMIT")
        query("BEGIN")
        query("CREATE TABLE reused(id integer PRIMARY KEY)")
        query("INSERT INTO reused VALUES (1)")
        oid = conn.execute("SELECT oid FROM pg_class WHERE relname='reused'").fetchone()
        query("DROP TABLE reused")
        query("CREATE TABLE reused(id integer PRIMARY KEY)")
        assert oid and oid != conn.execute("SELECT oid FROM pg_class WHERE relname='reused'").fetchone()
        query("INSERT INTO reused VALUES (1)")
        query("COMMIT")
        query("SELECT * FROM reused")
        error("DROP TABLE p", "2BP01")
        query("CREATE TABLE deferred_fk(id integer PRIMARY KEY, pid integer)")
        query("ALTER TABLE deferred_fk ADD CONSTRAINT fk FOREIGN KEY (pid) REFERENCES p(id) DEFERRABLE INITIALLY DEFERRED")
        query("BEGIN")
        query("INSERT INTO deferred_fk VALUES (1,1)")
        query("DROP TABLE reused")
        error("DROP TABLE deferred_fk", "55006")
        query("ROLLBACK")
        query("DROP TABLE deferred_fk")
        query("DROP TABLE c")
        query("DROP TABLE IF EXISTS c")
        query("DROP TABLE p")
        query("CREATE TABLE p(id integer PRIMARY KEY)")
        query("SELECT * FROM p")
    with psycopg.connect(**kw) as pooled:
        for _ in range(6):
            pooled.execute("SELECT id FROM p WHERE id=%s", (1,)).fetchall()
        pooled.rollback()
        observations["reuse"] = pooled.execute("SELECT id FROM p").fetchall()
    with psycopg.connect(**kw, autocommit=True) as many:
        for i in range(105):
            many.execute(f"CREATE TABLE wide{i}(id integer PRIMARY KEY, a text UNIQUE, b text, c bigint, "
                         "d bigint, e text, f text, g text)")
    engine = sa.create_engine("postgresql+psycopg://", connect_args=kw)
    try:
        inspector = sa.inspect(engine)
        observations["wide columns"] = [col["name"] for col in inspector.get_columns("wide0")]
        observations["wide keys"] = inspector.get_foreign_keys("wide0")
        with engine.connect() as connection:
            for join in ("JOIN", "LEFT JOIN"):
                observations[join] = connection.exec_driver_sql(
                    f"SELECT t.relname, x.relname FROM pg_class t {join} pg_class x "
                    "ON t.relnamespace=x.relnamespace WHERE t.relname='wide0' AND x.relname='wide1'"
                ).all()
    finally:
        engine.dispose()
    return observations


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        local["configure"](root)
        ref = local["free_port"]()
        with local["postgres_reference"](root, ref):
            expected = observe(ref)
            print(f"PostgreSQL 18.7 recorded {len(expected)} observations", flush=True)
        port = local["free_port"]()
        if sys.argv[1:] == ["--calibrate"]:
            candidate = root / "candidate"
            candidate.mkdir()
            local["configure"](candidate)
            server = local["postgres_reference"](candidate, port)
        else:
            server = local["running"](sys.argv[1], root / "db", port)
        with server:
            actual = observe(port)
        assert actual.keys() == expected.keys()
        unsupported = 0
        for key, value in expected.items():
            if isinstance(key, tuple) and key[1] in KNOWN_UNSUPPORTED:
                assert value != "0A000" and value[2], key
                if actual[key] == "0A000":
                    unsupported += 1
                    print("Unsupported:", key[1])
                    continue
            assert actual[key] == value, (key, value, actual[key])
        print(f"Client SQL: {len(expected) - unsupported} observations matched PostgreSQL 18.7, "
              f"{unsupported} known unsupported queries.")
