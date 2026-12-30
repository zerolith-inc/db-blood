"""Mutate only a private copy. A violation must have the expected kind and a trace."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import os
import subprocess
import tempfile
import re
import json

ROOT = Path(__file__).resolve().parents[1]
# Model, changed expression, replacement, required original detector.
RULES = [
    ("BranchProtection", 'Active /\\ ttl = "none"', "Active", "Exclusive"),
    ("BranchProtection", r"Active /\ ~guarded /\ ttl'", r"Active /\ ttl'", "Exclusive"),
    ("BranchProtection", r"live /\ ~guarded /\ live' = FALSE", r"live /\ live' = FALSE", "Exclusive"),
    ("ProtectedAdmission", "Branch(s) # Branch(last)", "s # last", "FairShare"),
    ("ProtectedAdmission", r"StartWork == /\ queued = {}", r"StartWork == /\ TRUE", "Priority"),
    ("ProtectedAdmission", r"Recover == /\ recovery", r'Recover == /\ active = "" /\ recovery', "Reserve"),
    ("ProtectedAdmission", r"Cancel == /\ work", r'Cancel == /\ active = "" /\ work', "Reserve"),
    ("SimpleWait", 'IF free >= 2 THEN', 'IF free >= 2 /\\ probe # "fresh" THEN', "Admission"),
    ("SimpleWait", r"Finish \/ Eof", "Finish", "FrameOrder"),
    ("SimpleWait", 'Eof == /\\ probe = "partial"', 'Eof == /\\ probe \\in {"partial","buffered"}', "FrameOrder"),
    ("SimpleWait", r"Terminate \/ NextProbe", "NextProbe", "DeferredOrder"),
    ("SimpleWait", 'probe = "served" /\\ free > 1', 'probe = "served" /\\ free > 0', "Reserve"),
    ("SimpleWait", r"~Pending /\ QueryStep", r"(~Pending \/ Full) /\ QueryStep", "DeferredOrder"),
    ("SimpleWait", r"Observe \/ Reopen \/ Boundary", r"Reopen \/ Boundary", "DeferredOrder"),
    ("SimpleWait", r"Observe \/ Reopen \/ Boundary", r"Observe \/ Boundary", "DeferredOrder"),
    ("SimpleWait", "~Pending /\\ QueryStep", '(~Pending \\/ probe = "prior") /\\ QueryStep', "BoundaryOrder"),
    ("SimpleWait", "Boundary \\/ Discard \\/ Accept", "Boundary \\/ Accept", "BoundaryOrder"),
    ("SimpleWait", "~Pending /\\ QueryStep", '(~Pending \\/ probe = "recovered") /\\ QueryStep', "Priority"),
    ("SimpleWait", "~Pending /\\ QueryStep", '(~Pending \\/ probe = "restored") /\\ QueryStep', "Priority"),
    ("SimpleWait", "~Pending /\\ QueryStep", '(~Pending \\/ probe = "held") /\\ QueryStep', "Priority"),
    ("SimpleWait", 'probe\' = "held" /\\ UNCHANGED free', 'probe\' = "held" /\\ free\' = 0', "Reserve"),
    ("SimpleWait", "~Pending /\\ QueryStep", '(~Pending \\/ probe = "backlog") /\\ QueryStep', "Priority"),
    ("SimpleWait", "~Pending /\\ QueryStep", '(~Pending \\/ probe = "behind") /\\ QueryStep', "Priority"),
    ("SimpleWait", "~Pending /\\ QueryStep", '(~Pending \\/ probe = "ordinary") /\\ QueryStep', "Priority"),
    ("SimpleWait", "IF free >= 2 THEN", "IF free >= 1 THEN", "Reserve"),
    ("SimpleWait", "Classify == /\\ probe", "Classify == /\\ free > 1 /\\ probe", "Reserve"),
    ("SimpleWait", "Classify \\/ Handoff", "Classify", "Service"),
    ("SimpleWait", r"Pending /\ Cancel", r'Pending /\ (IF probe = "expired" THEN UNCHANGED query ELSE Cancel)', "Service"),
    ("SimpleWait", 'Cancel == /\\ peer = "waiting"', 'Cancel == /\\ peer = "ready"', "Cancellable"),
    ("SimpleWait", 'sent \\o <<"57014","failed">>', 'sent \\o <<"update","commit","idle">>', "Once"),
    ("SimpleWait", "peer' = \"gone\"\n         /\\ locked' = FALSE",
     "peer' = \"gone\"\n         /\\ UNCHANGED locked", "Once"),
    ("SimpleWait", r"Leave == /\ ~half", r"Leave == /\ TRUE", "Once"),
    ("SimpleWait", "sent' = sent /", "sent' = Append(sent, \"begin\") /", "Once"),
    ("SimpleWait", "value' = value + 2", "value' = 2", "Once"),
    ("CommandReplay", 'Send ==\n    /\\ phase = "ready"', 'Send ==\n    /\\ phase \\in {"resolved", "ready"}', "BeforeSend"),
    ("CommandReplay", "disk' = draft", "disk' = [draft EXCEPT !.cmd.request = 2]", "Journal"),
    ("CommandReplay", "IF matches THEN disk ELSE Empty", "IF matches THEN Bind(cmd, owner) ELSE Empty", "BeforeSend"),
    ("CommandReplay", "saved.db = cmd.db", "TRUE", "ByName"),
    ("CommandReplay", "saved.args = cmd.args", "TRUE", "ByName"),
    ("CommandReplay", "saved.request = cmd.request", "TRUE", "ByName"),
    ("CommandReplay", "UNCHANGED <<original, owner, disk, input>>", r"disk' = Empty /\ UNCHANGED <<original, owner, input>>", "Survives"),
    ("CommandReplay", 'IF matches THEN "ready" ELSE "refused"', 'IF matches THEN "ready" ELSE IF disk = Empty THEN "resolved" ELSE "refused"', "ByName"),
    ("CommandReplay", 'ELSE "unknown"\n    /\\ UNCHANGED', 'ELSE "resolved"\n    /\\ UNCHANGED', "Outcome"),
    ("CommandReplay", 'Send ==\n    /\\ phase = "ready"', 'Send ==\n    /\\ phase = "ready" /\\ owner = "A"', "CanSend"),
    ("CommandReplay", 'cmd.format = "ZCJ2"', "TRUE", "ByName"),
    ("CommandReplay", "saved.principal = cmd.principal", "TRUE", "ByName"),
    ("CommandReplay", "saved.name = cmd.name", "TRUE", "ByName"),
    ("CommandReplay", "disk' = draft", "disk' = [draft EXCEPT !.cmd.args = \"drop\"]", "Journal"),
    ("CommandReplay", "disk' = draft", "disk' = [draft EXCEPT !.cmd.db = 2]", "Journal"),
    ("CommandReplay", "draft' = Bind(cmd, id)", "draft' = Bind(cmd, owner)", "Journal"),
    ("BatchExpiry", 'Dispatch("first", "reading", now)', 'Dispatch("first", "reading", Start)', "DispatchBoundary"),
    ("BatchExpiry", 'Dispatch("update", path, now)', 'Dispatch("update", path, Start)', "DispatchBoundary"),
    ("BatchExpiry", 'Dispatch("waiting", "last", now)', 'Dispatch("waiting", "last", Start)', "ResumeBoundary"),
    ("BatchExpiry", 'Commit("implicit", now)', 'Commit("implicit", Start)', "CommitBoundary"),
    ("BatchExpiry", 'Commit("explicit", now)', 'Commit("explicit", Start)', "CommitBoundary"),
    ("BatchExpiry", "stage' = IF stage", "stage' = IF ~Live(now) THEN \"denied\" ELSE IF stage", "PinnedResult"),
    ("BatchExpiry", 'Live(t) == t < 2', 'Live(t) == t <= 2', "DispatchBoundary"),
    ("BatchExpiry", 'Dispatch("last", "rereading", now)', 'Dispatch("last", "rereading", Start)', "DispatchBoundary"),
    ("BatchExpiry", 'Commit(kind, t) ==', r'Commit(kind, t) == /\ Live(t)', "MustDecide"),
    ("BatchExpiry", "visible' = Live(t)\n    /\\ stage' = IF visible'", "visible' = TRUE\n    /\\ stage' = IF Live(t)", "Publication"),
    ("HistoryClock", "Max(t, floor)", "t", "Retained"),
    ("HistoryClock", "Max(t, floor) /\\ disk' = floor'", "Max(t, floor) /\\ disk' = disk", "Durable"),
    ("HistoryClock", "floor' = disk", "floor' = 2", "Durable"),
    ("HistoryClock", "Max(token, floor)", "floor", "Checked"),
    ("HistoryClock", "Max(floor, token)", "floor", "Recorded"),
    ("HistoryClock", "floor' <= 3", "floor' < 3", "Retained"),
    ("ExpiryFloor", "~Crossing", "TRUE", "BeforeReply"),
    ("ExpiryFloor", "AppendFrame(<<now, 0>>)", "AppendFrame(<<now, 1>>)", "Preserve"),
    ("ExpiryFloor", "AppendFrame(<<now, 0>>)", "AppendFrame(<<2, 0>>)", "Preserve"),
    ("ExpiryFloor", "live' = Replay(root, wal)", "live' = root", "Durable"),
    ("ExpiryFloor", "AppendFrame(<<live.floor, 1>>)", "AppendFrame(<<1, 1>>)", "Preserve"),
    ("ExpiryFloor", "root' = Image(live.floor,", "root' = Image(1,", "Preserve"),
    ("ExpiryFloor", "now # 0", "TRUE", "Boundary"),
    ("ExpiryFloor", r"now < 2 /\ live.floor < 2", r'now < 2 /\ (live.floor < 2 \/ interrupted = "denied")', "Boundary"),
    ("ExpiryFloor", "now # 0", "now > 1", "Boundary"),
    ("ExpiryFloor", "Sync ==", r'Sync == /\ op # "commit"', "MustDecide"),
    ("BranchExpiry", "write' = IF Live THEN", """write' = IF deadline = 3 /\\ Live THEN write ELSE IF Live THEN""", "MustDecide"),
    ("BranchExpiry", "reader' = IF Live THEN",
     """reader' = IF deadline = 3 /\\ reader = "A" THEN reader ELSE IF Live THEN""", "MustDecide"),
    ("BranchExpiry", "    /\\ replay' = receipt", """    /\\ replay' = (IF owner = "B" THEN replay ELSE receipt)""", "MustDecide"),
    ("BranchExpiry", "receipt' = <<op,", """receipt' = <<(IF owner = "B" THEN "clear" ELSE op),""", "MustDecide"),
    ("BranchExpiry", "UNCHANGED <<now, owner, deadline, receipt, replay, attempts, drops,\n                         reader, descendant, cut>>",
     """deadline' = IF Live THEN now + 2 ELSE deadline
          /\\ UNCHANGED <<now, owner, receipt, replay, attempts, drops, reader, descendant, cut>>""", "StableDeadline"),
    ("BranchExpiry", 'Commit ==', r'Commit == /\ (deadline # 3 \/ ~Live)', "MustDecide"),
    ("BranchExpiry", 'Fetch ==', r'Fetch == /\ (now # 2 \/ reader # "A")', "MustDecide"),
    ("BranchExpiry", 'Retry ==', r'Retry ==' + '\n    ' + r'/\ owner = "A"', "MustDecide"),
    ("BranchExpiry", 'Retry ==', r'Retry ==' + '\n    ' + r'/\ receipt # <<>> /\ receipt[3]', "MustDecide"),
    ("BranchExpiry", 'Retire(cause) ==', r'Retire(cause) ==' + '\n    ' + r'/\ owner # "B"', "MustDecide"),
    ("BranchExpiry", "deadline' = IF Live", r"deadline' = IF Live \/ now = deadline", "PatchBoundary"),
    ("BranchExpiry", "THEN 0 ELSE now + 2", "THEN 0 ELSE deadline + 2", "PatchBoundary"),
    ("BranchExpiry", "deadline' = deadline\n",
     """deadline' = IF receipt[1] = "extend" /\\ receipt[3] THEN now + 2 ELSE deadline\n""", "ReplayStable"),
    ("BranchExpiry", 'IF owner = "A" THEN drops + 1 ELSE drops', "drops + 1", "OneRetirement"),
    ("BranchExpiry", 'IF owner = "A" THEN "free" ELSE owner', '"free"', "FreshIdentity"),
    ("BranchExpiry", "reader' = IF Live", "reader' = IF owner = \"A\"", "FetchBoundary"),
    ("BranchExpiry", "write' = IF Live", "write' = IF owner = \"A\"", "WriteBoundary"),
    ("BranchExpiry", 'cut /\\ reader # "running"', "cut", "Pinned"),
    ("BranchExpiry", 'reader # "running" /\\ ~descendant', 'reader # "running"', "Pinned"),
    ("BranchExpiry", 'IF cut THEN "A"', "IF cut THEN owner", "PinnedResult"),
    ("DropIndexOwner", r"held' = held \ {target}", "held' = held", "ReleaseOld"),
    ("DropIndexOwner", r'~(target = "u" /\ reader)', 'TRUE', "WaitForReader"),
    ("DropIndexOwner", "IF target = owner", "IF TRUE", "LockOwner"),
    ("DropIndexOwner", r"""held' = held \cup {"ix"}""", "held' = held", "ProtectName"),
    ("Visibility", "UNCHANGED <<base, delta>>", "base' = parent' /\\ UNCHANGED delta", "ParentIsolation"),
    ("MemberStart", "opened' = (request = current)", 'opened\' = (request = current \\/ request = "local")', "MemberOnly"),
    ("MemberStart", "claim' = claim /", """claim' = (IF claim = "free" THEN "own" ELSE claim) /""", "RetryFree"),
    ("MemberStart", 'phase = "claimed" /\\ phase\'', 'phase \\in {"sealed", "claimed"} /\\ phase\'', "ClaimFirst"),
    ("MemberStart", '/\\ phase = "checked" /', '/\\ phase \\in {"empty", "checked"} /', "CheckFirst"),
    ("TcpDecision", 'echo == cut # "dead 1"', 'echo == TRUE', "NoLateDecision"),
    ("TcpDecision", r'IF echo /\ cut # "dead 3"', 'IF echo', "NoLateDecision"),
    ("TcpDecision", r'/\ fault # "wrong request" IN', 'IN', "BoundRequest"),
    ("TcpDecision", r'IF cut # "dead 3" /\ fault \notin {"old echo", "lost echo"}', 'IF cut # "dead 3"', "SameExchange"),
    ("TcpDecision", "THEN voter ELSE authorized", "THEN voter ELSE voter", "PublishedBeforeReply"),
    ("TcpDecision", r'IF cut # "dead 1" /\ fault \notin {"lost reply", "wrong reply"}', 'IF cut # "dead 1"', "ExactReply"),
    ("TcpDecision", "op, fault, phase, authorized, voter, reply, leader>>",
     'op, fault, phase, authorized, voter, reply>> /\\ leader\' = "A"', "ReadFence"),
    ("TcpDecision", 'THEN leader ELSE reply', 'THEN leader ELSE leader', "DurableSuccess"),
    ("TcpDecision", 'IF cut = "dead 1" THEN "done" ELSE "success"', '"success"', "DurableSuccess"),
    ("ArchiveClose", "~Serialize \\/ ~pending", "TRUE", "Survives"),
    ("PeerDecision", "current == epoch = 1", "current == TRUE", "NoLateDecision"),
    ("PeerDecision", "THEN published' ELSE", "THEN AB ELSE", "PublishedBeforeReply"),
    ("PeerDecision", r"epoch = 1 /\ live IN", "epoch = 1 IN", "NoLateDecision"),
    ("PeerDecision", "pending' = pending", "pending' = FALSE", "NoRollback"),
    ("PeerDecision", "IF pending THEN <<>> ELSE A", "A", "NoRollback"),
    ("PeerDecision", "received' = AB", "received' = A", "Recovered"),
    ("Handoff", "Distinct(votes')", "Len(votes')", "DistinctVotes"),
    ("Handoff", r"epoch = leader /\ batch = wal[leader]", "epoch = leader", "DistinctVotes"),
    ("Handoff", "term' = promise", "term' = 1", "DurableFence"),
    ("Handoff", "AcceptOld == term = 1", "AcceptOld == TRUE", "RejectOld"),
    ("Handoff", r" >= 2 /\ Live(leader)", " >= 2", "NoAuthority"),
    ("Handoff", "IF Live(1) THEN", "IF TRUE THEN", "NoAuthority"),
    ("Handoff", "{sent, <<>>}", "{wal[1], <<>>}", "SentOnly"),
    ("Handoff", "![2] = wal[3]", "![2] = A", "Recovered"),
    ("Handoff", "![1] = wal[2]", "![1] = IF Len(@) = Len(wal[2]) THEN @ ELSE wal[2]", "Complete"),
    ("Quorum", "IF Len(wal[2]) >= Len(wal[i])", "IF Len(wal[2]) < Len(wal[i])", "Preserve"),
    ("Quorum", "THEN wal[2] ELSE wal[i]", r"THEN wal[2] \o wal[i] ELSE wal[i]", "ElectionSource"),
    ("RequestRecovery", "Append(wal, Proposal)",
     "Append(wal, [Proposal EXCEPT !.result = Missing])", "DurableResults"),
    ("RequestRecovery", "root' = live",
     r"root' = [live EXCEPT !.results = [r \in Requests |-> IF live.results[r].id = 0 THEN Missing ELSE live.results[r]]]",
     "DurableResults"),
    ("RequestRecovery", "THEN saved ELSE Mismatch",
     r"THEN [saved EXCEPT !.id = IF @ # 0 /\ live.name # 0 THEN live.name ELSE @] ELSE Mismatch", "StableReply"),
    ("RequestRecovery", "IF ttl = saved.ttl THEN saved ELSE Mismatch", "saved", "StableReply"),
    ("RequestRecovery", "Answer(r, ttl, Missing)", "Answer(r, 10, Missing)", "InputIdentity"),
    ("RequestRecovery", "[pending EXCEPT !.result = live.results[pending.key]]",
     r"IF pending.key = 2 /\ live.results[1] # Missing THEN Answer(1,live.results[1].ttl,live.results[1]) "
     "ELSE [pending EXCEPT !.result = live.results[pending.key]]", "InputIdentity"),
    ("RequestRecovery", "IN reply' = Answer(r, ttl, result)",
     r"IN reply' = IF r = 2 /\ interrupted # <<>> THEN Answer(r, saved.ttl, saved) ELSE Answer(r, ttl, result)", "InputIdentity"),
    ("Admission", 'StartFetch == /\\ agent = "queued" /\\ valid',
     'StartFetch == /\\ agent = "queued"', "Dispatch"),
    ("WorkReservation", 'outcome = "unknown"', "FALSE", "Conservation"),
    ("WorkReservation", "Sub(reserved,<<1,2>>)", "Zero", "Conservation"),
    ("Budget", "spentBytes' = spentBytes + i", "spentBytes' = spentBytes", "Accounting"),
    ("Returning", "        /\\ UNCHANGED published", "        /\\ published' = 3", "PrivateUntilSync"),
    ("Returning", "staged' = 3", "staged' = position'", "WholeBatch"),
    ("Returning", "staged' = staged", "staged' = 0", "KeepWrites"),
    ("Returning", "IF capped THEN n ELSE left", "IF capped THEN n ELSE 3", "Completion"),
    ("Returning", """event' = "error" /\\ staged' = 0""", """event' = "error" /\\ staged' = staged""", "AtomicSync"),
    ("Extended", "IF discard THEN committed ELSE staged", "staged", "PublishOnlyOnSuccess"),
    ("ForkOrder", "cut' = parent", "cut' = requested", "PublicationOrder"),
    ("Outcome", """row' = IF d = "committed" THEN 1 ELSE 0""", "row' = 0", "Evidence"),
    ("Rebind", r"""event' = "idle" /\ portal' = 0""", r"""event' = "idle" /\ portal' = portal""", "NoStalePortal"),
    ("Rebind", "UNCHANGED <<prepared, width>>", r"prepared' = 0 /\ UNCHANGED width", "Lifetime"),
    ("Rebind", "IF prepared = width", "IF prepared # 0", "Revalidate"),
    ("PortalError", 'IF tx = "T" /\\ portal = "end"', 'IF portal = "end"', "Recovery"),
    ("PortalError", '''action' = "plan" -> "empty"''', '''action' = "plan" -> "command"''', "FailureStage"),
    ("PortalError", '''IF action' = "simpleInsert" \\/ portal = "end"''', 'IF portal = "end"', "SimpleBoundary"),
    ("PortalView", 'THEN pin ELSE', 'THEN <<head, pin[2]>> ELSE', "Snapshot"),
    ("PortalView", 'THEN pin ELSE', 'THEN <<pin[1], edits>> ELSE', "Snapshot"),
    ("PortalView", """state' = "drained" /""", """state' = "absent" /""", "Lifetime"),
    ("PortalView", """state' = "drained" /\\ pin' = "none"\n""",
     """state' = "drained" /\\ pin' = pin\n""", "Release"),
    ("Portals", r"Names \ failed : owner[p]", "Names : owner[p]", "ScanUse"),
    ("Portals", '0, 0, "55000">>', '0, 0, "complete">>', "FailedPortal"),
    ("Portals", 'IF capped THEN "suspended" ELSE "complete"', '"complete"', "Movement"),
    ("Quorum", "shown[e] # None /\\ Round(e)", "shown[e] # None", "Responses"),
    ("RecoveryOrder", "(1..Applied) \\ sent", "(1..Complete) \\ sent", "WholePrefix"),
    ("RecoveryOrder", r"wal' \in (3 * synced)..wal", r"wal' \in (3 * synced)..6", "CrashPrefix"),
    ("Retention", 'Trim == /\\ wal /\\ (~Pinned \\/ image = "published")',
     'Trim == /\\ wal /\\ (~Pinned \\/ image # "absent")', "NoResurrection"),
    ("Review", "main = 0 /\\ valid /\\ authorized /\\ winner = 0",
     "main = 0 /\\ valid /\\ winner = 0", "Fresh"),
    ("Transaction", "result' = <<result[1], cut[2], own>>",
     "result' = <<result[1], committed[2], own>>", "StatementView"),
    ("SavepointScopes", "current' = IF saved = <<>> THEN Initial ELSE saved[Len(saved)]",
     "current' = IF saved = <<>> THEN Initial ELSE saved[1]", "Boundaries"),
    # Keep Error correct so the wrong same-name target first appears on ROLLBACK TO.
    ("SavepointScopes", "current' = IF saved = <<>> THEN Initial ELSE saved[Len(saved)]",
     "current' = IF saved = <<>> THEN Initial ELSE IF failed THEN saved[1] ELSE saved[Len(saved)]", "Boundaries"),
    ("CounterRead", 'observer = "active" /\\ Visible', 'FALSE', "NoCycle"),
    ("CounterRead", """observer' = "commit" /\\ Visible""", 'FALSE', "NoCycle"),
    ("CounterRead", """observer' = "commit" /\\ Visible""", 'Visible', "SelfOnly"),
    ("CounterRead", "Relevant(Counter) \\subseteq skip",
     r'(Relevant(Counter) \ {i \in kept : log[i] = "delete"}) \subseteq skip', "NoLostConflict"),
    ("CounterRead", "THEN skip \\cup {Len(log')}", 'THEN skip', "SelfOnly"),
    ("CounterRead", "Relevant(Span) \\subseteq mask", "Relevant(Counter) \\subseteq mask", "NoLostConflict"),
    ("SerialPivot", 'doomed[t] \\/ (firstOut[t] # 0 /\\ Incoming(t, k))', "FALSE", "NoCycle"),
    ("SerialPivot", "IF conflictOut \\/ selfDoom", "IF selfDoom", "NoCycle"),
    ("SerialPivot", 'IF doomed[t]\n       THEN /\\ state\' = [state EXCEPT ![t] = "rejected"]',
     'IF FALSE\n       THEN /\\ state\' = [state EXCEPT ![t] = "rejected"]', "NoCycle"),
    ("SerialPivot",
     'ELSE IF doomed[t] \\/ (firstOut[t] # 0 /\\ Incoming(t, k))\n            THEN /\\ state\' = [state EXCEPT ![t] = "rejected"]\n                 /\\ held\' = Release(t)',
     'ELSE IF doomed[t] \\/ (firstOut[t] # 0 /\\ Incoming(t, k))\n            THEN /\\ state\' = [state EXCEPT ![t] = "rejected"]\n                 /\\ held\' = held \\cup {<<t, k>>}',
     "LockReleasedOnReject"),
    ("SerialPivot", "firstOut[t] # 0 /\\ Incoming(t, k)",
     '(firstOut[t] # 0 /\\ Incoming(t, k)) \\/ (\\E r \\in Tx \\ {t} : state[r] = "active" /\\ k \\in reads[r])',
     "DeferActiveWriters"),
    ("SerialPivot", "~(ReadOnly(r) /\\ cut[r] < fOut)", "TRUE", "SoundRejection"),
    ("SerialPivot", 'state[r] = "active" /\\ ~doomed[r]',
     'state[r] \\in {"active", "aborted"} /\\ ~doomed[r]', "SoundRejection"),
    ("SerialPivot", "IF rCut >= wCut THEN TRUE\n    ELSE ~\\E m \\in Committed :",
     "IF TRUE THEN TRUE\n    ELSE ~\\E m \\in Committed :", "SoundRejection"),
    ("SafeSnapshot", "IF Unsafe(cut[\"D\"])", "IF FALSE", "NoCycle"),
    ("SafeSnapshot", "firstOut[p] # 0", "TRUE", "KeepSafeCut"),
    ("SafeSnapshot", "CancelWait ==\n    /\\ state[\"D\"] = \"waiting\"\n    /\\ ~cancelled\n    /\\ state' = [state EXCEPT ![\"D\"] = \"new\"]\n    /\\ wait' = {}",
     "CancelWait ==\n    /\\ state[\"D\"] = \"waiting\"\n    /\\ ~cancelled\n    /\\ state' = [state EXCEPT ![\"D\"] = \"new\"]\n    /\\ wait' = wait",
     "CancelClearsWait"),
    ("AllocationOrder", "Max(high, live) + 1", "high + 1", "Disjoint"),
    ("AllocationOrder", "Max(high, live) + 1", 'Max(IF mode = "RR" THEN Cut ELSE high, live) + 1', "Disjoint"),
    ("AllocationOrder", "Max(high, ticket[t])", "ticket[t]", "PrivateBatch"),
    ("AllocationOrder", "1..Cut", "1..Len(rows)", "FixedView"),
    ("AllocationOrder", 'IF mode = "OID" THEN next ELSE high', "high", "SharedDurable"),
    ("AllocationOrder", "high' = high\n", """high' = IF mode = "OID" THEN 0 ELSE high\n""", "SharedDurable"),
    ("AllocationOrder", "<<ticket[t], high,", '<<IF mode = "OID" THEN high ELSE ticket[t], high,', "SameStatement"),
    ("AllocationOrder", "Blocked(t) == mode", "Blocked(t) == FALSE /\\ mode", "Dependency"),
    ("AllocationOrder", "Stale == mode", "Stale == FALSE /\\ mode", "Dependency"),
    ("Visibility", 'delta = "delete" -> "none"', 'delta = "delete" -> base', "DeleteHidesBase"),
    ("NamedBindings", "Bind(p,v) ==", r"Bind(p,v) == /\ FALSE", "CanBind"),
    ("NamedBindings", "<<plan,v,head>>", "<<3-plan,v,head>>", "Capture"),
    ("NamedBindings", "<<plan,v,head>>", "<<plan,3-v,head>>", "Capture"),
    ("NamedBindings", "![p] = head]", "![p] = 0]", "Capture"),
    ("NamedBindings", "row == <<bound[p][1],", "row == <<IF plan = 0 THEN bound[p][1] ELSE plan,", "Result"),
    ("NamedBindings", "bound[p][2], pin[p]", "3-bound[p][2], pin[p]", "Result"),
    ("NamedBindings", "bound[p][2], pin[p]", "bound[p][2], head", "Result"),
    ("NamedBindings", "THEN <<>> ELSE row", "THEN bound[p] ELSE row", "Result"),
    ("NamedBindings", "    /\\ pin' = [pin EXCEPT ![p] = 0]\n    /\\ UNCHANGED <<plan,head,bound>>",
     "    /\\ pin' = Empty\n    /\\ UNCHANGED <<plan,head,bound>>", "Independent"),
    ("NamedBindings", "[bound EXCEPT ![p] = Vacant]", "bound", "Closed"),
    ("TupleLockChain", "ELSE IF ~ChainConflicts(mode, lSnapRow, head)\n               THEN /\\ lState' = \"locked\"\n                    /\\ lObserved' = lSnapRow",
     "ELSE IF ~ChainConflicts(mode, lSnapRow, head)\n               THEN /\\ lState' = \"locked\"\n                    /\\ lObserved' = head", "KeyShareSnapshotRetention"),
    ("TupleLockChain", "ELSE IF ~ChainConflicts(mode, lSnapRow, head)\n               THEN /\\ lState' = \"locked\"\n                    /\\ lObserved' = lSnapRow",
     "ELSE IF ~ChainConflicts(mode, lSnapRow, head) /\\ level = \"RC\"\n               THEN /\\ lState' = \"locked\"\n                    /\\ lObserved' = lSnapRow", "KeyShareSnapshotRetention"),
    ("TupleLockChain", "ELSE IF level \\in {\"RR\", \"S\"}\n                    THEN /\\ lState' = \"aborted_40001\"",
     "ELSE IF FALSE /\\ level \\in {\"RR\", \"S\"}\n                    THEN /\\ lState' = \"aborted_40001\"", "ConflictingUpdateResolution"),
    ("TupleLockChain", "ELSE IF level \\in {\"RR\", \"S\"}\n                    THEN /\\ lState' = \"aborted_40001\"",
     "ELSE IF level \\in {\"RC\", \"RR\", \"S\"}\n                    THEN /\\ lState' = \"aborted_40001\"", "ConflictingUpdateResolution"),
    ("TupleLockChain", "~(wState = \"active\" /\\ ConflictsWithWrite(mode, wLock))",
     "TRUE", "LockExclusion"),
    ("TupleLockChain", "w2Blocked' = ConflictsWithWrite(mode, reqLock)",
     "w2Blocked' = FALSE", "TraversedLockProtectsSuccessor"),
    ("AsyncNotify", "inbox' = IF listening THEN pending ELSE <<>>",
     "inbox' = IF listening \\/ staged THEN pending ELSE <<>>", "Visibility"),
    ("AsyncNotify", "inbox' = IF listening' THEN inbox ELSE <<>>",
     "inbox' = inbox", "Visibility"),
    ("AsyncNotify", "pending' = SubSeq(pending,1,saved-1)",
     "pending' = pending", "SavepointRollback"),
    ("AsyncNotify", "Deliver == /\\ ~busy /\\ listening /\\ inbox # <<>>",
     "Deliver == /\\ listening /\\ inbox # <<>>", "IdleDelivery"),
    ("AsyncNotify", "IF p \\in At(pending) THEN pending ELSE Append(pending,p)",
     "Append(pending,p)", "Unique"),
]


