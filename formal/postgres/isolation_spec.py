"""Parse PostgreSQL isolation specs and execute full multi-session permutations."""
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
                        if bname not in step_owner:
                            raise ValueError(f"unknown blocker step {bname} in permutation")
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


def all_permutations(sessions):
    piles = [0] * len(sessions)
    total = sum(len(s["steps"]) for s in sessions)
    acc = []
    current = []

    def recurse():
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

    recurse()
    return acc


def spec_permutations(parsed):
    return parsed["permutations"] or all_permutations(parsed["sessions"])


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


def query_session_blocked(ctrl_pgconn, pid, all_pids):
    """Return True/False via pg_isolation_test_session_is_blocked, or None if unsupported."""
    arr = "{" + ",".join(str(p) for p in all_pids) + "}"
    sql = f"SELECT pg_catalog.pg_isolation_test_session_is_blocked({int(pid)}, '{arr}')"
    items = exec_bounded(ctrl_pgconn, sql, 1.0)
    if not items or "rows" not in items[0] or not items[0]["rows"]:
        return None
    return items[0]["rows"][0][0] == "t"


def wait_or_complete_dispatch(ctrl_pgconn, pgc, pid, all_pids, use_server_wait, step_timeout):
    """Wait until pgc either completes (returns True) or enters a confirmed lock wait (returns False)."""
    if not use_server_wait:
        return poll_ready(pgc, 0.05), False
    deadline = time.monotonic() + step_timeout
    while True:
        pgc.consume_input()
        if not pgc.is_busy():
            return True, True
        blocked = query_session_blocked(ctrl_pgconn, pid, all_pids)
        if blocked is None:
            return poll_ready(pgc, 0.05), False
        if blocked:
            pgc.consume_input()
            return (not pgc.is_busy()), True
        if time.monotonic() >= deadline:
            return None, True
        time.sleep(0.002)


