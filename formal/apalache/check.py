"""Run each bounded TLA+ check against a known fault and then the real model."""

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

FORMAL = Path(__file__).resolve().parents[1]


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f"Expected exactly one occurrence of {old!r}")
    return text.replace(old, new)


def annotate(source, types):
    # Match both declarations exactly. Insert comments only, keeping TLC's operators.
    names = ", ".join(types)
    typed = ", ".join(f"(* @type: {kind}; *) {name}" for name, kind in types.items())
    source = replace_once(source, f"VARIABLES {names}\n", f"VARIABLES {typed}\n")
    variables = f"vars == <<{names}>>"
    kinds = ", ".join(types.values())
    return replace_once(source, variables, f"(* @type: <<{kinds}>>; *) {variables}")


def run(model, source, invariants, depth, expected=None):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"{model}.tla"
        path.write_text(source)
        result = subprocess.run(
            ["apalache-mc", "--run-dir=run", "check", "--smt-solver=z3",
             "--init=Init", "--next=Next", f"--length={depth}",
             f"--inv={','.join(invariants)}", path.name],
            cwd=tmp, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            # SANY writes standard modules into the JVM temp directory.
            env={**os.environ, "JAVA_TOOL_OPTIONS": f'-Djava.io.tmpdir="{tmp}"'},
            timeout=120,
        )
        log = result.stdout
        trace = Path(tmp) / "run/violation1.itf.json"
        states = json.loads(trace.read_text())["states"] if trace.exists() else []
        if states:
            print(f"{model} trace: {json.dumps(states)}", flush=True)

        conditions = re.findall(r"VCGen produced (\d+) verification condition", log)
        checked = (
            bool(invariants)
            and depth > 0
            and "# APALACHE version: 0.63.0 " in log
            and len(conditions) == len(invariants)
            and all(int(count) > 0 for count in conditions)
            and all(f"State 0: state invariant {i} holds." in log
                    for i in range(sum(map(int, conditions))))
        )
        if expected is not None:
            passed = (
                result.returncode == 12
                and re.search(rf"State {depth}: state invariant \d+ violated\.", log)
                and len(states) == depth + 1
                and expected.items() <= states[-1].items()
            )
        else:
            passed = (
                result.returncode == 0 and not states
                and f"Checker reports no error up to computation length {depth} " in log
                and all(f"State {step}: state invariant 0 holds." in log
                        for step in range(depth + 1))
            )
        if not checked or not passed:
            outcome = "known violation" if expected else "bounded success"
            raise SystemExit(f"{log}\n{model}: expected {outcome} at depth {depth}")


def check(model, types, invariants, bound, mutation, steps, expected):
    cfg = (FORMAL / f"{model}.cfg").read_text()
    if re.findall(r"^INVARIANT (.+)$", cfg, re.MULTILINE) != [" ".join(invariants)]:
        raise ValueError(f"{model}: TLC invariants changed, review the cross-check")
    source = annotate((FORMAL / f"{model}.tla").read_text(), types)
    run(model, replace_once(source, *mutation), invariants, steps, expected)
    run(model, source, invariants, bound)
    print(f"Apalache {model}: counterexample at {steps}, "
          f"checked {', '.join(invariants)} through {bound}", flush=True)


check("Visibility", dict(parent="Str", base="Str", delta="Str"),
      ["DeleteHidesBase", "PutShadowsBase"], 4,
      ('"delete" -> "none"', '"delete" -> base'), 2, dict(delta="delete"))

check("Retention", dict(child="Str", grandchild="Str", wal="Bool", image="Str"),
      ["NoResurrection"], 6,
      ('~Pinned \\/ image = "published"', '~Pinned \\/ image = "staged"'), 2,
      dict(child="live", image="staged", wal=False))

check("Outcome", dict(decision="Str", evidence="Str", row="Int", reply="Bool", lookup="Str", tick="Bool"),
      ["Evidence"], 6,
      ("THEN 1 ELSE 0", "THEN 0 ELSE 0"), 1,
      dict(decision="committed", evidence="committed", row={"#bigint": "0"}))

check("Extended", dict(block="Str", discard="Bool", committed="Bool", staged="Bool", event="Str"),
      ["IdleIsClean"], 6,
      ("staged' = committed /\\ UNCHANGED", "staged' = staged /\\ UNCHANGED"), 2,
      dict(block="idle", event="sync_error", staged=True, committed=False))
