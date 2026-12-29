"""Compare emitted SQL from real clients on isolated PostgreSQL databases."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

import psycopg
from psycopg import sql


SOURCE = Path(__file__).with_name("orm")
CLIENTS = {
    "sqlalchemy": ["python3", "-I", "sqlalchemy_case.py"],
    "django": ["python3", "-I", "django_case.py"],
    "active_record": ["ruby", "active_record.rb"],
    "drizzle": ["node", "drizzle_case.cjs"],
    "prisma": ["node", "prisma_case.cjs"],
}


def check_reference_actions(name, observer):
    # Compare database behavior independently of ORM-side cascade handling.
    deferred = name == "django"
    actions = ("c", "r") if name == "prisma" else ("a", "a")
    metadata = observer.execute("""
        SELECT condeferrable, condeferred, confupdtype, confdeltype
        FROM pg_constraint WHERE conrelid='books'::regclass AND contype='f'
    """).fetchall()
    if metadata != [(deferred, deferred, *actions)]:
        raise AssertionError((name, "unexpected foreign key", metadata))
    for operation in ("UPDATE authors SET id=2 WHERE id=1", "DELETE FROM authors WHERE id=1"):
        with observer.transaction(force_rollback=True):
            observer.execute("INSERT INTO authors(id,name) VALUES (1,'ivy')")
            observer.execute("INSERT INTO books(id,author_id) VALUES (10,1)")
            stage = "statement"
            try:
                cursor = observer.execute(operation)
                if cursor.rowcount != 1:
                    raise AssertionError((name, operation, cursor.rowcount))
                stage = "constraint check"
                observer.execute("SET CONSTRAINTS ALL IMMEDIATE")
            except psycopg.Error as error:
                expected = "23001" if name == "prisma" else "23503"
                if (name == "prisma" and operation.startswith("UPDATE")
                        or stage != ("constraint check" if deferred else "statement")
                        or error.sqlstate != expected or error.diag.table_name != "books"):
                    raise AssertionError((name, operation, stage, error.sqlstate)) from error
            else:
                if name != "prisma" or not operation.startswith("UPDATE"):
                    raise AssertionError((name, operation, "missing foreign key violation"))
                rows = observer.execute("SELECT id,author_id FROM books").fetchall()
                if rows != [(10, 2)]:
                    raise AssertionError((name, "expected cascade", rows))


def run_client(name, admin, socket, project, *, capture=True):
    database = "orm_" + name
    ident = sql.Identifier(database)
    admin.execute(sql.SQL("CREATE DATABASE {}").format(ident))
    if capture:
        admin.execute(sql.SQL("ALTER DATABASE {} SET log_statement='all'").format(ident))
    url = f"postgresql://postgres@localhost:5432/{database}?host={socket}"
    workload(name, project, str(socket), 5432, database, url)
    # Verify stored metadata independently. Keep observer statements out of client traces.
    if capture:
        admin.execute(sql.SQL("ALTER DATABASE {} RESET log_statement").format(ident))
    with psycopg.connect(host=str(socket), dbname=database, application_name="zdb_orm_observer") as observer:
        return inspect_tables(name, observer)


def workload(name, project, host, port, database, url):
    env = dict(os.environ, PGHOST=host, PGPORT=str(port), PGUSER="postgres",
               PGDATABASE=database, CHECKPOINT_DISABLE="1", HOME=str(project),
               PRISMA_GENERATE_SKIP_AUTOINSTALL="1", DATABASE_URL=url)

    def run(args, **kwargs):
        subprocess.run(args, check=True, env=env, cwd=project, timeout=45, **kwargs)

    if name == "prisma":
        run(["prisma", "generate"])
        with (project / "migration.sql").open("w") as script:
            run(["prisma", "migrate", "diff", "--from-empty", "--to-schema",
                 "schema.prisma", "--script"], stdout=script)
        run(["prisma", "db", "execute", "--file", "migration.sql"])
    run(CLIENTS[name])


def inspect_tables(name, observer):
    row = observer.execute("""
        SELECT (SELECT count(*) FROM authors), (SELECT count(*) FROM books),
               EXISTS (SELECT FROM pg_index WHERE indrelid = 'authors'::regclass
                       AND indisunique AND indisvalid AND indpred IS NULL
                       AND indnkeyatts = 1 AND indkey[0] = (SELECT attnum FROM pg_attribute
                       WHERE attrelid = 'authors'::regclass AND attname = 'name')),
               EXISTS (SELECT FROM pg_constraint WHERE conrelid = 'books'::regclass
                       AND contype='f' AND confrelid='authors'::regclass AND convalidated
                       AND conkey = ARRAY[(SELECT attnum FROM pg_attribute
                           WHERE attrelid='books'::regclass AND attname='author_id')]
                       AND confkey = ARRAY[(SELECT attnum FROM pg_attribute
                           WHERE attrelid='authors'::regclass AND attname='id')]),
               (SELECT NOT attnotnull FROM pg_attribute
                WHERE attrelid='books'::regclass AND attname='note')
    """).fetchone()
    if row != (0, 0, True, True, True):
        raise AssertionError((observer.info.dbname, row))
    check_reference_actions(name, observer)
    return observer.execute("SELECT 'public.authors'::regclass::oid").fetchone()[0]


def records(admin, socket):
    # Wait for a sentinel behind all client statements in the logging collector's pipe.
    path = socket / "data" / admin.execute("SELECT pg_current_logfile('jsonlog')").fetchone()[0]
    admin.execute("DO $$ BEGIN RAISE LOG 'end of ORM fixtures'; END $$")
    deadline = time.monotonic() + 10
    with path.open() as log:
        partial = ""
        while time.monotonic() < deadline:
            part = log.readline()
            if not part:
                time.sleep(0.01)
                continue
            partial += part
            if not partial.endswith("\n"):
                continue
            entry = json.loads(partial)
            partial = ""
            if entry["message"] == "end of ORM fixtures" and entry["pid"] == admin.info.backend_pid:
                return
            if (entry.get("dbname", "").startswith("orm_")
                    and entry.get("application_name") != "zdb_orm_observer"):
                yield entry
    raise AssertionError("missing PostgreSQL log sentinel")


def prepare(project):
    shutil.copytree(SOURCE, project)
    (project / "node_modules").symlink_to(os.environ["ZDB_ORM_MODULES"])


def observe(*, capture=True):
    socket = Path(os.environ["ZDB_REFERENCE_SOCKET"])
    project = socket / "clients"
    prepare(project)
    clients = {name: {} for name in CLIENTS}
    traces = {name: [] for name in CLIENTS}
    with psycopg.connect(host=str(socket), dbname="postgres", autocommit=True) as admin:
        authors = {name: run_client(name, admin, socket, project, capture=capture) for name in CLIENTS}
        if not capture:
            return sorted(authors)
        for entry in records(admin, socket):
            name = entry["dbname"][4:]
            message = entry["message"]
            if entry["error_severity"] == "ERROR":
                statement = {"error": entry["state_code"]}
            elif message.startswith(("statement: ", "execute ")):
                statement = {"sql": message, **({"bind": entry["detail"]} if "detail" in entry else {})}
            else:
                continue
            # Only the reflected table OID in this SQLAlchemy query is cluster-specific.
            if name == "sqlalchemy" and "WHERE con.conrelid IN ($3)" in message:
                oid = f"$3 = '{authors[name]}'"
                if not statement["bind"].endswith(oid):
                    raise AssertionError(("reflected a different relation", statement))
                statement["bind"] = statement["bind"].removesuffix(oid) + "$3 = '<public.authors>'"
            sessions = clients[name]
            session = sessions.setdefault(entry["session_id"], len(sessions) + 1)
            traces[name].append({"session": session, **statement})
    return traces


def check(traces):
    for name, actual in traces.items():
        path = SOURCE / (name + ".jsonl")
        expected = [json.loads(line) for line in path.read_text().splitlines()]
        for line, (before, after) in enumerate(zip(expected, actual, strict=True), 1):
            if before != after:
                raise AssertionError(f"{path}:{line}\nexpected {before}\nobserved {after}")
        if [r["error"] for r in actual if "error" in r] != ["23505"]:
            raise AssertionError((name, "expected one unique violation"))
        error = next(i for i, r in enumerate(actual) if "error" in r)
        failing = actual[error]["session"]
        later = actual[error+1:]
        if not any(r["session"] == failing and "ROLLBACK" in r["sql"].upper() for r in later):
            raise AssertionError((name, "missing rollback on failed connection"))
        if not any(r["session"] > failing and "SELECT" in r["sql"].upper()
                   and "books" in r["sql"] for r in later):
            raise AssertionError((name, "missing read on a fresh connection"))
        print(f"{name}: matched {len(actual)} PostgreSQL statements and errors.")


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["--workloads"]:
        print(json.dumps(observe(capture=False)))
    else:
        check(observe())
