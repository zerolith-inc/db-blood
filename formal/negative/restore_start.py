"""Start a restored SQL store with its original database ID after source loss."""
from pathlib import Path
import runpy
import shutil
import struct
import subprocess
import sys
import tempfile

formal = Path(__file__).resolve().parents[1]
local = runpy.run_path(str(formal / "local_process.py"))
archive = runpy.run_path(str(formal / "archive_restore.py"))


def check(server, branch, sql, root):
    local["configure"](root)
    source = root / "source"
    source.mkdir()
    subprocess.run([sql, source, "prepare", "-"], timeout=20, check=True)
    files = archive["contents"](source)
    version, = struct.unpack_from("<Q", files[Path(f"run2-1-{2**64 - 1}")], 12)
    refs = archive["publication"](root / "objects", files, (files[archive["HEAD"]], 0))
    shutil.rmtree(source)
    data = root / "restored"
    data.mkdir(mode=0o700)
    command = archive["request"](data, refs, version, 0)
    command[0] = branch
    outcome = subprocess.run(command, timeout=20, capture_output=True, check=True)
    archive["compare"]("restored version", outcome.stdout, f"restored {version}\n".encode())
    shutil.rmtree(root / "objects")
    expected = [(1, "parent", None), (2, "keep", None)]
    for attempt in range(2):
        with local["running"](server, data, local["free_port"]()) as (_, conn):
            rows = conn.execute("SELECT * FROM items ORDER BY id").fetchall()
            archive["compare"]("original and new rows", rows, expected)
            identity = (data / "identity.v2").read_bytes()
            archive["compare"]("database identity", identity[:21], b"ZID2\0" + bytes([2]) * 16)
            if not attempt:
                conn.execute("INSERT INTO items VALUES (7, 'restored', NULL)")
                expected.append((7, "restored", None))
    print("Cold SQL restore retained database identity, accepted writes and restarted.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        check(*sys.argv[1:], Path(directory))
