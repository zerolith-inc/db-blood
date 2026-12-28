"""Relay local replica traffic for the four Handoff schedules."""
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


check = runpy.run_path(str(Path(__file__).with_name("negative") / "handoff.py"))["check"]


def require(value, expected):
    if value != expected:
        raise AssertionError((value, expected))


def history(entries):
    return [bytes(event).decode("ascii") for event in entries]


def wal(packet):
    return history(json.loads(packet)["entries"])


class Member:
    def __init__(self, stack, root, number, traffic, recover=False):
        path = root / str(number)
        self.number = number
        self.traffic = traffic
        traffic.append(dict(member=number, directory=str(path), recover=recover))
        if not recover:
            path.mkdir()
        self.process = stack.enter_context(subprocess.Popen(
            [sys.argv[1], path, str(number), "recover" if recover else "create"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        ))
        stack.callback(self.close)
        require(json.loads(self.send("inspect"))["id"], number)

    def close(self):
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=10)

    def send(self, command):
        exchange = dict(member=self.number, request=command, response=None)
        self.traffic.append(exchange)
        self.process.stdin.write((command + "\n").encode())
        self.process.stdin.flush()
        out = self.process.stdout
        deadline = time.monotonic() + 10
        data = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            ready = remaining > 0 and select.select([out], [], [], remaining)[0]
            if not ready or time.monotonic() >= deadline:
                if data:
                    exchange["response"] = data.decode(errors="backslashreplace")
                raise TimeoutError(command)
            # Readiness guarantees bytes or EOF, not a whole line. read1
            # performs at most one pipe read before we check the deadline again.
            chunk = out.read1(65536)
            data.extend(chunk)
            if not chunk or b"\n" in chunk:
                break
        if not data.endswith(b"\n"):
            line = data.decode(errors="backslashreplace")
            exchange["response"] = line or None
            raise AssertionError(("missing reply", command, line))
        line = data.decode()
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


def decision_window(stack, root, operation, hold, traffic):
    """Delay the right probe or an already decided reply across the same cut."""
    root.mkdir()
    one, two, three = (Member(stack, root, i, traffic) for i in (1, 2, 3))

    def install(leader, term):
        leader.send(f"promise {term} {term}")
        choice = leader.send("adopt " + three.send(f"promise {term} {term}"))
        vote = three.send("follow " + choice)
        return accepted(leader.serve("publish " + vote, three)[0])

    require(install(one, 1), [])
    a = three.send("follow " + one.send("propose 1 A"))
    require(accepted(one.serve("publish " + a, three)[0]), ["A"])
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
        expected = ["A", "B"] if operation == "publish" else ["A"]
        require(history(json.loads(packet)["entries"]), expected)
        # Publication is observable on 3 before the result reaches 1.
        require(three.send("publication"), str(len(expected)))
        three.close()
        three = Member(stack, root, 3, traffic, recover=True)
        require(three.send("publication"), str(len(expected)))

    # No more messages from 1 can contribute to the election or C.
    require(install(two, 2), ["A", "B"])
    c = three.send("follow " + two.send("propose 2 C"))
    require(accepted(two.serve("publish " + c, three)[0]), ["A", "B", "C"])
    if hold == "probe":
        request = one.send(proof)
        require(request.split()[0], "decide")
        denied(one.send("offline"))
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
