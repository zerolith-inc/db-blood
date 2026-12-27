"""Linux directory exclusion and bootstrap example, independent of product format."""
from contextlib import contextmanager
import fcntl
import json
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4


LOCAL = ("local", [])
HA = ("ha_s3", ["one", "two", "three"])


class Refused(Exception):
    pass


@contextmanager
def opened(root, config, fault=None):
    profile, members = config
    if (profile not in ("local", "single_s3", "ha_s3") or not isinstance(members, list)
            or not all(isinstance(member, str) and member for member in members)
            or len(members) != (3 if profile == "ha_s3" else 0)
            or len(set(members)) != len(members)):
        raise Refused("configuration")
    fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY)
    try:
        if fault != "skip lock":
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise Refused("busy") from exc
        meta = root / "identity"
        if not any(root.iterdir()) or (fault == "reset" and not meta.exists()):
            data = [1, *config, [uuid4().hex for _ in range(3)]]
            meta.write_text(json.dumps(data))
        try:
            data = json.loads(meta.read_text())
            if not isinstance(data, list):
                raise Refused("identity")
            version, profile, members, ids = data
            if (type(version) is not int or version != 1 or not isinstance(ids, list)
                    or len(ids) != 3 or not all(isinstance(i, str) and re.fullmatch("[0-9a-f]{32}", i)
                                                for i in ids) or len(set(ids)) != 3):
                raise Refused("identity")
        except (FileNotFoundError, ValueError, TypeError) as exc:
            raise Refused("identity") from exc
        if (profile, members) != config and fault != "force local":
            raise Refused("membership")
        yield ids
    finally:
        os.close(fd)


def refused(root, config, reason, fault):
    def contents():
        return {p.name: p.read_bytes() for p in root.iterdir()}

    before = contents()
    try:
        with opened(root, config, fault):
            raise AssertionError(reason)
    except Refused as exc:
        if exc.args != (reason,) or before != contents():
            raise AssertionError("unexpected refusal or modified store") from exc


def check(fault=None):
    with TemporaryDirectory() as directory:
        root = Path(directory)
        with opened(root, LOCAL, fault) as original:
            refused(root, LOCAL, "busy", fault)
        with opened(root, LOCAL, fault) as reopened:
            if original != reopened:
                raise AssertionError("identity changed")
        (root / "wal").write_bytes(b"retained")
        for broken in (b"[1,", b'[1,"local",[],"abc"]', b'[1,"local",[],["a","b","c"]]'):
            (root / "identity").write_bytes(broken)
            refused(root, LOCAL, "identity", fault)
        (root / "identity").unlink()
        refused(root, LOCAL, "identity", fault)
    with TemporaryDirectory() as directory:
        root = Path(directory)
        refused(root, ("ha_s3", ["one", "one", "three"]), "configuration", fault)
        refused(root, ("ha_s3", ["one", "two"]), "configuration", fault)
        with opened(root, HA, fault) as original:
            pass
        refused(root, LOCAL, "membership", fault)
        refused(root, ("ha_s3", ["one", "two", "other"]), "membership", fault)
        with opened(root, HA, fault) as reopened:
            if original != reopened:
                raise AssertionError("lost HA identity")


if __name__ == "__main__":
    check()
    for fault, reason in [("skip lock", "busy"), ("reset", "identity"), ("force local", "membership")]:
        try:
            check(fault)
        except AssertionError as exc:
            if exc.args != (reason,):
                raise
            print("Store rejected", fault, "through", reason)
        else:
            raise AssertionError("accepted " + fault)
