"""Run registered probes in fresh interpreters and report successful exits."""
import subprocess
import sys
from pathlib import Path


def main(group):
    seen = set()
    for line in Path("formal/vectors/python_cases.tsv").read_text().splitlines():
        lane, command = line.split("\t")
        if lane != group:
            continue
        if command in seen or not command.strip():
            raise ValueError(f"duplicate or empty Python case: {line}")
        seen.add(command)
        print(f"Python running: {line}", flush=True)
        subprocess.run([sys.executable, "-I", "-B", *command.split()], check=True)
        print(f"Python passed: {line}", flush=True)
    if not seen:
        raise ValueError(f"no Python cases in {group}")


if __name__ == "__main__":
    main(*sys.argv[1:])
