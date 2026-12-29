"""Relay local replica traffic for the four Handoff schedules."""
from contextlib import ExitStack
import fcntl
import json
import os
from pathlib import Path
import runpy
import select
import signal
import socket
import subprocess
import sys
import tempfile
import time


check = runpy.run_path(str(Path(__file__).with_name("negative") / "handoff.py"))["check"]


def require(value, expected):
    if value != expected:
        raise AssertionError((value, expected))


def history(entries):
    return [bytes(event).decode("ascii") for event in entries]


def wal(packet):
    return history(json.loads(packet)["entries"])


class Member:
    def __init__(self, stack, root, number, traffic, recover=False, database=None):
        path = root / str(number)
        self.number = number
        self.traffic = traffic
        self.database = database
        traffic.append(dict(member=number, directory=str(path), recover=recover, database=database))
        if not recover:
            path.mkdir()
        args = [sys.argv[1], path, str(number), "recover" if recover else "create"]
        if database is not None:
            args.append(str(database))
        self.process = stack.enter_context(subprocess.Popen(
            args,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        ))
        stack.callback(self.close)
        require(json.loads(self.send("inspect"))["id"], number)

    def close(self):
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=10)

    def send(self, command):
        # Preserve the exact bytes of non-text replies in JSON failure evidence.
        request = dict(hex=command.hex()) if isinstance(command, bytes) else command
        exchange = dict(member=self.number, request=request, response=None)
        self.traffic.append(exchange)
        start = time.monotonic()
        deadline = start + 10
        data = bytearray()

        def received(*, on_timeout=False):
            try:
                return data.decode()
            except UnicodeDecodeError:
                exchange["response"] = {"hex": data.hex()}
                if not on_timeout:
                    raise
                return None

        def check_deadline(ready=True):
            if not ready or time.monotonic() >= deadline:
                exchange["elapsed"] = time.monotonic() - start
                if data and (prefix := received(on_timeout=True)) is not None:
                    exchange["response"] = prefix
                raise TimeoutError(command)

        def wait(readers, writers):
            remaining = deadline - time.monotonic()
            check_deadline(remaining > 0 and any(select.select(readers, writers, [], remaining)))

        fd = self.process.stdin.fileno()
        payload = command if isinstance(command, bytes) else command.encode()
        pending = memoryview(payload + b"\n")
        while pending:
            wait([], [fd])
            # A writable pipe guarantees room for PIPE_BUF bytes. Bypass the
            # buffered stream so a later flush cannot block past the deadline.
            written = os.write(fd, pending[:select.PIPE_BUF])
            pending = pending[written:]

        out = self.process.stdout
        while True:
            wait([out], [])
            # Readiness guarantees bytes or EOF, not a whole line. read1
            # performs at most one pipe read before we check the deadline again.
            chunk = out.read1(65536)
            data.extend(chunk)
            check_deadline()
            if not chunk or b"\n" in chunk:
                break
        line = received()
        if not data.endswith(b"\n"):
            exchange["response"] = line or None
            raise AssertionError(("missing reply", command, line))
        exchange["response"] = line.removesuffix("\n")
        if "\n" in exchange["response"]:
            raise AssertionError(("multiple replies", command, line))
        return exchange["response"]

    def serve(self, command, peer=None, replay=None):
        # Only the current pair can exchange new probes. While partitioned
        # the proxy may return an old packet or report the cut explicitly.
        result = self.send(command)
        proof = None
        if result.startswith("probe "):
            proof = peer.send(result) if peer else replay or "offline"
            result = self.send(proof)
        if result.startswith("decide "):
            result = self.send(peer.send(result) if peer else "offline")
        return result, proof


def accepted(result):
    if not result.startswith("ok "):
        raise AssertionError(result)
    return history(json.loads(result[3:]))


def denied(result):
    require(result, "unavailable")
    return []


def establish(leader, peer, term):
    leader.send(f"promise {term} {leader.number}")
    promise = peer.send(f"promise {term} {leader.number}")
    vote = peer.send("follow " + leader.send("adopt " + promise))
    return accepted(leader.serve("publish " + vote, peer)[0])


