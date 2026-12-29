"""Use the release member listener and the ordinary replicated SQL engine over TCP."""
from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import runpy
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time

import psycopg

observations = runpy.run_path(str(Path(__file__).with_name("register.py")))["observations"]
sql = runpy.run_path(str(Path(__file__).with_name("quorum_sql.py")))
Member, require, SELECT, BASE, PARENT = (sql[k] for k in ("Member", "require", "SELECT", "BASE", "PARENT"))
DATABASE = "02" * 16
HOST = "127.0.0.1"


class Exchange:
    """One deadline from the first byte attempted through the final newline."""

    def __init__(self, traffic):
        self.traffic = traffic
        self.start = time.monotonic()

    def remaining(self):
        remaining = self.start + 10 - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("TCP exchange")
        return remaining

    def read(self, source, label):
        event = dict(source=label, line=None)
        self.traffic.append(event)
        data = bytearray()
        try:
            while True:
                if not select.select([source], [], [], self.remaining())[0]:
                    raise TimeoutError(label)
                chunk = os.read(source.fileno(), 65536)
                data.extend(chunk)
                self.remaining()
                if not chunk:
                    raise AssertionError(("missing newline", label))
                if b"\n" in chunk:
                    require(data.count(b"\n"), 1)
                    require(data.endswith(b"\n"), True)
                    event["line"] = data.decode()
                    return bytes(data)
        except Exception:
            event["elapsed"] = time.monotonic() - self.start
            if data:
                event["prefix_hex"] = data.hex()
            raise

    def send(self, target, label, packet):
        event = dict(destination=label, request=packet.decode(), sent=False)
        self.traffic.append(event)
        target.settimeout(self.remaining())
        target.sendall(packet)
        event["sent"] = True


def voter(stack, root, member, traffic, recover=False, port=0, executable=None):
    directory = root / str(member)
    if not recover:
        directory.mkdir()
    traffic.append(dict(member=member, directory=str(directory), recover=recover, port=port, database=DATABASE))
    process = stack.enter_context(subprocess.Popen([
        executable or sys.argv[2], "member", "recover" if recover else "create", directory, DATABASE,
        str(member), f"{HOST}:{port}",
    ], stdout=subprocess.PIPE))
    stack.callback(stop, process)
    ready = Exchange(traffic).read(process.stdout, f"member {member} startup").decode().split()
    require(ready[:2], ["member", str(member)])
    return process, int(ready[2])


def stop(process):
    if process.poll() is None:
        process.kill()
        require(process.wait(timeout=10), -signal.SIGKILL)


def promote(leader, epoch, member, port, expected="ready"):
    require(leader.send(f"tcp {epoch} {member} {HOST}:{port}"), expected)


def command(text):
    return json.dumps(dict(session=0, branch=0, sql=text))


def query(leader, text, expected):
    reply = leader.send(command(text))
    require(reply if isinstance(expected, str) else json.loads(reply), expected)


def recovered(stack, roots, member, traffic, entries=None, published=None, *, fenced=False):
    """Inspect the original WAL before a new promise can replace its marker."""
    node = Member(stack, roots[member - 1], member, traffic, recover=True)
    vote = json.loads(node.send("inspect"))
    boundary = json.loads(node.send("publication"))
    if entries is not None:
        require(vote["entries"], entries)
        require(boundary, published)
    else:
        require(boundary, len(vote["entries"]))
    if fenced:
        # A pending leader refuses locally, before even starting a probe.
        require(node.send("fresh"), "unavailable")
    traffic.append(dict(recovered=member, epoch=vote["epoch"], entries=len(vote["entries"]), published=boundary))
    node.close()
    return vote["entries"]


