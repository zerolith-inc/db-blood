"""Use the release member listener and the ordinary replicated SQL engine over TCP."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
from pathlib import Path
import runpy
import select
import signal
import socket
import subprocess
import sys
import tempfile
import time

sql = runpy.run_path(str(Path(__file__).with_name("quorum_sql.py")))
Member, require, SELECT, BASE, PARENT = (sql[k] for k in ("Member", "require", "SELECT", "BASE", "PARENT"))
DATABASE = "02" * 16


def voter(stack, root, member, recover=False, port=0):
    directory = root / str(member)
    if not recover:
        directory.mkdir()
    process = stack.enter_context(subprocess.Popen([
        sys.argv[2], "member", "recover" if recover else "create", directory, DATABASE,
        str(member), f"127.0.0.1:{port}",
    ], stdout=subprocess.PIPE))
    stack.callback(stop, process)
    if not select.select([process.stdout], [], [], 10)[0]:
        raise TimeoutError("member startup")
    ready = process.stdout.readline().decode().split()
    require(ready[:2], ["member", str(member)])
    return process, int(ready[2])


def stop(process):
    if process.poll() is None:
        process.kill()
        require(process.wait(timeout=10), -signal.SIGKILL)


def promote(leader, epoch, member, port, expected="ready"):
    require(leader.send(f"tcp {epoch} {member} 127.0.0.1:{port}"), expected)


def query(leader, text, expected):
    reply = leader.send(json.dumps(dict(session=0, branch=0, sql=text)))
    require(reply if isinstance(expected, str) else json.loads(reply), expected)


def handoff(stack, roots):
    one, two, three = roots
    leader = Member(stack, one, 1, [])
    standby, other = voter(stack, two, 2)
    witness, port = voter(stack, three, 3)
    # Even a valid voter is ineligible at the wrong configured address.
    promote(leader, 1, 3, other, "unavailable")
    leader.close()
    leader = Member(stack, one, 1, [], recover=True)
    promote(leader, 1, 3, port)
    query(leader, "CREATE TABLE items(id bigint PRIMARY KEY,label text)", ["CREATE TABLE"])
    query(leader, "BEGIN; INSERT INTO items VALUES (1,'one'), (2,'two'); COMMIT",
          ["BEGIN", "INSERT 0 2", "COMMIT"])
    query(leader, "BEGIN; INSERT INTO items VALUES (3,'gone'); ROLLBACK",
          ["BEGIN", "INSERT 0 1", "ROLLBACK"])
    query(leader, SELECT, BASE)
    stop(standby)
    stop(witness)
    query(leader, SELECT, "unavailable")
    query(leader, "UPDATE items SET label='lost' WHERE id=1", "unavailable")

    witness, port = voter(stack, three, 3, recover=True, port=port)
    # A restarted voter at the same address reconnects without a new ballot.
    query(leader, SELECT, BASE)
    replacement = Member(stack, two, 2, [], recover=True)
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
    _, port = voter(stack, one, 1, recover=True)
    replacement = Member(stack, two, 2, [], recover=True)
    promote(replacement, 2, 1, port)
    query(replacement, SELECT, PARENT)
    replacement.close()
    replacement = Member(stack, two, 2, [], recover=True)
    promote(replacement, 3, 1, port)
    query(replacement, SELECT, PARENT)


def sql_server(stack, roots):
    local = runpy.run_path(str(Path(__file__).with_name("local_process.py")))
    client = local["client"]
    one, two, three = roots
    local["configure"](one)
    (one / "1").mkdir()
    standby, _ = voter(stack, two, 2)
    witness, port = voter(stack, three, 3)

    def leader(member, epoch, peer, address, *, refused=False):
        sql_port = local["free_port"]()
        args = [sys.argv[2], "leader", "create" if epoch == 1 else "recover",
                roots[member - 1] / str(member), DATABASE, str(member), str(epoch),
                str(peer), f"127.0.0.1:{address}", "--port", str(sql_port)]
        if refused:
            result = subprocess.run(args, env=local["server_env"](), capture_output=True, timeout=10)
            require((result.returncode, result.stderr), (1, b"zerolith: cannot establish WAL majority\n"))
            return
        proc = stack.enter_context(subprocess.Popen(args, env=local["server_env"]()))
        stack.callback(stop, proc)
        deadline = time.monotonic() + 10
        while proc.poll() is None and time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", sql_port), timeout=1):
                    return proc, client["local_dsn"]("127.0.0.1", sql_port)
            except ConnectionRefusedError:
                time.sleep(0.02)
        raise AssertionError(("SQL leader startup", member, proc.poll()))

    def check(dsn, statement, expected):
        require(client["psql"](dsn, statement), (0, expected, b""))

    def fenced(dsn):
        for statement in (SELECT, "INSERT INTO items VALUES (4,'lost')"):
            code, out, err = client["psql"](dsn, statement)
            require((code, out, err.splitlines()[:1]), (2, b"", [b"FATAL:  57P03"]))

    original, old = leader(1, 1, 3, port)
    check(old, "CREATE TABLE items (id bigint PRIMARY KEY, label text)", b"CREATE TABLE\n")
    check(old, "BEGIN; INSERT INTO items VALUES (1,'first'),(2,'keep'); COMMIT", b"BEGIN\nINSERT 0 2\nCOMMIT\n")
    check(old, "BEGIN; INSERT INTO items VALUES (3,'private'); ROLLBACK", b"BEGIN\nINSERT 0 1\nROLLBACK\n")
    committed = b"1|first\n2|keep\n"
    updated = b"1|second\n2|keep\n"
    check(old, SELECT, committed)
    require(standby.poll(), None)
    stop(standby)
    stop(witness)
    fenced(old)
    witness, port = voter(stack, three, 3, recover=True, port=port)
    check(old, SELECT, committed)
    replacement, new = leader(2, 2, 3, port)
    check(new, SELECT, committed)
    check(new, "UPDATE items SET label='second' WHERE id=1", b"UPDATE 1\n")
    fenced(old)
    require(original.poll(), None)
    stop(replacement)
    stop(witness)
    leader(2, 2, 3, port, refused=True)
    witness, port = voter(stack, three, 3, recover=True, port=port)
    replacement, new = leader(2, 2, 3, port)
    check(new, SELECT, updated)
    stop(original)
    stop(replacement)
    stop(witness)
    _, port = voter(stack, one, 1, recover=True)
    replacement, new = leader(2, 3, 1, port)
    check(new, SELECT, updated)
    replacement.terminate()
    require(replacement.wait(timeout=10), 0)
    print("psql: isolated and superseded leaders returned FATAL 57P03. Recovered 1|second and 2|keep twice.")


def lost_reply(stack, roots):
    leader = Member(stack, roots[0], 1, [])
    witness, port = voter(stack, roots[2], 3)
    promote(leader, 1, 3, port)
    query(leader, "CREATE TABLE items(id bigint PRIMARY KEY,label text)", ["CREATE TABLE"])
    query(leader, "BEGIN; INSERT INTO items VALUES (1,'one'), (2,'two')", ["BEGIN", "INSERT 0 2"])
    stop(witness)
    # Interpose only for COMMIT. Withhold the completed publication reply
    # after the voter has accepted the live leader's confirmation.
    with socket.create_server(("127.0.0.1", port)) as proxy, ThreadPoolExecutor(1) as pool:
        proxy.settimeout(10)
        witness, upstream = voter(stack, roots[2], 3, recover=True)
        result = pool.submit(query, leader, "COMMIT", "unknown")
        for _ in range(32):
            with proxy.accept()[0] as client, socket.create_connection(("127.0.0.1", upstream), timeout=10) as peer:
                client.settimeout(10)
                with client.makefile("rb") as source, peer.makefile("rb") as target:
                    packet = source.readline()
                    peer.sendall(packet)
                    response = target.readline()
                    if response.startswith(b"confirm "):
                        client.sendall(response)
                        answer = source.readline()
                        require(answer, response)
                        peer.sendall(answer)
                        response = target.readline()
                        if json.loads(response)["publish"]:
                            break
                    client.sendall(response)
        else:
            raise AssertionError("no publication")
        result.result(timeout=10)
    stop(witness)
    _, port = voter(stack, roots[2], 3, recover=True, port=port)
    query(leader, SELECT, "unavailable")
    replacement = Member(stack, roots[1], 2, [])
    promote(replacement, 2, 3, port)
    query(replacement, SELECT, BASE)


def delayed(stack, roots):
    # Hold an actual decision, kill its issuer and deliver it to a voter
    # still in that ballot. A duplicate cannot reuse the first challenge.
    leader = Member(stack, roots[0], 1, [])
    witness, port = voter(stack, roots[2], 3)
    proxy = stack.enter_context(socket.socket())
    proxy.bind(("127.0.0.1", 0))
    proxy.listen()
    proxy.settimeout(10)
    leader.process.stdin.write(f"tcp 1 3 127.0.0.1:{proxy.getsockname()[1]}\n".encode())
    leader.process.stdin.flush()
    for expected in (b"probe", b"promise", b"follow", b"probe", b"decide"):
        with proxy.accept()[0] as client:
            client.settimeout(10)
            with client.makefile("rb") as reader:
                packet = reader.readline()
            require(packet.split()[:2], [b"3", expected])
            if expected == b"decide":
                stop(leader.process)
                break
            with socket.create_connection(("127.0.0.1", port), timeout=10) as peer:
                peer.sendall(packet)
                with peer.makefile("rb") as responses:
                    client.sendall(responses.readline())
    previous = b""
    for _ in range(2):
        with socket.create_connection(("127.0.0.1", port), timeout=10) as peer, peer.makefile("rb") as reader:
            peer.sendall(packet)
            request = reader.readline()
            require(request.split()[:1], [b"confirm"])
            require(request != previous, True)
            if previous:
                peer.sendall(previous)
            peer.shutdown(socket.SHUT_WR)
            require(reader.readline(), b"unavailable\n")
            previous = request
    stop(witness)
    recovered = Member(stack, roots[2], 3, [], recover=True)
    require(recovered.send("publication"), "null")


if __name__ == "__main__":
    for case in (handoff, delayed, lost_reply, sql_server):
        with ExitStack() as stack:
            case(stack, [Path(stack.enter_context(tempfile.TemporaryDirectory())) for _ in range(3)])
    print("TCP WAL: three processes, isolated SQL refusal, fenced leader, restart, rejoin, delayed decisions and lost publication.")