def start_at_a(stack, root, traffic):
    root.mkdir()
    one, two, three = (Member(stack, root, i, traffic) for i in (1, 2, 3))
    require(establish(one, three, 1), [])
    a = three.send("follow " + one.send("propose 1 A"))
    require(accepted(one.serve("publish " + a, three)[0]), ["A"])
    return one, two, three


def restart(stack, root, member, traffic):
    member.close()
    require(member.process.returncode, -signal.SIGKILL)
    return Member(stack, root, member.number, traffic, recover=True, database=member.database)


def failed_head(stack, root, traffic, *, after_sync):
    """Block the deciding peer's head at append preflight or after marker sync."""
    one, _, three = start_at_a(stack, root, traffic)
    vote = three.send("follow " + one.send("propose 1 B"))
    require(wal(vote), ["A", "B"])
    require(three.send("publication"), "1")
    request = one.send(three.send(one.send("publish " + vote)))
    require(request.split()[0], "decide")
    head, = (root / "3").glob("log2-*/head.v2")
    log = head.with_name("wal.v2")
    expected_log = log.read_bytes()
    if after_sync:
        before = expected_log
        require(three.send("pause-" + request), "wal_synced")
        expected_log = log.read_bytes()
        require(expected_log.startswith(before) and len(expected_log) > len(before), True)
    saved = head.with_name("before")
    head.rename(saved)
    head.mkdir()
    try:
        # A single newline releases the peer paused inside the original decision.
        decision = three.send("" if after_sync else request)
    finally:
        head.rmdir()
        saved.rename(head)
    require(decision, "unknown")
    require(one.send(decision), "unknown")
    require(three.send("publication"), "1")
    require(one.send("publication"), "1")
    # The deciding member cannot promise a new result until it recovers.
    # Its explicit refusal must leave the original leader available to retry.
    require(one.serve("publish " + vote, three), ("unavailable", "unavailable"))
    require(log.read_bytes(), expected_log)
    three = restart(stack, root, three, traffic)
    require(three.send("publication"), "2" if after_sync else "1")
    denied(one.serve("fresh", three)[0])
    recovered = three.send("inspect")
    require(recovered, vote)
    require(accepted(one.serve("publish " + recovered, three)[0]), ["A", "B"])
    require(accepted(one.serve("fresh", three)[0]), ["A", "B"])


def duplicate_decision(stack, root, traffic, replaced=False):
    """Lose the completed publication and deliver only the duplicate's refusal."""
    one, _, three = start_at_a(stack, root, traffic)
    vote = three.send("follow " + one.send("propose 1 B"))
    publish = "publish " + vote
    request = one.send(three.send(one.send(publish)))
    require(request.split()[0], "decide")
    channel, = root.glob("decision-*")
    require(wal(three.send(request)), ["A", "B"])
    require(three.send("publication"), "2")
    refusal = three.send(request)
    denied(refusal)
    if replaced:
        # The peer consumed the original. A new file at the same path
        # cannot turn this duplicate refusal into a cancelled decision.
        channel.touch(exist_ok=False)
    require(one.send(refusal), "unknown")
    denied(one.serve("fresh", three)[0])
    one = restart(stack, root, one, traffic)
    denied(one.serve("fresh", three)[0])
    require(accepted(one.serve(publish, three)[0]), ["A", "B"])
    require(accepted(one.serve("fresh", three)[0]), ["A", "B"])


def withdrawn_decision(stack, root, traffic, replaced):
    """Deliver a delayed refusal while 3 is claiming a duplicate request."""
    one, _, three = start_at_a(stack, root, traffic)
    vote = three.send("follow " + one.send("propose 1 B"))
    publish = "publish " + vote
    request = one.send(three.send(one.send(publish)))
    require(request.split()[0], "decide")
    channel, = root.glob("decision-*")
    # Disconnect the first delivery, then restore the same locked file.
    parked = channel.rename(root / "held")
    refusal = three.send(request)
    denied(refusal)
    parked.rename(channel)
    require(three.send(request.replace("decide ", "pause-claim ", 1)), "contended")
    denied(one.send(refusal))
    require(channel.exists(), False)
    if replaced:
        channel.touch(exist_ok=False)
    reply = three.send("")
    require(three.send("publication"), "1")
    denied(reply)
    three = restart(stack, root, three, traffic)
    require(three.send("publication"), "1")
    require(accepted(one.serve(publish, three)[0]), ["A", "B"])
    require(accepted(one.serve("fresh", three)[0]), ["A", "B"])