def run_spec_on_dsn(dsn, parsed, step_timeout=5.0):
    sessions = parsed["sessions"]
    perms = spec_permutations(parsed)
    step_lookup = {
        stname: (s_idx, stsql)
        for s_idx, sess in enumerate(sessions)
        for stname, stsql in sess["steps"]
    }
    traces = []
    use_server_wait = True

    for perm in perms:
        with psycopg.connect(dsn, autocommit=True) as ctrl:
            for sql in parsed["setups"]:
                setup_items = exec_bounded(ctrl.pgconn, sql, step_timeout * 2)
                if setup_items is None:
                    return {
                        "phase": "timeout",
                        "step": "setup",
                        "completed_perms": len(traces),
                        "total_perms": len(perms),
                        "traces": traces,
                    }
                for r in setup_items:
                    if "error" in r:
                        return {
                            "phase": "setup",
                            "error": r["error"],
                            "completed_perms": len(traces),
                            "total_perms": len(perms),
                            "traces": traces,
                        }

            conns = [psycopg.connect(dsn, autocommit=True) for _ in sessions]
            notices = [0] * len(sessions)
            for s_idx, conn in enumerate(conns):
                conn.add_notice_handler(lambda _diag, i=s_idx: notices.__setitem__(i, notices[i] + 1))

            try:
                for s_idx, sess in enumerate(sessions):
                    if sess["setup"]:
                        sitems = exec_bounded(conns[s_idx].pgconn, sess["setup"], step_timeout * 2)
                        if sitems is None:
                            return {
                                "phase": "timeout",
                                "step": f"{sess['name']}.setup",
                                "completed_perms": len(traces),
                                "total_perms": len(perms),
                                "traces": traces,
                            }
                        for r in sitems:
                            if "error" in r:
                                return {
                                    "phase": "session_setup",
                                    "error": r["error"],
                                    "completed_perms": len(traces),
                                    "total_perms": len(perms),
                                    "traces": traces,
                                }

                pids = [c.pgconn.backend_pid for c in conns]
                # waiting entries: [step_name, s_idx, other_step_blockers, notice_targets]
                waiting = []
                perm_events = []

                def blockers_satisfied(other_steps, notice_targets):
                    active_names = {w[0] for w in waiting}
                    if any(b in active_names for b in other_steps):
                        return False
                    for b_sidx, target_n in notice_targets:
                        conns[b_sidx].pgconn.consume_input()
                        if notices[b_sidx] < target_n:
                            return False
                    return True

                def drain_unblocked(poll_wait=0.0):
                    progressed = True
                    while progressed and waiting:
                        progressed = False
                        idx = 0
                        while idx < len(waiting):
                            w_name, w_sidx, w_others, w_notices = waiting[idx]
                            w_pgc = conns[w_sidx].pgconn
                            if poll_ready(w_pgc, poll_wait) and blockers_satisfied(w_others, w_notices):
                                perm_events.append((w_name, "completed", drain_step_result(w_pgc)))
                                waiting.pop(idx)
                                progressed = True
                            else:
                                idx += 1

                for stname, blockers in perm:
                    s_idx, stsql = step_lookup[stname]
                    for w_idx, (w_name, w_sidx, _, _) in enumerate(waiting):
                        if w_sidx == s_idx:
                            if not poll_ready(conns[s_idx].pgconn, step_timeout):
                                return {
                                    "phase": "timeout",
                                    "step": w_name,
                                    "completed_perms": len(traces),
                                    "total_perms": len(perms),
                                    "traces": traces,
                                }
                            perm_events.append((w_name, "completed", drain_step_result(conns[s_idx].pgconn)))
                            waiting.pop(w_idx)
                            drain_unblocked(0.005)
                            break

                    has_star = any(b == "*" for b, _ in blockers)
                    other_steps = [b for b, n in blockers if b != "*" and n is None]
                    notice_targets = [
                        (step_lookup[b][0], notices[step_lookup[b][0]] + n)
                        for b, n in blockers
                        if b != "*" and n is not None
                    ]

                    pgc = conns[s_idx].pgconn
                    pgc.send_query(stsql.encode("utf-8"))
                    pgc.flush()
                    ready, use_server_wait = wait_or_complete_dispatch(
                        ctrl.pgconn, pgc, pids[s_idx], pids, use_server_wait, step_timeout
                    )
                    if ready is None:
                        return {
                            "phase": "timeout",
                            "step": stname,
                            "completed_perms": len(traces),
                            "total_perms": len(perms),
                            "traces": traces,
                        }
                    if ready and not has_star and blockers_satisfied(other_steps, notice_targets):
                        perm_events.append((stname, "done", drain_step_result(pgc)))
                        drain_unblocked(0.005 if use_server_wait else 0.015)
                    else:
                        perm_events.append((stname, "waiting", None))
                        waiting.append([stname, s_idx, other_steps, notice_targets])
                        drain_unblocked(0.005 if use_server_wait else 0.01)

                deadline = time.monotonic() + step_timeout
                while waiting:
                    drain_unblocked(0.01)
                    if waiting and time.monotonic() >= deadline:
                        return {
                            "phase": "timeout",
                            "step": waiting[0][0],
                            "completed_perms": len(traces),
                            "total_perms": len(perms),
                            "traces": traces,
                        }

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
                            return {
                                "phase": "timeout",
                                "step": f"{sessions[s_idx]['name']}.teardown",
                                "completed_perms": len(traces),
                                "total_perms": len(perms),
                                "traces": traces,
                            }
                        for r in st_items:
                            if "error" in r:
                                return {
                                    "phase": "session_teardown",
                                    "error": r["error"],
                                    "completed_perms": len(traces),
                                    "total_perms": len(perms),
                                    "traces": traces,
                                }

                if parsed["teardown"]:
                    td_items = exec_bounded(ctrl.pgconn, parsed["teardown"], step_timeout * 2)
                    if td_items is None:
                        return {
                            "phase": "timeout",
                            "step": "teardown",
                            "completed_perms": len(traces),
                            "total_perms": len(perms),
                            "traces": traces,
                        }
                    for r in td_items:
                        if "error" in r:
                            return {
                                "phase": "teardown",
                                "error": r["error"],
                                "completed_perms": len(traces),
                                "total_perms": len(perms),
                                "traces": traces,
                            }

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
    return {
        "phase": "ok",
        "error": None,
        "completed_perms": len(traces),
        "total_perms": len(perms),
        "traces": traces,
    }


def first_trace_error(run_result):
    if run_result.get("error"):
        return run_result["error"]
    for perm in run_result.get("traces", []):
        for _, _, items in perm:
            for item in items or []:
                if "error" in item:
                    return item["error"]
    if run_result.get("phase") not in (None, "ok"):
        return f"incomplete:{run_result['phase']}"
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


def verdict_from_isolation(ref_obs, cand_obs):
    if cand_obs.get("phase") == "timeout":
        return "timeout", f"step {cand_obs.get('step')} timed out"
    complete = (
        ref_obs is not None
        and ref_obs.get("phase") == "ok"
        and cand_obs.get("phase") == "ok"
        and cand_obs.get("total_perms", 0) > 0
        and cand_obs.get("completed_perms") == cand_obs.get("total_perms")
        and ref_obs.get("completed_perms") == ref_obs.get("total_perms")
    )
    if complete and ref_obs == cand_obs:
        return "passed", None
    if has_only_unsupported(cand_obs):
        return "unsupported", "0A000"
    if ref_obs is not None and ref_obs.get("phase") != "ok":
        return "differed", f"reference_{ref_obs.get('phase')}"
    return "differed", first_trace_error(cand_obs)
