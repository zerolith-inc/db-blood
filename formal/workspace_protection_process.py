"""Masked lineage and origin through real forks, snapshots and recovery."""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile

import psycopg

workspace = runpy.run_path(str(Path(__file__).with_name("local_workspace.py")))
local, cli, check = (workspace[k] for k in ("local", "cli", "check"))


def scenario(exe, root):
    local["configure"](root)
    port = local["free_port"]()
    data, state = root / "db", root / "state"
    for directory in data, state:
        directory.mkdir(mode=0o700)
    os.environ.update(ZEROLITH_ADMIN_SOCKET=str(root / "operator.sock"), ZEROLITH_STATE_DIR=str(state))
    store = root / "databases"
    store.mkdir(mode=0o700)
    os.environ["ZEROLITH_DATABASES_DIR"] = str(store)
    policy = root / "policy.json"
    mask = ("branch", "mask", "demo", "--from", "main", "--policy", policy)
    rules = [dict(table_id=16384, column_id=1, type="bigint", action="synthetic", group="keys"),
             dict(table_id=16384, column_id=2, type="text", action="constant", value="fixed")]
    with local["running"](exe, data, port) as (proc, main):
        main.execute("CREATE TABLE t(k bigint PRIMARY KEY, v text)")
        main.execute("CREATE INDEX by_v ON t(v)")
        main.execute("INSERT INTO t VALUES (91,'private'),(92,'secret')")
        cut = str(workspace["catalog"]()["main"]["head"])
        for customer in ("A", "B"):
            cli("branch", "create", customer, "--from-template", "main", "--at", cut)
        # The template wrote the row A inherits. Do not name that origin,
        # but keep a visible row distinct from an absent key.
        hidden = cli("branch", "origin", "A", "--table", "t", "--key", "91", error="unavailable")
        check(sorted(hidden), ["code", "retry"])
        cli("branch", "origin", "A", "--table", "t", "--key", "93", error="not_found")
        cli("branch", "origin", "A", "--table", "absent", "--key", "91", error="not_found")
        with closing(psycopg.connect(workspace["dsn"](port, "A"), autocommit=True)) as customer:
            customer.execute("UPDATE t SET v='own' WHERE k=91")
        check(cli("branch", "origin", "A", "--table", "t", "--key", "91")["mutation"], "write")
        for args in [("branch", "mask", "lost", "--from", "main", "--policy", policy), ("review", "create", "A", "--into", "B")]:
            policy.write_text(json.dumps(dict(columns=rules)))
            check(cli(*args, "--request-id", "never-sent", error="conflict")["retry"], "lookup_request")
        cli("review", "create", "A", "--into", "B", error="conflict")
        cli("review", "create", "A", "--into", "main", error="conflict")
        policy.write_text(json.dumps(dict(columns=rules[:1])))
        cli(*mask, error="invalid")
        for bad in [dict(rules[0], type="text"), dict(table_id=16384, column_id=1, type="bigint", action="constant", value=2)]:
            policy.write_text(json.dumps(dict(columns=[bad, rules[1]])))
            cli(*mask, error="invalid")
        policy.write_text(json.dumps(dict(columns=rules)))
        masked = cli(*mask)
        check(cli("request", "show", masked["request_id"]), masked)
        # The revision follows the rules, not their order, spelling, request
        # or destination. A label or any rule change starts another one.
        revisions = []
        for name, value in [("same", dict(columns=rules[::-1])), ("default", dict(columns=[dict(r, table_branch=0) for r in rules])),
                            ("label", dict(columns=rules, revision="v2")),
                            ("rule", dict(columns=[rules[0], dict(rules[1], value="other")]))]:
            policy.write_text(json.dumps(value))
            made = cli("branch", "mask", name, "--from", "main", "--policy", policy)
            check(made["policy_label"], value.get("revision"))
            revisions.append(made["policy_revision"])
        check(len(masked["policy_revision"]), 64)
        check(revisions[:2], [masked["policy_revision"]] * 2)
        check(len({masked["policy_revision"], *revisions}), 3)
        policy.write_text(json.dumps(dict(columns=rules)))
        check(cli(*mask, "--request-id", masked["request_id"]), masked)
        export = root / "safe.zpv"
        cli("branch", "export", "demo", "--at", str(masked["version"]), "--output", export)
        check(export.read_bytes()[:4], b"ZPM2")
        check(any(word in export.read_bytes() for word in (b"private", b"secret")), False)
        cli("branch", "create", "customer", "--from-template", "demo", "--at", str(masked["id"]), error="conflict")
        cli("branch", "diff", "main", "demo", error="not_found")
        pin = cli("snapshot", "create", "safe", "--from", "demo")
        cli("branch", "create", "restored", "--snapshot", str(pin["id"]))
        cli("branch", "create", "child", "--from", "restored")
        proc.kill()
        proc.wait()
    with local["running"](exe, data, port):
        with closing(psycopg.connect(workspace["dsn"](port, "child"), autocommit=True)) as child:
            check(child.execute("SELECT * FROM t WHERE v='fixed' ORDER BY k").fetchall(), [(1, "fixed"), (2, "fixed")])
        origin = cli("branch", "origin", "child", "--table", "t", "--key", "1")
        check((origin["version"], origin["mutation"]), (masked["id"], "mask"))
        cli("review", "create", "child", "--into", "main", error="conflict")
        cli("review", "create", "main", "--into", "child", error="conflict")
        cli("branch", "diff", "main", "child", error="not_found")
        # A descendant keeps the label and revision that produced its data.
        policy.write_text(json.dumps(dict(columns=rules, revision="v2")))
        labelled = cli("branch", "mask", "labelled", "--from", "main", "--policy", policy)
        leaf = cli("branch", "create", "leaf", "--from", "labelled")
        output = root / "leaf.zpv"
        cli("branch", "export", "leaf", "--at", str(leaf["version"]), "--output", output)
        unmasked = root / "raw.zpv"
        cli("branch", "export", "main", "--at", cut, "--output", unmasked)
        check(unmasked.read_bytes()[:4], b"ZPV2")

        def bring(name, image, policy):
            data = image.read_bytes()
            args = ("branch", "import", name, "--input", image, "--admin", "postgres", "--sha256", sha256(data).hexdigest())
            receipt = cli(*args)
            fields = ("masked", "policy_revision", "policy_label")
            check({k: receipt[k] for k in fields if k in receipt}, {k: policy[k] for k in fields} if policy else {})
            check(cli(*args, "--request-id", receipt["request_id"]), receipt)
            return receipt

        # Relabelling a masked image as raw cannot keep the trusted digest.
        forged = root / "forged.zpv"
        forged.write_bytes(b"ZPV2" + output.read_bytes()[4:])
        cli("branch", "import", "forged", "--input", forged, "--admin", "postgres",
            "--sha256", sha256(output.read_bytes()).hexdigest(), error="invalid")
        bring("raw", unmasked, None)
        copies = [(bring("copy", export, masked), masked), (bring("second", output, labelled), labelled)]
    for (imported, policy_of), image in zip(copies, (export, output), strict=True):
        for restart in range(2):
            with local["running"](exe, Path(imported["data_dir"]), port) as (proc, main):
                check(main.execute("SELECT * FROM t ORDER BY k").fetchall(), [(1, "fixed"), (2, "fixed")])
                if not restart:
                    trial = cli("branch", "create", "trial", "--from", "main")
                    with closing(psycopg.connect(workspace["dsn"](port, "trial"), autocommit=True)) as conn:
                        conn.execute("UPDATE t SET v='edited' WHERE k=1")
                # Neither the import, its forks nor a restart clears the mark.
                cli("review", "create", "trial", "--into", "main", error="conflict")
                cli("review", "create", "main", "--into", "trial", error="conflict")
                cli("branch", "create", "customer", "--from-template", "main", "--at", "1", error="conflict")
                again = root / f"again-{image.stem}-{restart}.zpv"
                cli("branch", "export", "trial", "--at", str(trial["version"]), "--output", again)
                check(again.read_bytes(), image.read_bytes())
                proc.kill()
                proc.wait()
    # The exported policy also marks the next independent database.
    with local["running"](exe, data, port):
        check(bring("third", again, labelled)["policy_label"], "v2")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        scenario(sys.argv[1], Path(directory))
    print("Masked branches: export, trusted import, inherited masking, refused publication and restart checked.")