def large_history(stack, root, traffic):
    """A full-history vote and its challenge must survive arbitrary pipe reads."""
    one, two, three = start_at_a(stack, root, traffic)
    events = ["A"]
    for size in (1300, 16384):
        event = "B" * size
        events.append(event)
        vote = three.send("follow " + one.send("propose 1 " + event))
        require(wal(vote), events)
        require(accepted(one.serve("publish " + vote, three)[0]), events)
        one = restart(stack, root, one, traffic)
        require(accepted(one.serve("fresh", three)[0]), events)
    one.close()
    require(establish(two, three, 2), events)
    require(accepted(two.serve("fresh", three)[0]), events)


def orphan_request(stack, root, operation, crash, traffic, *, paused=False):
    """3 never hears of a higher ballot. Send the actual request after the cut."""
    one, two, three = start_at_a(stack, root, traffic)
    b = three.send("follow " + one.send("propose 1 B"))
    probe = one.send("publish " + b if operation == "publish" else "fresh")
    request = one.send(three.send(probe))
    require(request.split()[0], "decide")
    if paused:
        require(three.send(request.replace("decide ", "pause-claim ", 1)), "contended")
    if crash:
        one = restart(stack, root, one, traffic)
        require(establish(two, one, 2), ["A", "B"])
        c = one.send("follow " + two.send("propose 2 C"))
        require(accepted(two.serve("publish " + c, one)[0]), ["A", "B", "C"])
    else:
        # Cut the local IPC channel while the sender is still waiting.
        channel, = root.glob("decision-*")
        traffic.append(dict(cut=channel.name))
        channel.unlink()
    denied(three.send("" if paused else request))
    require(json.loads(three.send("inspect"))["epoch"], 1)
    require(three.send("publication"), "1")
    if paused:
        three = restart(stack, root, three, traffic)
        require(three.send("publication"), "1")
    if crash:
        require(accepted(two.serve("fresh", one)[0]), ["A", "B", "C"])
    else:
        require(one.send("offline"), "unknown" if operation == "publish" else "unavailable")
        denied(three.send(request))
        require(accepted(one.serve("publish " + b, three)[0]), ["A", "B"])


def lost_publication(stack, root, replace, crash, traffic):
    """Lose the decision, then lose its author. Retry on the surviving pair."""
    one, two, three = start_at_a(stack, root, traffic)
    b = one.send("propose 1 B")
    if replace:
        one.close()
        require(establish(two, three, 2), ["A"])
        leader, term, tail = two, 2, two.send("propose 2 C")
        expected = ["A", "C"]
    else:
        leader, term, tail = one, 1, b
        expected = ["A", "B"]
    vote = three.send("follow " + tail)
    require(accepted(leader.serve("fresh", three)[0]), ["A"])
    request = leader.send(three.send(leader.send("publish " + vote)))
    require(request.split()[0], "decide")
    require(wal(three.send(request)), expected)
    require(three.send("publication"), "2")
    if crash:
        leader = restart(stack, root, leader, traffic)
    else:
        require(leader.send("offline"), "unknown")
    denied(leader.serve("fresh", three)[0])
    three.close()
    peer = Member(stack, root, 1, traffic, recover=True) if replace else two
    peer.send(f"promise {term} {leader.number}")
    vote = peer.send("follow " + leader.send("inspect"))
    require(wal(vote), expected)
    denied(leader.serve("fresh", peer)[0])
    leader = restart(stack, root, leader, traffic)
    denied(leader.serve("fresh", peer)[0])
    # A second failed attempt must not clear the first uncertainty.
    retry = leader.send(peer.send(leader.send("publish " + vote)))
    require(retry.split()[0], "decide")
    require(leader.send("offline"), "unknown")
    denied(peer.send(retry))
    denied(leader.serve("fresh", peer)[0])
    require(accepted(leader.serve("publish " + vote, peer)[0]), expected)
    require(accepted(leader.serve("fresh", peer)[0]), expected)
    leader = restart(stack, root, leader, traffic)
    require(accepted(leader.serve("fresh", peer)[0]), expected)
    three = Member(stack, root, 3, traffic, recover=True)
    require(three.send("publication"), "2")
    require(accepted(leader.serve("fresh", three)[0]), expected)


