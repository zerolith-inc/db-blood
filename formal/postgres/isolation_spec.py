"""Parse PostgreSQL isolation specs and execute bounded multi-session permutations."""
import re
import time

import psycopg
from psycopg import pq

SPEC_TOKEN_RE = re.compile(
    r"""
    (?P<space>[ \t\r\f\n]+)
    | (?P<comment>\#[^\n\r]*)
    | (?P<sql>\{[ \t\r\f]*(?P<sql_body>.*?)[ \t\r\f]*\})
    | (?P<qident>"(?:""|[^"\n])*")
    | (?P<int>[0-9]+)
    | (?P<punct>[,()*])
    | (?P<ident>[A-Za-z\x80-\xff_][A-Za-z\x80-\xff_0-9$]*)
    """,
    re.S | re.X,
)
SPEC_KEYWORDS = frozenset({"notices", "permutation", "session", "setup", "step", "teardown"})


def parse_isolation_spec(text):
    pos = 0
    tokens = []
    while pos < len(text):
        match = SPEC_TOKEN_RE.match(text, pos)
        if not match:
            raise ValueError(f"isolation spec lex error at offset {pos}: {text[pos:pos + 32]!r}")
        pos = match.end()
        kind = match.lastgroup
        if kind in ("space", "comment"):
            continue
        if kind == "sql":
            tokens.append(("sqlblock", match.group("sql_body")))
        elif kind == "qident":
            tokens.append(("ident", match.group()[1:-1].replace('""', '"')))
        elif kind == "int":
            tokens.append(("int", int(match.group())))
        elif kind == "punct":
            tokens.append((match.group(), match.group()))
        elif kind == "ident":
            val = match.group()
            tokens.append((val if val in SPEC_KEYWORDS else "ident", val))

    idx = 0

    def peek():
        return tokens[idx] if idx < len(tokens) else (None, None)

    def take(expected=None):
        nonlocal idx
        if idx >= len(tokens):
            raise ValueError(f"unexpected EOF waiting for {expected}")
        tok = tokens[idx]
        if expected is not None and tok[0] != expected:
            raise ValueError(f"expected {expected}, got {tok}")
        idx += 1
        return tok[1]

    setups = []
    while peek()[0] == "setup":
        take("setup")
        setups.append(take("sqlblock"))
    teardown = None
    if peek()[0] == "teardown":
        take("teardown")
        teardown = take("sqlblock")
    sessions = []
    step_owner = {}
    while peek()[0] == "session":
        take("session")
        sname = take("ident")
        ssetup = None
        if peek()[0] == "setup":
            take("setup")
            ssetup = take("sqlblock")
        steps = []
        while peek()[0] == "step":
            take("step")
            stname = take("ident")
            if stname in step_owner:
                raise ValueError(f"duplicate step {stname}")
            step_owner[stname] = len(sessions)
            steps.append((stname, take("sqlblock")))
        if not steps:
            raise ValueError(f"session {sname} defines no steps")
        steardown = None
        if peek()[0] == "teardown":
            take("teardown")
            steardown = take("sqlblock")
        sessions.append({"name": sname, "setup": ssetup, "steps": steps, "teardown": steardown})
    if not sessions:
        raise ValueError("isolation spec defines no sessions")

    permutations = []
    while peek()[0] == "permutation":
        take("permutation")
        psteps = []
        while peek()[0] == "ident":
            stname = take("ident")
            if stname not in step_owner:
                raise ValueError(f"unknown step {stname} in permutation")
            blockers = []
            if peek()[0] == "(":
                take("(")
                while True:
                    if peek()[0] == "*":
                        take("*")
                        blockers.append(("*", None))
                    else:
                        bname = take("ident")
                        n_notices = None
                        if peek()[0] == "notices":
                            take("notices")
                            n_notices = take("int")
                        blockers.append((bname, n_notices))
                    if peek()[0] == ",":
                        take(",")
                    else:
                        break
                take(")")
            psteps.append((stname, blockers))
        if not psteps:
            raise ValueError("empty permutation")
        permutations.append(psteps)
    if idx != len(tokens):
        raise ValueError(f"trailing tokens in spec: {tokens[idx:idx + 4]}")
    return {"setups": setups, "teardown": teardown, "sessions": sessions, "permutations": permutations}