def handoff(stack, roots, traffic):
    one, two, three = roots
    leader = Member(stack, one, 1, traffic)
    standby, other = voter(stack, two, 2, traffic)
    witness, port = voter(stack, three, 3, traffic)
    # Even a valid voter is ineligible at the wrong configured address.
    promote(leader, 1, 3, other, "unavailable")
    leader.close()
    leader = Member(stack, one, 1, traffic, recover=True)
    promote(leader, 1, 3, port)
    query(leader, "CREATE TABLE items(id bigint PRIMARY KEY,label text)", ["CREATE TABLE"])
    query(leader, "BEGIN; INSERT INTO items VALUES (1,'one'), (2,'two'); COMMIT",
          ["BEGIN", "INSERT 0 2", "COMMIT"])
    query(leader, "BEGIN; INSERT INTO items VALUES (3,'gone'); ROLLBACK",
          ["BEGIN", "INSERT 0 1", "ROLLBACK"])
    query(leader, SELECT, BASE)
    traffic.append(dict(cut="stop both voters"))
    stop(standby)
    stop(witness)
    recovered(stack, roots, 3, traffic)
    query(leader, SELECT, "unavailable")
    query(leader, "UPDATE items SET label='lost' WHERE id=1", "unavailable")

    witness, port = voter(stack, three, 3, traffic, recover=True, port=port)
    # A restarted voter at the same address reconnects without a new ballot.
    query(leader, SELECT, BASE)
    replacement = Member(stack, two, 2, traffic, recover=True)
    promote(replacement, 2, 3, port)
    query(replacement, SELECT, BASE)
    query(replacement, "UPDATE items SET label='new' WHERE id=1", ["UPDATE 1"])
    query(leader, SELECT, "unavailable")
    query(leader, "UPDATE items SET label='stale' WHERE id=1", "unavailable")
    leader.close()
    stop(witness)
    query(replacement, SELECT, "unavailable")
    replacement.close()

    # Rejoin the former leader. Only 2 has the last acknowledged update.
    _, port = voter(stack, one, 1, traffic, recover=True)
    replacement = Member(stack, two, 2, traffic, recover=True)
    promote(replacement, 2, 1, port)
    query(replacement, SELECT, PARENT)
    replacement.close()
    replacement = Member(stack, two, 2, traffic, recover=True)
    promote(replacement, 3, 1, port)
    query(replacement, SELECT, PARENT)


def check_register(traffic):
    # Project the two committed writes and all successful reads onto id 1.
    # Fenced calls have no result and the rolled-back insert targets id 3.
    completed = [e for e in traffic if "psql" in e and e["status"] == 0]
    writes = [e for e in completed if "write" in e]
    reads = [e for e in completed if e["psql"] == SELECT]
    labels = [e["write"] for e in writes]
    require(labels, ["first", "second"])
    require(len(reads), 5)
    intervals = [(e["start"], e["stop"]) for e in writes + reads]
    values = tuple(labels.index(dict(row.split("|") for row in e["rows"].splitlines())["1"]) + 1
                   for e in reads)
    require(values in observations(intervals, ("ack", "ack")), True)


def refused_login(port):
    """Return the SQLSTATE of a startup refusal, which libpq does not expose."""
    fields = b"user\0postgres\0database\0main\0\0"
    with socket.create_connection((HOST, int(port)), timeout=10) as sock, sock.makefile("rb") as stream:
        sock.sendall(struct.pack("!II", len(fields) + 8, 196608) + fields)
        reply = stream.read()
    require(reply[:1], b"E")
    return next(field[1:] for field in reply[5:].split(b"\0") if field[:1] == b"C")