def decision_window(stack, root, operation, hold, traffic):
    """Delay the right probe or an already decided reply across the same cut."""
    one, two, three = start_at_a(stack, root, traffic)
    b = three.send("follow " + one.send("propose 1 B"))
    require(json.loads(one.send("inspect"))["published"], 1)
    probe = one.send("publish " + b if operation == "publish" else "fresh")
    require(probe.split()[0], "probe")
    proof = three.send(probe)
    require(json.loads(proof)["challenge"], probe.split()[1])
    require(wal(proof), ["A", "B"])
    if hold == "reply":
        request = one.send(proof)
        require(request.split()[0], "decide")
        require(three.send("publication"), "1")
        packet = three.send(request)
        denied(three.send(request))
        expected = ["A", "B"] if operation == "publish" else ["A"]
        require(history(json.loads(packet)["entries"]), expected)
        # Publication is observable on 3 before the result reaches 1.
        require(three.send("publication"), str(len(expected)))
        three.close()
        three = Member(stack, root, 3, traffic, recover=True)
        require(three.send("publication"), str(len(expected)))

    # No more messages from 1 can contribute to the election or C.
    require(establish(two, three, 2), ["A", "B"])
    c = three.send("follow " + two.send("propose 2 C"))
    require(accepted(two.serve("publish " + c, three)[0]), ["A", "B", "C"])
    if hold == "probe":
        request = one.send(proof)
        require(request.split()[0], "decide")
        require(one.send("offline"), "unknown" if operation == "publish" else "unavailable")
        require(json.loads(one.send("inspect"))["published"], 1)
    else:
        require(accepted(one.send(packet)), expected)
        require(json.loads(one.send("inspect"))["published"], len(expected))
    denied(three.send(request))
    denied(one.serve("fresh")[0])
    require(accepted(two.serve("fresh", three)[0]), ["A", "B", "C"])

    # Even a complete decision from this pair is for just one request.
    first = two.send(three.send(two.send("fresh")))
    reply = three.send(first)
    require(accepted(two.send(reply)), ["A", "B", "C"])
    again = two.send(three.send(two.send("fresh")))
    require(again.split()[0], "decide")
    denied(two.send(reply))
    require(three.send("publication"), "3")