def default_permutations(sessions, limit):
    piles = [0] * len(sessions)
    total = sum(len(s["steps"]) for s in sessions)
    acc = []
    current = []

    def recurse():
        if len(acc) >= limit:
            return
        if len(current) == total:
            acc.append(list(current))
            return
        for s_idx, sess in enumerate(sessions):
            pos = piles[s_idx]
            if pos < len(sess["steps"]):
                stname, _ = sess["steps"][pos]
                piles[s_idx] += 1
                current.append((stname, []))
                recurse()
                current.pop()
                piles[s_idx] -= 1
                if len(acc) >= limit:
                    return

    recurse()
    return acc


def drain_step_result(pgconn):
    items = []
    while True:
        res = pgconn.get_result()
        if res is None:
            break
        st = res.status
        if st == pq.ExecStatus.TUPLES_OK:
            rows = [
                [
                    None if (v := res.get_value(r, c)) is None else bytes(v).decode("utf-8", "replace")
                    for c in range(res.nfields)
                ]
                for r in range(res.ntuples)
            ]
            items.append({"rows": rows})
        elif st == pq.ExecStatus.COMMAND_OK:
            items.append({"tag": (res.command_status or b"").decode("utf-8", "replace")})
        elif st == pq.ExecStatus.EMPTY_QUERY:
            items.append({"tag": ""})
        else:
            code = res.error_field(pq.DiagnosticField.SQLSTATE)
            items.append({"error": (code.decode("utf-8", "replace") if code else "ERR")})
    return items


def poll_ready(pgconn, wait_seconds=0.02):
    deadline = time.monotonic() + wait_seconds
    while True:
        pgconn.consume_input()
        if not pgconn.is_busy():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.002)


def exec_bounded(pgconn, sql, timeout=5.0):
    pgconn.send_query(sql.encode("utf-8"))
    pgconn.flush()
    if not poll_ready(pgconn, timeout):
        return None
    return drain_step_result(pgconn)