def sql_server(stack, roots, traffic):
    local = runpy.run_path(str(Path(__file__).with_name("local_process.py")))
    client = local["client"]
    one, two, three = roots
    local["configure"](one)
    (one / "1").mkdir()
    standby, _ = voter(stack, two, 2, traffic)
    witness, port = voter(stack, three, 3, traffic)

    def leader(member, epoch, peer, address, *, refused=False):
        event = dict(leader=member, epoch=epoch, peer=peer, ready=None)
        traffic.append(event)
        sql_port = local["free_port"]()
        args = [sys.argv[2], "leader", "create" if epoch == 1 else "recover",
                roots[member - 1] / str(member), DATABASE, str(member), str(epoch),
                str(peer), f"127.0.0.1:{address}", "--port", str(sql_port)]
        if refused:
            result = subprocess.run(args, env=local["server_env"](), capture_output=True, timeout=10)
            event.update(ready=False, status=result.returncode, error=result.stderr.decode())
            require((result.returncode, result.stderr), (1, b"zerolith: cannot establish WAL majority\n"))
            return
        proc = stack.enter_context(subprocess.Popen(args, env=local["server_env"]()))
        stack.callback(stop, proc)
        deadline = time.monotonic() + 10
        while proc.poll() is None and time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", sql_port), timeout=1):
                    event.update(ready=True)
                    return proc, client["local_dsn"]("127.0.0.1", sql_port)
            except ConnectionRefusedError:
                time.sleep(0.02)
        raise AssertionError(("SQL leader startup", member, proc.poll()))

    def execute(dsn, statement, write=None):
        event = dict(psql=statement, member=1 if dsn == old else 2)
        if write is not None:
            event["write"] = write
        traffic.append(event)
        event["start"] = time.monotonic_ns()
        code, out, err = client["psql"](dsn, statement)
        event.update(stop=time.monotonic_ns(), status=code, rows=out.decode(), error=err.decode())
        return code, out, err

    def check(dsn, statement, expected, write=None):
        require(execute(dsn, statement, write), (0, expected, b""))

    def fenced(dsn, sessions):
        # A session admitted with a majority loses it on the next statement.
        for conn, statement in zip(sessions, (SELECT, "INSERT INTO items VALUES (4,'lost')"), strict=True):
            event = dict(psql=statement, member=1, start=time.monotonic_ns())
            traffic.append(event)
            try:
                conn.execute(statement)
            except psycopg.Error as error:
                event.update(stop=time.monotonic_ns(), status=2, rows="", error=error.sqlstate)
            require((event.get("error"), conn.closed), ("57P03", True))
        # A new login cannot resolve its database without the latest history.
        code, out, err = execute(dsn, SELECT)
        require((code, out, err.endswith(b"FATAL:  WAL majority unavailable\n")), (2, b"", True))
        code = refused_login(psycopg.conninfo.conninfo_to_dict(dsn)["port"]).decode()
        traffic[-1]["error"] = code
        require(code, "57P03")

    original, old = leader(1, 1, 3, port)
    check(old, "CREATE TABLE items (id bigint PRIMARY KEY, label text)", b"CREATE TABLE\n")
    check(old, "BEGIN; INSERT INTO items VALUES (1,'first'),(2,'keep'); COMMIT", b"BEGIN\nINSERT 0 2\nCOMMIT\n", write="first")
    check(old, "BEGIN; INSERT INTO items VALUES (3,'private'); ROLLBACK", b"BEGIN\nINSERT 0 1\nROLLBACK\n")
    committed = b"1|first\n2|keep\n"
    updated = b"1|second\n2|keep\n"
    check(old, SELECT, committed)
    require(standby.poll(), None)
    held = [stack.enter_context(psycopg.connect(old, autocommit=True)) for _ in range(4)]
    stop(standby)
    stop(witness)
    traffic.append(dict(cut="both voters stopped"))
    fenced(old, held[:2])
    committed_entries = recovered(stack, roots, 3, traffic)
    witness, port = voter(stack, three, 3, traffic, recover=True, port=port)
    check(old, SELECT, committed)
    replacement, new = leader(2, 2, 3, port)
    check(new, SELECT, committed)
    check(new, "UPDATE items SET label='second' WHERE id=1", b"UPDATE 1\n", write="second")
    fenced(old, held[2:])
    require(original.poll(), None)
    stop(replacement)
    stop(witness)
    traffic.append(dict(cut="restart after promotion"))
    updated_entries = recovered(stack, roots, 3, traffic)
    require(updated_entries[:-1], committed_entries)
    recovered(stack, roots, 2, traffic, updated_entries, len(updated_entries))
    leader(2, 2, 3, port, refused=True)
    witness, port = voter(stack, three, 3, traffic, recover=True, port=port)
    replacement, new = leader(2, 2, 3, port)
    check(new, SELECT, updated)
    stop(original)
    stop(replacement)
    stop(witness)
    _, port = voter(stack, one, 1, traffic, recover=True)
    replacement, new = leader(2, 3, 1, port)
    check(new, SELECT, updated)
    replacement.terminate()
    require(replacement.wait(timeout=10), 0)
    recovered(stack, roots, 2, traffic, updated_entries, len(updated_entries))
    check_register(traffic)
    print("psql: isolated and superseded leaders returned FATAL 57P03. Recovered 1|second and 2|keep twice.")


def kill_waiter(leader, result, request):
    leader.traffic.append(dict(kill=1, pending=request))
    stop(leader.process)
    require(leader.process.returncode, -signal.SIGKILL)
    try:
        reply = result.result(timeout=10)
    except AssertionError as error:
        require(error.args, (("missing reply", request, ""),))
    else:
        raise AssertionError(("reply from killed leader", reply))