def mutate(path, src, dst):
    code = (ROOT / path).read_text()
    if code.count(src) != 1 or src == dst:
        raise ValueError((path, src))
    return code.replace(src, dst)


def reject_tla(rule):
    model, src, dst, invariant = rule
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, model + ".tla").write_text(mutate(model + ".tla", src, dst))
        Path(tmp, model + ".cfg").write_bytes((ROOT / (model + ".cfg")).read_bytes())
        # TLC extracts standard modules into java.io.tmpdir and removes them on exit.
        options = os.environ.get("JAVA_TOOL_OPTIONS", "")
        env = dict(os.environ, JAVA_TOOL_OPTIONS=f'{options} "-Djava.io.tmpdir={tmp}"')
        result = subprocess.run(["tlc", "-workers", "1", model], cwd=tmp, env=env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90)
        trace = result.stdout
        if not (result.returncode in (12, 13) and
                re.search(rf"(?:Invariant|Action property) {invariant} is violated", trace)
                and "State 2:" in trace):
            raise AssertionError((model, result.returncode, trace[-2400:]))
        return f"TLC rejected {model} through {invariant}"


def reject_tla_rules():
    # Each JVM has its own scratch directory. Consume in rule order so failures
    # propagate and the evidence stream stays identical to a serial run.
    workers = max(2, min(8, os.cpu_count() or 2))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for witness in pool.map(reject_tla, RULES):
            print(witness, flush=True)