def schedule(stack, root, sync, reply, trace, traffic):
    def record(name, value):
        trace.append([name, value])

    one, two, three = (Member(stack, root, i, traffic) for i in (1, 2, 3))

    def install(leader, promise):
        choice = leader.send("adopt " + promise)
        vote = three.send("follow " + choice)
        return accepted(leader.serve("publish " + vote, three)[0])

    one.send("promise 1 1")
    require(install(one, three.send("promise 1 1")), [])
    a = one.send("propose 1 A")
    cached = three.send("follow " + a)
    sent, proof = one.serve("publish " + cached, three)
    if not proof:
        raise AssertionError("no live proof for A")
    record("send1", accepted(sent))
    b = one.send("propose 1 B")
    record("sync1", wal(b))
    for label, packet in (("duplicate1", b), ("cached3", cached)):
        # The old pair can still communicate here.
        record(label, denied(one.serve("publish " + packet, three)[0]))

    held = three.send("follow " + b) if sync == "two" else cached
    if sync == "two":
        # A delayed prefix is neither a new vote nor a corrupt suffix.
        denied(three.send("follow " + a))
        require(three.send("follow " + b), held)
    record("isolate1", wal(three.send("inspect")))
    two.send("promise 2 2")
    record("promise3", json.loads(three.send("promise 2 2"))["epoch"])
    three.process.kill()
    require(three.process.wait(timeout=10), -signal.SIGKILL)
    three = Member(stack, root, 3, traffic, recover=True)
    promise = three.send("inspect")
    record("restart3", json.loads(promise)["epoch"])
    require(json.loads(promise)["leader"], 2)
    record("append1to3", denied(three.send("follow " + b)))
    record("delayed3", denied(one.serve("publish " + held)[0]))
    fresh, replayed = one.serve("fresh", replay=proof)
    require(replayed, proof)
    record("fresh1", denied(fresh))
    require(json.loads(one.send("inspect"))["published"], 1)

    # Deliver only the saved packet to the client, never a new read on 1.
    proxy, client = socket.socketpair()
    with proxy, client:
        if reply == "deliver":
            proxy.sendall(sent.encode())
        proxy.shutdown(socket.SHUT_WR)
        with client.makefile("r") as stream:
            arrived = stream.read()
        record("arrival1", accepted(arrived) if arrived else [])

    install(two, promise)
    record("fresh2", accepted(two.serve("fresh", three)[0]))
    before_c = two.send("inspect")
    c = two.send("propose 2 C")
    record("sync2", wal(c))
    vote = three.send("follow " + c)
    record("sync3", wal(vote))
    record("publish2", accepted(two.serve("publish " + vote, three)[0]))
    denied(three.send("follow " + before_c))
    require(three.send("inspect"), vote)
    require(accepted(two.serve("fresh", three)[0]), wal(c))
    denied(two.serve("fresh")[0])
    one.send("promise 2 2")
    denied(two.serve("fresh", one)[0])
    record("rejoin1", wal(one.send("follow " + c)))
    require(accepted(two.serve("fresh", one)[0]), trace[-1][1])
    decision_window(stack, root / "decision", "fresh" if sync == "one" else "publish",
                    "probe" if reply == "drop" else "reply", traffic)


def decision_epoch(stack, root, operation, epoch, traffic):
    """Keep 1 waiting while 2 reopens with only its promised epoch varied."""
    one, two, _ = start_at_a(stack, root, traffic)
    two.send("promise 1 1")
    vote = two.send("follow " + one.send("propose 1 B"))
    require(wal(vote), ["A", "B"])
    probe = one.send("publish " + vote if operation == "publish" else "fresh")
    request = one.send(two.send(probe))
    require(request.split()[0], "decide")
    two.send(f"promise {epoch} 1")
    two = restart(stack, root, two, traffic)
    require(json.loads(two.send("inspect")), dict(json.loads(vote), epoch=epoch))
    require(two.send("publication"), "null")
    channel, = root.glob("decision-*")
    with channel.open() as fd:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            traffic.append(dict(locked=channel.name))
        else:
            raise AssertionError("leader released its decision lock")
    reply = two.send(request)
    if epoch == 2:
        denied(reply)
        require(two.send(request), reply)
        denied(one.send(reply))
        require(two.send("publication"), "null")
    else:
        expected = ["A", "B"] if operation == "publish" else ["A"]
        require(accepted(one.send(reply)), expected)
        require(two.send("publication"), "2" if operation == "publish" else "null")


