"""Real Linux process stops on a six-frame fixture, checked against RecoveryOrder."""
from pathlib import Path
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
# One byte per frame. Zero ends a transaction. No production WAL encoding.
FRAMES = bytes((1, 2, 0, 3, 4, 0))


def writer(stop):
    data, synced, sent = [], 0, []
    remaining = stop

    def observe():
        nonlocal remaining
        print(json.dumps(["live", wal.tell(), synced, data, sent, sent]), flush=True)
        if remaining == 0:
            os.kill(os.getpid(), signal.SIGKILL)
        remaining -= 1

    with open("wal", "xb", buffering=0) as wal:
        observe()
        for index, byte in enumerate(FRAMES):
            if wal.write(bytes([byte])) != 1:
                raise OSError("short frame")
            observe()
            if byte == 0:
                os.fsync(wal.fileno())
                synced += 1
                observe()
                data.extend(FRAMES[index - 2:index])
                observe()
                sent.append(synced)
                observe()


def interrupt(directory, stop):
    child = subprocess.run([sys.executable, "-I", __file__, "writer", str(stop)],
                           cwd=directory, stdout=subprocess.PIPE, check=False)
    states = [json.loads(line) for line in child.stdout.splitlines()]
    if child.returncode != -signal.SIGKILL or len(states) != stop + 1:
        raise RuntimeError(f"missed crash boundary {stop}")
    _, _, synced, _, sent, received = states[-1]
    with (directory / "wal").open("r+b") as wal:
        raw = wal.read()
        if raw != FRAMES[:states[-1][1]]:
            raise AssertionError(f"unexpected process-crash bytes at {stop}")
        states.append(["scan", len(raw), synced, [], sent, received])
        end = raw.rfind(b"\x00") + 1
        wal.truncate(end)
        os.fsync(wal.fileno())
        wal.seek(0)
        durable = wal.read()
    image = []
    for batch in [b""] + durable.split(b"\x00")[:-1]:
        image.extend(batch)
        states.append(["redo", len(durable), durable.count(0), image.copy(), sent, received])
    states.append(["ready", *states[-1][1:]])
    return states


def sequence(xs):
    return "<<" + ",".join(map(str, xs)) + ">>"


def state(row):
    phase, count, synced, image, sent, received = row
    return sequence([json.dumps(phase), count, synced, sequence(image),
                     "{" + ",".join(map(str, sent)) + "}",
                     "{" + ",".join(map(str, received)) + "}"])


def check(work, traces, reject=False):
    # Keep the trace in a generated module: TLC configuration constants
    # do not accept nested sequence expressions.
    histories = sequence(sequence(state(s) for s in trace) for trace in traces)
    (work / "Observed.tla").write_text(
        "---- MODULE Observed ----\nEXTENDS Replay\nData == " + histories + "\n====\n")
    (work / "Observed.cfg").write_text(
        "CONSTANT Histories <- Data\nINIT Begin\nNEXT Walk\nINVARIANT Matches WholePrefix\n")
    result = subprocess.run(["tlc", "-workers", "1", "Observed.tla"], cwd=work,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if reject:
        if result.returncode and "Invariant Matches is violated" in result.stdout:
            return
    elif result.returncode == 0 and "Model checking completed. No error" in result.stdout:
        if f"{sum(map(len, traces))} distinct states found" in result.stdout:
            return
    raise AssertionError(result.stdout + "\n" + json.dumps(traces))


def main():
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        for name in ("Replay.tla", "RecoveryOrder.tla"):
            shutil.copy(HERE / name, work)
        traces = []
        for stop in range(13):
            directory = work / str(stop)
            directory.mkdir()
            traces.append(interrupt(directory, stop))
        full = traces[-1]
        # Missing final readiness, dropped sync, fabricated pre-publication ACK.
        check(work, [full[:-1]], reject=True)
        check(work, [full[:4] + full[5:]], reject=True)
        check(work, [full[:5] + [["live", 3, 1, [], [1], [1]]] + full[5:]], reject=True)
        check(work, traces)
        print("RecoveryOrder: 13 process stops, every trace consumed, 3 invalid traces rejected.")


if __name__ == "__main__":
    if sys.argv[1:2] == ["writer"]:
        writer(int(sys.argv[2]))
    else:
        main()
