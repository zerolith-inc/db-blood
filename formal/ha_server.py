"""Fence a live SQL leader during S3 transfer and lose all three member disks."""
from contextlib import ExitStack
from functools import partial
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
from threading import Event
import time

import psycopg

HERE = Path(__file__).resolve().parent
tcp = runpy.run_path(str(HERE / "quorum_tcp.py"))
single = runpy.run_path(str(HERE / "single_server.py"))
local, s3, compare = (single[k] for k in ("local", "s3", "compare"))
database, stop, voter = (tcp[k] for k in ("DATABASE", "stop", "voter"))
binary = sys.argv[1]
voter = partial(voter, executable=binary)


def run(root, port, stack):
    local["configure"](root)
    dirs = [root / str(n) for n in range(1, 4)]
    for path in dirs:
        path.mkdir(mode=0o700)
    one, two, three = dirs
    (one / "1").mkdir(mode=0o700)
    log = []
    standby, _ = voter(stack, two, 2, log)
    witness, address = voter(stack, three, 3, log)
    args = [*single["endpoint"](port), "--database-id", database]
    status = [binary, "status", "--profile", "ha_s3", *args]
    selector = root / f"store/zdb/database-v2/{database}/selected-v2"

    def leader(member, epoch, remote, refuse=False):
        sql_port = local["free_port"]()
        command = [binary, "leader", "create" if epoch == 1 else "recover",
                   dirs[member-1] / str(member), database, str(member), str(epoch),
                   "3", f"127.0.0.1:{address}", "--port", str(sql_port),
                   "--profile", "ha_s3", *single["endpoint"](remote)]
        if refuse:
            result = subprocess.run(command, capture_output=True, env=local["server_env"](), timeout=10)
            compare("leader cannot restart alone", (result.returncode, result.stderr),
                    (1, b"zerolith: cannot establish WAL majority\n"))
            return
        proc = stack.enter_context(subprocess.Popen(command, env=local["server_env"]()))
        stack.callback(stop, proc)
        dsn = local["client"]["local_dsn"](local["HOST"], sql_port)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and proc.poll() is None:
            try:
                psycopg.connect(dsn, password="wrong", connect_timeout=2)
            except psycopg.OperationalError as err:
                if "authentication failed" in str(err):
                    return proc, dsn
                time.sleep(0.02)
                continue
            raise AssertionError("admitted a stale credential")
        raise AssertionError(("ha_s3 SQL startup", proc.poll()))

    def rows(dsn, count):
        with psycopg.connect(dsn, autocommit=True) as conn:
            single["sql_rows"](conn, count)

    def fenced(dsn):
        for sql in (tcp["SELECT"], "INSERT INTO items VALUES (9,'lost')"):
            code, out, err = local["client"]["psql"](dsn, sql)
            compare("no majority", (code, out, err.splitlines()[:1]), (2, b"", [b"FATAL:  57P03"]))

    def published(position):
        single["wait_for"](lambda: selector.exists() and
                           int.from_bytes(selector.read_bytes()[28:36], "little") == position,
                           f"missing external position {position}")
        token = selector.read_bytes()[-32:].hex()
        compare("verified external point", subprocess.check_output(status, text=True, timeout=10),
                f"profile=ha_s3 database={database} external={position} token={token}\n")
        return token

    pending, resume, pause = Event(), Event(), Event()

    def delay(request, reply):
        if pause.is_set() and request.command == "PUT" and "/v2-" in request.path and reply.status == 200:
            pending.set()
            return resume.wait(10)
        return True

    with s3["forwarding"](port, delay) as relay:
        try:
            original, old = leader(1, 1, relay)
            with psycopg.connect(old, autocommit=True) as conn:
                conn.execute("CREATE TABLE items(id bigint PRIMARY KEY, label text)")
                single["insert"](conn, 1)
                stale = published(2)
                pause.set()
                single["insert"](conn, 2)
                if not pending.wait(5):
                    raise AssertionError("no held immutable PUT")
                single["insert"](conn, 3)
                single["sql_rows"](conn, 3)
                compare("previous root during upload", published(2), stale)
            stop(standby)
            stop(witness)
            fenced(old)
            leader(2, 2, port, refuse=True)
            witness, address = voter(stack, three, 3, log, recover=True, port=address)
            replacement, new = leader(2, 2, port)
            rows(new, 3)  # First SQL after election, before any additional write.
            fenced(old)
            with psycopg.connect(new, autocommit=True) as conn:
                single["insert"](conn, 4)
            token = published(5)
        finally:
            resume.set()
        stop(original)
    stop(replacement)
    stop(witness)
    witness, address = voter(stack, three, 3, log, recover=True, port=address)
    restarted, new = leader(2, 3, local["free_port"]())
    rows(new, 4)
    with psycopg.connect(new, autocommit=True) as conn:
        single["insert"](conn, 5)
    rows(new, 5)
    stop(restarted)
    stop(witness)
    for path in dirs:
        shutil.rmtree(path)
    compare("unarchived suffix excluded", published(5), token)
    target = root / "isolated"
    target.mkdir(mode=0o700)
    restore = [binary, "restore", *args, "--data-dir", target, "--token", token]
    single["reject"]([*restore[:-1], stale])
    wal = selector.parent / ("v2-" + selector.read_bytes()[108:140].hex())
    data = wal.read_bytes()
    wal.unlink()
    single["reject"](status)
    single["reject"](restore)
    compare("no incomplete restore", list(target.iterdir()), [])
    wal.write_bytes(data)
    compare("restore", subprocess.check_output(restore, text=True, timeout=10), "restored 5\n")
    with single["running"](target, port) as (_, conn):
        single["sql_rows"](conn, 4)
    print("Resident ha_s3: 3 members, paused PUT, fenced leader, immediate reads, restart, disk loss, restore 5.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        root = Path(tmp)
        (root / "store/zdb").mkdir(parents=True)
        port, _ = stack.enter_context(s3["server"](root, writable=True))
        run(root, port, stack)