def mismatched_decision(stack, root, field, traffic):
    """Substitute an earlier read or change a single field after publication."""
    one, _, three = start_at_a(stack, root, traffic)
    vote = three.send("follow " + one.send("propose 1 B"))
    # A stale probe cannot have dispatched a publication.
    require(one.send("publish " + vote).split()[0], "probe")
    denied(one.send(vote))
    read = one.send(three.send(one.send("fresh")))
    old = three.send(read)
    require(accepted(one.send(old)), ["A"])
    request = one.send(three.send(one.send("publish " + vote)))
    require(request.split()[0], "decide")
    reply = three.send(request)
    require(wal(reply), ["A", "B"])
    require(three.send("publication"), "2")
    if field != "fresh":
        wrong = dict(json.loads(old), id=2, epoch=2, database="03" * 16)
        decision = json.loads(reply)
        if decision[field] == wrong[field]:
            raise AssertionError(("unchanged field", field))
        decision[field] = wrong[field]
        reply = json.dumps(decision, separators=(",", ":"))
    else:
        reply = old
    require(one.send(reply), "unknown")
    denied(one.serve("fresh", three)[0])
    one = restart(stack, root, one, traffic)
    denied(one.serve("fresh", three)[0])
    require(accepted(one.serve("publish " + vote, three)[0]), ["A", "B"])
    require(accepted(one.serve("fresh", three)[0]), ["A", "B"])


def inconsistent_probe(stack, root, traffic):
    """A malformed vote cannot advance publication or stop the leader."""
    one, _, three = start_at_a(stack, root, traffic)
    vote = three.send("follow " + one.send("propose 1 B"))
    for operation in ("publish " + vote, "fresh"):
        for field, value in (("accepted", 0), ("entries", [[65], []])):
            packet = json.loads(three.send(one.send(operation)))
            require(packet["accepted"], 1)
            require(history(packet["entries"]), ["A", "B"])
            packet[field] = value
            denied(one.send(json.dumps(packet, separators=(",", ":"))))
            require(three.send("publication"), "1")
            require(accepted(one.serve("fresh", three)[0]), ["A"])
    require(accepted(one.serve("publish " + vote, three)[0]), ["A", "B"])


