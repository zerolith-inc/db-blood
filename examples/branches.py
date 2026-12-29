"""Run the fixed two-key example against the local Blood storage engine."""
from pathlib import Path
from subprocess import check_output, run
from tempfile import TemporaryDirectory


def read_views(output):
    # branchcheck prints one "view <branch> <version> <hex key>=<hex value> ..." per branch.
    views = {}
    for line in output.splitlines():
        if line.startswith("view "):
            _, branch, _, *pairs = line.split()
            rows = {}
            for pair in pairs:
                key, value = pair.split("=")
                rows[bytes.fromhex(key)] = bytes.fromhex(value).decode()
            views[branch] = f"{rows.get(b'1', '(absent)')}, {rows.get(b'2', '(absent)')}"
    return views


with TemporaryDirectory() as root:
    probe = Path(root) / "branchcheck"
    database = Path(root) / "db"
    database.mkdir()
    run(["blood", "build", "zerolith.branchcheck.main", "--release", "-o", probe], check=True)

    def step(action):
        return check_output([probe, database, action, "-"], text=True)

    step("init")
    step("seed")
    print(f"{'Operation':<25} {'main (1, 2)':<18} trial (1, 2)")
    for action, label in [
        ("fork", "Fork trial from main"),
        ("parent", "Update 1 on main"),
        ("child", "Delete 1, edit 2 on trial"),
        ("inspect", "Reopen the store"),
    ]:
        views = read_views(step(action))
        print(f"{label:<25} {views['0']:<18} {views['2']}")