def delayed(stack, roots, traffic):
    # Hold the initial election decision. A duplicate cannot reuse the first challenge.
    leader = Member(stack, roots[0], 1, traffic)
    witness, port = voter(stack, roots[2], 3, traffic)
    with socket.create_server((HOST, 0)) as proxy, ThreadPoolExecutor(1) as pool:
        proxy.settimeout(10)
        request = f"tcp 1 3 {HOST}:{proxy.getsockname()[1]}"
        result = pool.submit(leader.send, request)
        for expected in (b"probe", b"promise", b"follow", b"probe", b"decide"):
            with proxy.accept()[0] as client:
                wire = Exchange(traffic)
                packet = wire.read(client, "leader")
                require(packet.split()[:2], [b"3", expected])
                if expected == b"decide":
                    traffic.append(dict(cut="kill 1 before initial decision"))
                    kill_waiter(leader, result, request)
                    break
                with socket.create_connection((HOST, port), timeout=wire.remaining()) as peer:
                    wire.send(peer, "voter", packet)
                    wire.send(client, "leader", wire.read(peer, "voter"))
    # Keep the ballot, count and nonce intact but change the history digest.
    digest = sha256(b"").hexdigest().encode()
    require(packet.count(digest), 1)
    with socket.create_connection((HOST, port), timeout=10) as peer:
        wire = Exchange(traffic)
        wire.send(peer, "voter", packet.replace(digest, b"0" * len(digest)))
        require(wire.read(peer, "voter"), b"unavailable\n")
    previous = b""
    for _ in range(2):
        with socket.create_connection((HOST, port), timeout=10) as peer:
            wire = Exchange(traffic)
            wire.send(peer, "voter", packet)
            challenge = wire.read(peer, "voter")
            require(challenge.split()[:1], [b"confirm"])
            require(challenge != previous, True)
            if previous:
                wire.send(peer, "voter", previous)
            peer.shutdown(socket.SHUT_WR)
            require(wire.read(peer, "voter"), b"unavailable\n")
            previous = challenge
    stop(witness)
    recovered(stack, roots, 3, traffic, [], None)


@contextmanager
def publication(proxy, upstream, traffic):
    # Forward ordinary COMMIT traffic, including fresh admissions. Stop
    # before delivering the actual publication request to the voter.
    suffix = []
    for _ in range(32):
        with proxy.accept()[0] as client:
            wire = Exchange(traffic)
            packet = wire.read(client, "leader")
            member, op, payload = packet.split(b" ", 2)
            require(member, b"3")
            with socket.create_connection((HOST, upstream), timeout=wire.remaining()) as peer:
                if op == b"follow":
                    suffix.extend(list(b64decode(entry, validate=True)) for entry in json.loads(payload)["suffix"])
                if op == b"decide":
                    decision = json.loads(payload)
                    vote = decision["leader"]
                    require((vote["header"]["entries"], vote["suffix"]), ([], []))
                    if decision["publish"]:
                        yield wire, client, peer, packet, suffix
                        return
                wire.send(peer, "voter", packet)
                response = wire.read(peer, "voter")
                if op in (b"probe", b"follow"):
                    vote = json.loads(response)
                    if op == b"probe":
                        vote = vote["vote"]
                    require((vote["header"]["entries"], vote["suffix"]), ([], []))
                wire.send(client, "leader", response)
                if op == b"decide":
                    require(response.startswith(b"confirm "), True)
                    answer = wire.read(client, "leader")
                    require(answer, response)
                    wire.send(peer, "voter", answer)
                    wire.send(client, "leader", wire.read(peer, "voter"))
    raise AssertionError("no publication")


def replace(stack, roots, traffic, member, port):
    replacement = Member(stack, roots[1], 2, traffic)
    promote(replacement, 2, member, port)
    query(replacement, SELECT, BASE)
    query(replacement, "UPDATE items SET label='new' WHERE id=1", ["UPDATE 1"])
    query(replacement, SELECT, PARENT)