def invalid_command(root, command):
    with subprocess.Popen([sys.argv[1], root, "1", "create"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as node:
        try:
            if command:
                node.stdin.write(command)
                node.stdin.flush()
            else:
                node.stdin.close()
            require(node.wait(timeout=10) > 0, True)
            require(node.stdout.read(), b"")
            require(b"blood failure: commit.Error" in node.stderr.read(), True)
        finally:
            if node.poll() is None:
                node.kill()


def decision_io(stack, root, traffic, publish, cleanup=False):
    one, _, three = start_at_a(stack, root, traffic)
    vote = three.send("follow " + one.send("propose 1 B"))
    command = "publish " + vote if publish else "fresh"
    request = one.send(three.send(one.send(command)))
    require(request.split()[0], "decide")
    channel, = root.glob("decision-*")
    reply = three.send(request)
    require(wal(reply), ["A", "B"] if publish else ["A"])
    require(three.send("publication"), "2" if publish else "1")
    expected = "unknown" if publish else "unavailable"
    if cleanup:
        # After the peer consumes the request, block removal with a nonempty directory.
        # A mismatched reply must still fence the publication.
        wrong = dict(json.loads(reply), id=2)
        channel.mkdir()
        (channel / "busy").touch()
        try:
            require(one.send(json.dumps(wrong)), expected)
        finally:
            (channel / "busy").unlink()
            channel.rmdir()
    else:
        require(one.send("io-loss"), expected)
    if publish:
        denied(one.serve("fresh", three)[0])
        one = restart(stack, root, one, traffic)
        denied(one.serve("fresh", three)[0])
        require(accepted(one.serve(command, three)[0]), ["A", "B"])
    require(accepted(one.serve("fresh", three)[0]), ["A", "B"] if publish else ["A"])


def completed_cleanup(stack, root, traffic, publish, blocked):
    """Only the final cleanup differs between the control and the fault."""
    one, _, three = start_at_a(stack, root, traffic)
    vote = three.send("follow " + one.send("propose 1 B"))
    command = "publish " + vote if publish else "fresh"
    expected = ["A", "B"] if publish else ["A"]
    request = one.send(three.send(one.send(command)))
    require(request.split()[0], "decide")
    channel, = root.glob("decision-*")
    reply = three.send(request)
    require(wal(reply), expected)
    require(three.send("publication"), str(len(expected)))
    if blocked:
        channel.mkdir()
        (channel / "busy").touch()
    require(accepted(one.send(reply)), expected)
    require(accepted(one.serve("fresh", three)[0]), expected)

    # Replay the exact result for the same history but a different challenge.
    again = one.send(three.send(one.send(command)))
    require(again.split()[0], "decide")
    require(json.loads(again.split()[1])["leader"]["challenge"] != json.loads(reply)["challenge"], True)
    require(one.send(reply), "unknown" if publish else "unavailable")
    require(accepted(one.serve("fresh", three)[0]), expected)
    one = restart(stack, root, one, traffic)
    require(accepted(one.serve("fresh", three)[0]), expected)


def malformed_reply(stack, root, fault, traffic):
    """Corrupt a complete line at each stage of the same publication."""
    def corrupt(reply):
        if fault == "non-utf8":
            return b"\xff"
        if fault == "invalid":
            return "not-json"
        if fault == "truncated":
            return reply[:-1]
        data = json.loads(reply)
        if fault == "missing-id":
            del data["id"]
        elif fault == "id-type":
            data["id"] = str(data["id"])
        elif fault == "extra-field":
            data["other"] = True
        else:
            raise AssertionError(fault)
        return json.dumps(data, separators=(",", ":"))

    one, _, three = start_at_a(stack, root, traffic)
    vote = three.send("follow " + one.send("propose 1 B"))
    publish = "publish " + vote

    def decision(command):
        proof = three.send(one.send(command))
        request = one.send(proof)
        require(request.split()[0], "decide")
        return three.send(request)

    probe = three.send(one.send(publish))
    require(wal(probe), ["A", "B"])
    denied(one.send(corrupt(probe)))
    read = decision("fresh")
    require(wal(read), ["A"])
    denied(one.send(corrupt(read)))
    require(accepted(one.serve("fresh", three)[0]), ["A"])

    reply = decision(publish)
    require(wal(reply), ["A", "B"])
    require(three.send("publication"), "2")
    require(one.send(corrupt(reply)), "unknown")
    denied(one.serve("fresh", three)[0])
    one = restart(stack, root, one, traffic)
    denied(one.serve("fresh", three)[0])
    require(accepted(one.serve(publish, three)[0]), ["A", "B"])
    require(accepted(one.serve("fresh", three)[0]), ["A", "B"])


if __name__ == "__main__":
    target = Path("target/evidence/quorum-process.json")
    failure = target.with_name("quorum-process-failure.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.unlink(missing_ok=True)
    failure.unlink(missing_ok=True)
    runs, traffic = {}, {}
    try:
        for sync in ("one", "two"):
            for reply in ("drop", "deliver"):
                key = f"{sync}-{reply}"
                active = dict(schedule=key, sync=sync, reply=reply)
                runs[key], traffic[key] = [], []
                with tempfile.TemporaryDirectory() as root, ExitStack() as stack:
                    schedule(stack, Path(root), sync, reply, runs[key], traffic[key])
                    active["case"] = "lost-publication"
                    lost_publication(stack, Path(root) / "lost", sync == "two", reply == "drop", traffic[key])
                    active["case"] = "orphan-request"
                    orphan_request(stack, Path(root) / "orphan", "fresh" if sync == "one" else "publish",
                                   reply == "drop", traffic[key])
        for operation in ("fresh", "publish"):
            key = f"owner-exit-{operation}"
            active = dict(schedule=key)
            traffic[key] = []
            with tempfile.TemporaryDirectory() as root, ExitStack() as stack:
                orphan_request(stack, Path(root) / key, operation, True, traffic[key], paused=True)
        active = dict(schedule="inconsistent-probe")
        traffic["inconsistent-probe"] = []
        with tempfile.TemporaryDirectory() as root, ExitStack() as stack:
            inconsistent_probe(stack, Path(root) / "probe", traffic["inconsistent-probe"])
        active = dict(schedule="duplicate-decision")
        traffic["duplicate-decision"] = []
        with tempfile.TemporaryDirectory() as root, ExitStack() as stack:
            duplicate_decision(stack, Path(root) / "duplicate", traffic["duplicate-decision"])
        active = dict(schedule="replaced-decision")
        traffic["replaced-decision"] = []
        with tempfile.TemporaryDirectory() as root, ExitStack() as stack:
            duplicate_decision(stack, Path(root) / "replaced", traffic["replaced-decision"], replaced=True)
        for replaced in (False, True):
            key = "withdrawn-replaced" if replaced else "withdrawn"
            active = dict(schedule=key)
            traffic[key] = []
            with tempfile.TemporaryDirectory() as root, ExitStack() as stack:
                withdrawn_decision(stack, Path(root) / key, traffic[key], replaced)
        active = dict(schedule="large-history")
        traffic["large-history"] = []
        with tempfile.TemporaryDirectory() as root, ExitStack() as stack:
            large_history(stack, Path(root) / "large", traffic["large-history"])
        for key, after_sync in (("preflight-head", False), ("failed-head", True)):
            active = dict(schedule=key)
            traffic[key] = []
            with tempfile.TemporaryDirectory() as root, ExitStack() as stack:
                failed_head(stack, Path(root) / key, traffic[key], after_sync=after_sync)
        for operation in ("publish", "fresh"):
            for epoch in (1, 2):
                key = f"decision-{operation}-epoch-{epoch}"
                active = dict(schedule=key)
                traffic[key] = []
                with tempfile.TemporaryDirectory() as root, ExitStack() as stack:
                    decision_epoch(stack, Path(root) / key, operation, epoch, traffic[key])
        for field in ("fresh", "challenge", "id", "epoch", "publish", "entries", "database"):
            key = f"mismatch-{field}"
            active = dict(schedule=key)
            traffic[key] = []
            with tempfile.TemporaryDirectory() as root, ExitStack() as stack:
                mismatched_decision(stack, Path(root) / key, field, traffic[key])
        for fault in ("invalid", "truncated", "missing-id", "id-type", "extra-field", "non-utf8"):
            key = f"malformed-{fault}"
            active = dict(schedule=key)
            traffic[key] = []
            with tempfile.TemporaryDirectory() as root, ExitStack() as stack:
                malformed_reply(stack, Path(root) / key, fault, traffic[key])
        for command in (b"", b"\xff\n", b"decide not-json\n"):
            active = dict(schedule="invalid-command", command=command.hex())
            with tempfile.TemporaryDirectory() as root:
                invalid_command(root, command)
        for publish in (True, False):
            key = "publication-io" if publish else "fresh-io"
            active = dict(schedule=key)
            traffic[key] = []
            with tempfile.TemporaryDirectory() as root, ExitStack() as stack:
                decision_io(stack, Path(root) / key, traffic[key], publish)
            key += "-cleanup-mismatch"
            active = dict(schedule=key)
            traffic[key] = []
            with tempfile.TemporaryDirectory() as root, ExitStack() as stack:
                decision_io(stack, Path(root) / key, traffic[key], publish, cleanup=True)
            for blocked in (False, True):
                key = ("publish" if publish else "fresh") + ("-cleanup-blocked" if blocked else "-cleanup-control")
                active = dict(schedule=key)
                traffic[key] = []
                with tempfile.TemporaryDirectory() as root, ExitStack() as stack:
                    completed_cleanup(stack, Path(root) / key, traffic[key], publish, blocked)
        active = dict(schedule="check")
        check(runs)
    except Exception as error:
        report = dict(**active, histories=runs, traffic=traffic, error=repr(error))
        try:
            failure.write_text(json.dumps(report, indent=2) + "\n")
        except OSError as write_error:
            error.add_note(f"Cannot preserve {failure}: {write_error}")
        raise
    target.write_text(json.dumps(runs, indent=2, sort_keys=True) + "\n")
    print("Handoff: 4 Blood histories, 3 independent WALs, 4 SIGKILLs, AC and ABC.")
    print("Peer decisions: 4 delivery windows, 4 lost publications, 4 orphan requests and 2 owner exits during delivery.")
    print("Handoff: multi-read votes published through restart and election.")
    print("Peer head faults: recovered A after preflight rejection and AB after WAL sync.")
