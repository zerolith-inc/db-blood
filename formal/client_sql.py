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


def observe(port, reference):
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
        for sql in ("SELECT typname, oid FROM pg_type WHERE typname='p'",
                    "SELECT extname FROM pg_catalog.pg_extension",
                    "SELECT pg_catalog.pg_advisory_lock(1)"):
            if reference:
                assert conn.execute(sql).fetchall()
            else:
                try:
                    conn.execute(sql)
                except psycopg.errors.FeatureNotSupported:
                    continue
                raise AssertionError(sql)
        error("DROP TABLE p", "2BP01")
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
    return observations


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        local["configure"](root)
        ref = local["free_port"]()
        with local["postgres_reference"](root, ref):
            expected = observe(ref, True)
            print(f"PostgreSQL 18.7 recorded {len(expected)} observations", flush=True)
        port = local["free_port"]()
        with local["running"](sys.argv[1], root / "db", port):
            actual = observe(port, False)
        assert actual.keys() == expected.keys()
        for key, value in expected.items():
            assert actual[key] == value, (key, value, actual[key])
        print("Client SQL matched PostgreSQL 18.7")
