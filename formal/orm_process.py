"""Run the native ORM migrations and independent observers on clean loopback databases."""
import os
from pathlib import Path
import runpy
import sys
import tempfile
from urllib.parse import quote

import psycopg

local = runpy.run_path(str(Path(__file__).with_name("local_process.py")))
orm = runpy.run_path(str(Path(__file__).with_name("postgres") / "orm.py"))


def exercise(name, project, port, database, password):
    orm["prepare"](project)
    host = local["HOST"]
    url = f"postgresql://postgres:{quote(password, safe='')}@{host}:{port}/{quote(database, safe='')}?sslmode=disable"
    orm["workload"](name, project, host, port, database, url)
    with psycopg.connect(host=host, port=port, user="postgres", dbname=database) as observer:
        orm["inspect_tables"](name, observer)


def compare(name, reference_port, target_port, database="main"):
    """Use a clean reference main and a fresh main or branch from the same test fixture."""
    password = Path(os.environ["PGPASSFILE"]).read_text().strip().rsplit(":", 1)[1]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        exercise(name, root / "reference", reference_port, "main", password)
        print(f"{name}: PostgreSQL 18.7 passed", flush=True)
        exercise(name, root / "target", target_port, database, password)
        if database != "main":
            with psycopg.connect(host=local["HOST"], port=target_port, user="postgres",
                                 dbname="main", autocommit=True) as parent:
                for table in ("authors", "books"):
                    try:
                        parent.execute(f"SELECT * FROM {table}")
                    except psycopg.errors.UndefinedTable:
                        continue
                    raise AssertionError((name, "migration leaked to main", table))
        print(f"{name}: Blood passed", flush=True)


def main(executable):
    for key in list(os.environ):
        if key.startswith("PG"):
            del os.environ[key]
    failures = []
    for name in orm["CLIENTS"]:
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            root = Path(tmp)
            local["configure"](root)
            reference = local["free_port"]()
            with local["postgres_reference"](root, reference):
                target = local["free_port"]()
                with local["running"](executable, root / "db", target):
                    try:
                        compare(name, reference, target)
                    except Exception as error:
                        error.add_note(name)
                        failures.append(error)
    if failures:
        raise ExceptionGroup("ORM comparison failures", failures)


if __name__ == "__main__":
    main(sys.argv[1])