def run_spec_on_dsn(dsn, parsed, max_permutations=2, step_timeout=2.0):
    sessions = parsed["sessions"]
    perms = parsed["permutations"] or default_permutations(sessions, max_permutations)
    perms = perms[:max_permutations]
    step_lookup = {
        stname: (s_idx, stsql)
        for s_idx, sess in enumerate(sessions)
        for stname, stsql in sess["steps"]
    }
    traces = []
    for perm in perms:
        with psycopg.connect(dsn, autocommit=True) as ctrl:
            for sql in parsed["setups"]:
                setup_items = exec_bounded(ctrl.pgconn, sql, step_timeout * 2)
                if setup_items is None:
                    return {"phase": "timeout", "step": "setup", "traces": traces}
                for r in setup_items:
                    if "error" in r:
                        return {"phase": "setup", "error": r["error"], "traces": traces}
            conns = [psycopg.connect(dsn, autocommit=True) for _ in sessions]
            try:
                for s_idx, sess in enumerate(sessions):
                    if sess["setup"]:
                        sitems = exec_bounded(conns[s_idx].pgconn, sess["setup"], step_timeout * 2)
                        if sitems is None:
                            return {"phase": "timeout", "step": f"{sess['name']}.setup", "traces": traces}
                        for r in sitems:
                            if "error" in r:
                                return {"phase": "session_setup", "error": r["error"], "traces": traces}

                waiting = None
                perm_events = []
                for stname, _ in perm:
                    s_idx, stsql = step_lookup[stname]
                    if waiting is not None and waiting[1] == s_idx:
                        if not poll_ready(conns[s_idx].pgconn, step_timeout):
                            return {"phase": "timeout", "step": waiting[0], "traces": traces}
                        perm_events.append((waiting[0], "completed", drain_step_result(conns[s_idx].pgconn)))
                        waiting = None

                    pgc = conns[s_idx].pgconn
                    pgc.send_query(stsql.encode("utf-8"))
                    pgc.flush()
                    if poll_ready(pgc, 0.15):
                        perm_events.append((stname, "done", drain_step_result(pgc)))
                    else:
                        if waiting is not None:
                            return {"phase": "double_wait", "step": stname, "traces": traces}
                        perm_events.append((stname, "waiting", None))
                        waiting = (stname, s_idx)

                    if waiting is not None and waiting[1] != s_idx:
                        w_pgc = conns[waiting[1]].pgconn
                        if poll_ready(w_pgc, 0.08):
                            perm_events.append((waiting[0], "completed", drain_step_result(w_pgc)))
                            waiting = None

                if waiting is not None:
                    w_pgc = conns[waiting[1]].pgconn
                    if not poll_ready(w_pgc, step_timeout):
                        return {"phase": "timeout", "step": waiting[0], "traces": traces}
                    perm_events.append((waiting[0], "completed", drain_step_result(w_pgc)))

                for s_idx, c in enumerate(conns):
                    if c.pgconn.status != pq.ConnStatus.OK:
                        try:
                            c.close()
                        except Exception:
                            pass
                        conns[s_idx] = c = psycopg.connect(dsn, autocommit=True)
                    elif c.pgconn.transaction_status != pq.TransactionStatus.IDLE:
                        exec_bounded(c.pgconn, "ROLLBACK", 1.0)
                    if sessions[s_idx]["teardown"]:
                        st_items = exec_bounded(c.pgconn, sessions[s_idx]["teardown"], step_timeout * 2)
                        if st_items is None:
                            return {"phase": "timeout", "step": f"{sessions[s_idx]['name']}.teardown", "traces": traces}
                        for r in st_items:
                            if "error" in r:
                                return {"phase": "session_teardown", "error": r["error"], "traces": traces}

                if parsed["teardown"]:
                    td_items = exec_bounded(ctrl.pgconn, parsed["teardown"], step_timeout * 2)
                    if td_items is None:
                        return {"phase": "timeout", "step": "teardown", "traces": traces}
                    for r in td_items:
                        if "error" in r:
                            return {"phase": "teardown", "error": r["error"], "traces": traces}

                traces.append(perm_events)
            finally:
                for c in conns:
                    try:
                        if c.pgconn.status == pq.ConnStatus.OK and poll_ready(c.pgconn, 0.2):
                            while c.pgconn.get_result() is not None:
                                pass
                            if c.pgconn.transaction_status != pq.TransactionStatus.IDLE:
                                exec_bounded(c.pgconn, "ROLLBACK", 1.0)
                    except Exception:
                        pass
                    try:
                        c.close()
                    except Exception:
                        pass
                if parsed["teardown"]:
                    try:
                        exec_bounded(ctrl.pgconn, parsed["teardown"], 1.0)
                    except Exception:
                        pass
    return {"phase": "ok", "error": None, "traces": traces}


def first_trace_error(run_result):
    if run_result.get("error"):
        return run_result["error"]
    for perm in run_result.get("traces", []):
        for _, _, items in perm:
            for item in items or []:
                if "error" in item:
                    return item["error"]
    return None


def has_only_unsupported(run_result):
    codes = []
    if run_result.get("error"):
        codes.append(run_result["error"])
    for perm in run_result.get("traces", []):
        for _, _, items in perm:
            for item in items or []:
                if "error" in item:
                    codes.append(item["error"])
    return bool(codes) and all(c == "0A000" for c in codes)
