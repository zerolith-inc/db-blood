"""Record client calls and durable positions so they outlive a test's directories."""
from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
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


class History:
    def __init__(self):
        self.schedule = None
        self.events = []
        self.sessions = 0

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
            failure.write_text(json.dumps(dict(error=repr(error)[:4096], events=self.events)) + "\n")
            raise
        kinds = {event["kind"] for event in self.events}
        if not {"sql", "position"} <= kinds:
            raise AssertionError(("empty client history", name, kinds))
        target.write_text(json.dumps(dict(events=self.events)) + "\n")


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