def commit(stack, roots, traffic, cut):
    leader = Member(stack, roots[0], 1, traffic)
    witness, port = voter(stack, roots[2], 3, traffic)
    promote(leader, 1, 3, port)
    query(leader, "CREATE TABLE items(id bigint PRIMARY KEY,label text)", ["CREATE TABLE"])
    query(leader, "BEGIN; INSERT INTO items VALUES (1,'one'), (2,'two')", ["BEGIN", "INSERT 0 2"])
    stop(witness)
    before = recovered(stack, roots, 3, traffic)
    kill_leader = cut in ("delayed-request", "lost-echo", "delayed-echo")
    with socket.create_server((HOST, port)) as proxy, ThreadPoolExecutor(1) as pool:
        proxy.settimeout(10)
        witness, upstream = voter(stack, roots[2], 3, traffic, recover=True)
        request = command("COMMIT")
        result = pool.submit(leader.send, request)
        with publication(proxy, upstream, traffic) as (wire, client, peer, packet, suffix):
            require(len(suffix), 1)
            agreed = before + suffix
            digest = sha256(b"".join(sha256(bytes(entry)).digest() for entry in agreed)).hexdigest()
            prefix = dict(count=len(agreed), digest=digest)
            leader_vote = json.loads(packet.split(b" ", 2)[2])["leader"]
            vote = leader_vote["header"]
            require((leader_vote["log"], leader_vote["suffix"], vote["entries"]), (prefix, [], []))
            traffic.append(dict(cut=cut, before=len(before), agreed=len(agreed)))
            if cut != "delayed-request":
                wire.send(peer, "voter", packet)
                challenge = wire.read(peer, "voter")
                require(challenge.startswith(b"confirm "), True)
                if cut == "closed-exchange":
                    # The challenge can arrive even after 3's restart. Its
                    # original serialized exchange no longer exists.
                    traffic.append(dict(kill=3, pending="confirm"))
                    stop(witness)
                    recovered(stack, roots, 3, traffic, agreed, len(before))
                    witness, new_port = voter(stack, roots[2], 3, traffic, recover=True)
                    replace(stack, roots, traffic, 3, new_port)
                wire.send(client, "leader", challenge)
                answer = wire.read(client, "leader")
                require(answer, challenge)
            if kill_leader:
                kill_waiter(leader, result, request)
                recovered(stack, roots, 1, traffic, agreed, len(before), fenced=True)
                _, new_port = voter(stack, roots[0], 1, traffic, recover=True)
                replace(stack, roots, traffic, 1, new_port)
            if cut == "delayed-request":
                wire.send(peer, "voter", packet)
                require(wire.read(peer, "voter").startswith(b"confirm "), True)
            if cut in ("delayed-request", "lost-echo"):
                peer.shutdown(socket.SHUT_WR)
                require(wire.read(peer, "voter"), b"unavailable\n")
            elif cut != "closed-exchange":
                wire.send(peer, "voter", answer)
                reply = wire.read(peer, "voter")
                header = dict(database=DATABASE, challenge=vote["challenge"], id=3,
                              epoch=1, publish=True, entries=[])
                require(json.loads(reply), dict(header=header, log=prefix))
                if cut == "acknowledged":
                    wire.send(client, "leader", reply)
        if not kill_leader:
            require(result.result(timeout=10), '["COMMIT"]' if cut == "acknowledged" else "unknown")

    stop(witness)
    if cut != "closed-exchange":
        boundary = len(before) if cut in ("delayed-request", "lost-echo") else len(agreed)
        recovered(stack, roots, 3, traffic, agreed, boundary)
    if not kill_leader:
        if cut != "acknowledged":
            _, port = voter(stack, roots[2], 3, traffic, recover=True, port=port)
            query(leader, SELECT, "unavailable")
        leader.close()
        acknowledged = cut == "acknowledged"
        recovered(stack, roots, 1, traffic, agreed, len(agreed) if acknowledged else len(before),
                  fenced=not acknowledged)
        if cut == "lost-reply":
            replacement = Member(stack, roots[1], 2, traffic)
            promote(replacement, 2, 3, port)
            query(replacement, SELECT, BASE)


if __name__ == "__main__":
    target = Path("target/evidence/quorum-tcp.json")
    failure = target.with_name("quorum-tcp-failure.json")
    stores = target.with_name("quorum-tcp-wal")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.unlink(missing_ok=True)
    failure.unlink(missing_ok=True)
    if stores.exists():
        shutil.rmtree(stores)
    runs = {}
    for case in ("handoff", "delayed", "lost-reply", "acknowledged", "delayed-request",
                 "lost-echo", "delayed-echo", "closed-exchange", "psql"):
        traffic = runs[case] = []
        with ExitStack() as directories:
            roots = [Path(directories.enter_context(tempfile.TemporaryDirectory())) for _ in range(3)]
            try:
                with ExitStack() as stack:
                    if case == "handoff":
                        handoff(stack, roots, traffic)
                    elif case == "psql":
                        sql_server(stack, roots, traffic)
                    elif case == "delayed":
                        delayed(stack, roots, traffic)
                    else:
                        commit(stack, roots, traffic, case)
            except Exception as error:
                failure.write_text(json.dumps(dict(schedule=case, error=repr(error), traffic=runs)) + "\n")
                for number, root in enumerate(roots, 1):
                    shutil.copytree(root, stores / str(number))
                raise
    target.write_text(json.dumps(runs) + "\n")
    print("TCP WAL: " + ", ".join(runs) + ".")
