"""Compare pgJDBC DatabaseMetaData on the two disposable servers."""
from pathlib import Path
import runpy
import shlex
import shutil
import subprocess
import sys

probe = runpy.run_path(str(Path(__file__).parents[1] / "bytea_process.py"))
# Use the JDK and driver class path pinned by the repository's Nix shell.
launcher = shlex.split(Path(shutil.which("jdbc-pool")).read_text().split("exec ", 1)[1])
reference = {}


def readback(conn):
    cmd = launcher[:launcher.index("JdbcPool")]
    output = subprocess.check_output(
        [*cmd, str(Path(__file__).with_name("Metadata.java")), str(conn.info.port)], text=True)
    result = dict(line.split(" ", 1) for line in output.splitlines())
    probe["check"]("metadata methods", 8, len(result))
    # Keep getCatalogs in the same whole-result comparison as the other calls.
    probe["check"]("getCatalogs", "[[main], [postgres], [template1]]", result["catalogs"])
    if not reference:
        if any(value == "[]" for value in result.values()):
            raise AssertionError(result)
        reference.update(result)
    else:
        probe["check"]("pgJDBC metadata", reference, result)
        print("8/8 driver calls identical")


def exercise(conn):
    conn.execute("CREATE TABLE parent(id integer PRIMARY KEY)")
    conn.execute("CREATE TABLE child(id integer PRIMARY KEY, pid integer REFERENCES parent(id))")
    readback(conn)


if __name__ == "__main__":
    probe["run"](sys.argv[1], exercise, lambda _: None)