def reject_other_rules():
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)

        def run(*args, timeout=60):
            return subprocess.run(args, cwd=tmp, text=True, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, timeout=timeout)

        # Retaining only positive entries loses the tombstone proof obligation.
        (tmp / "RetainedIndex.lean").write_text(mutate(
            "RetainedIndex.lean", "decide (winner c xs = some x)",
            "decide (winner c xs = some x) && x.row.isSome"))
        result = run("lean", "-DwarningAsError=true", "RetainedIndex.lean")
        if result.returncode != 1 or "⊢ x.row.isSome = true" not in result.stdout:
            raise AssertionError(result)
        print("Lean rejected compaction without winning tombstones")

        (tmp / "Masked.als").write_text(mutate(
            "Masked.als", "(Fork + Restore) - Marked", "(Fork + Restore)"))
        result = run("alloy6", "exec", "-q", "-t", "none", "-o", "unsafe", "-c", "*", "Masked.als")
        check = json.loads((tmp / "unsafe/receipt.json").read_text())["commands"]["Isolation"]
        if result.returncode != 1 or check["type"] != "check" or not check["solution"]:
            raise AssertionError(result)
        print("Alloy rejected approval of masked descendants")

        (tmp / "Budget.smt2").write_text(mutate(
            "Budget.smt2", "(<= extra (mod", "(< extra (mod"))
        solver = run("z3", "-T:15", "Budget.smt2")
        if solver.returncode != 0 or solver.stdout.split() != ["sat", "sat"]:
            raise AssertionError(solver)
        print("Z3 rejected erroneous refusal at the exact byte limit")


if __name__ == "__main__":
    if len(RULES) < 220 or len({r[0] for r in RULES}) < 40:
        raise AssertionError("missing TLC mutation")
    reject_tla_rules()
    reject_other_rules()
