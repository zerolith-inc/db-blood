"""Challenge native and VM Blood tests in a private copy."""
from pathlib import Path
import json
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def mutate(name, old, new):
    text = (ROOT / name).read_text()
    if text.count(old) != 1:
        raise AssertionError((name, old, text.count(old)))
    return text.replace(old, new, 1)


def reject_blood_rules():
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)

        def run(*args, timeout=180):
            return subprocess.run(args, cwd=tmp, text=True, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, timeout=timeout)

        for src in ROOT.parent.glob("*.blood"):
            (tmp / src.name).write_bytes(src.read_bytes())
        lock = ROOT.parent / "package.lock"
        if lock.exists():
            (tmp / lock.name).write_bytes(lock.read_bytes())
        shutil.copytree(ROOT.parent / "pkg", tmp / "pkg")
        # The full native population also replays the SQL fixtures.
        for pattern in ("postgres/*.jsonl", "vectors/logical_diff.tsv"):
            for src in ROOT.glob(pattern):
                target = tmp / "formal" / src.relative_to(ROOT)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, target)
        (tmp / "visibility.blood").write_text(mutate(
            "../visibility.blood", ".Delete => .None", ".Delete => base"))
        # A clean native build plus the full suite can exceed one minute on shared runners.
        result = run("blood", "test", "--json", "--engine", "native", "--skip-tag",
                     "generated,simulation", timeout=180)
        report = json.loads(result.stdout)
        if result.returncode != 1 or report["failed"] != 1 or not any(
            c["name"].endswith(".a deletion masks the inherited row")
            and c["observation"]["stop"] == "Failed" and "assert failed" in c["observation"]["detail"]
            for c in report["choices"]
        ):
            raise AssertionError(result)
        print("Blood rejected deletion that returns the inherited row")

        # A test declaration can keep its hash while calling a private copy
        # instead of the implementation. Both properties must observe a lost put.
        (tmp / "visibility.blood").write_text(mutate(
            "../visibility.blood", ".Put(value) => .Some(value)", ".Put(value) => .None"))
        result = run("blood", "test", "--json", "--engine", "vm", "--tag", "bytes,generated")
        report = json.loads(result.stdout)
        detected = {c["name"].rsplit(".", 1)[-1] for c in report["choices"]
                    if c["observation"]["stop"] == "Failed"
                    and c["observation"]["detail"] == "assertion_failed"}
        if result.returncode != 1 or report["failed"] != 2 or detected != {
            "every byte can be inherited or overwritten",
            "fork and edit histories match an eager copy",
        }:
            raise AssertionError(result)
        print("Blood rejected lost writes in both byte and generated histories")

        # Exercise the real session and transaction paths with tiny rows.
        shutil.copyfile(ROOT.parent / "visibility.blood", tmp / "visibility.blood")
        executor = tmp / "pkg/executor"
        (executor / "width.blood").write_text(mutate(
            "../pkg/executor/width.blood", "RETURNING_MAX_ALLOC: u64 = 0x3fff_ffff",
            "RETURNING_MAX_ALLOC: u64 = 255"))
        shutil.copyfile(ROOT / "negative/returning_size.blood.in", executor / "returning_size_tests.blood")
        result = run("blood", "test", "--json", "--engine", "native", "-k", "scaled RETURNING")
        report = json.loads(result.stdout)
        if result.returncode or report["picked"] != 4 or report["passed"] != 4:
            raise AssertionError(result)
        print("Blood checked scaled RETURNING tuple and DataRow bounds")


if __name__ == "__main__":
    reject_blood_rules()
