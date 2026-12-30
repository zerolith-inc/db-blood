"""Record client calls and durable positions so they outlive a test's directories."""
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
import time

import psycopg

EVIDENCE = Path("target/evidence")


def brief(value):
    """Keep short values exact. Identify a multi-megabyte value by digest and size."""
    if isinstance(value, (list, tuple)):
        return [brief(item) for item in value]
    if isinstance(value, bytes):
        value = value.decode("utf-8", "backslashreplace")
    if isinstance(value, str) and len(value) > 512:
        return dict(sha256=sha256(value.encode()).hexdigest(), length=len(value), prefix=value[:64])
    return value


def incomplete(schedules, events):
    """Name each schedule without a completed client call or a durable position."""
    calls = {e["schedule"] for e in events if e["kind"] != "position" and "returned" in e and "error" not in e}
    positions = {e["schedule"] for e in events if e["kind"] == "position"}
    complete = calls & positions
    return [name for name in schedules if name not in complete]


class History:
    def __init__(self):
        self.schedules = []
        self.events = []
        self.sessions = 0

    @property
    def schedule(self):
        return self.schedules[-1] if self.schedules else None

    @schedule.setter
    def schedule(self, name):
        # Remember a schedule on entry, even if it never records an event.
        if name in self.schedules:
            raise AssertionError(("repeated schedule", name))
        self.schedules.append(name)

    @contextmanager
    def call(self, kind, **fields):
        # Append at invocation. A missing outcome is a call that never returned.
        event = dict(schedule=self.schedule, kind=kind, invoked=time.monotonic_ns(), **brief_fields(fields))
        self.events.append(event)
        try:
            yield event
        except BaseException as error:
            event.update(returned=time.monotonic_ns(), error=getattr(error, "sqlstate", None) or repr(error)[:512])
            raise
        event["returned"] = time.monotonic_ns()

    def position(self, source, position, **fields):
        self.events.append(dict(schedule=self.schedule, kind="position", at=time.monotonic_ns(),
                                source=source, position=position, **brief_fields(fields)))

    def connect(self, dsn, **options):
        conn = Recorded.connect(dsn, **options)
        self.sessions += 1
        conn.history, conn.session = self, self.sessions
        return conn

    @contextmanager
    def saved(self, name):
        """Publish the complete run, or the prefix that led to a failure."""
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        target, failure = (EVIDENCE / f"{name}{suffix}.json" for suffix in ("", "-failure"))
        for path in (target, failure):
            path.unlink(missing_ok=True)
        try:
            yield
        except BaseException as error:
            failure.write_text(json.dumps(dict(
                error=repr(error)[:4096], schedules=self.schedules, events=self.events)) + "\n")
            raise
        missing = incomplete(self.schedules, self.events)
        if missing or not self.schedules:
            raise AssertionError(("empty client history", name, missing))
        target.write_text(json.dumps(dict(schedules=self.schedules, events=self.events)) + "\n")


def brief_fields(fields):
    return {name: brief(value) for name, value in fields.items()}


class Recorded(psycopg.Connection):
    history = session = None

    def execute(self, query, *args, **options):
        with self.history.call("sql", session=self.session, port=self.info.port, sql=query) as event:
            cursor = super().execute(query, *args, **options)
            event["status"] = cursor.statusmessage
            if cursor.description:
                event["rows"] = brief(cursor.fetchall())
                if event["rows"]:
                    cursor.scroll(0, "absolute")
            return cursor


def self_test():
    """An empty or partial schedule must fail even beside a complete one."""
    def record(history, *kinds):
        if "call" in kinds:
            with history.call("sql", sql="SELECT 1"):
                pass
        if "refused" in kinds:
            try:
                with history.call("sql", sql="SELECT 1"):
                    raise ValueError("refused")
            except ValueError:
                pass
        if "position" in kinds:
            history.position("external", 2)

    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)
        for second in (("call", "position"), (), ("call",), ("position",), ("refused", "position")):
            history = History()
            try:
                with history.saved("control"):
                    history.schedule = "complete"
                    record(history, "call", "position")
                    history.schedule = "second"
                    record(history, *second)
            except AssertionError as error:
                if error.args != (("empty client history", "control", ["second"]),):
                    raise
                accepted = False
            else:
                accepted = True
            if accepted != (second == ("call", "position")) or (EVIDENCE / "control.json").exists() != accepted:
                raise AssertionError(("client history control", second, accepted))
    print("Client history: complete schedules saved, 4 empty or partial schedules rejected.")


if __name__ == "__main__":
    self_test()
