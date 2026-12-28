# Permission revocation and retries of administrative operations

Each retry of an administrative operation first checks the caller's current permissions. If the caller regains permission and resubmits the same creation request, the system returns the original branch ID. That ID reports the original outcome. It does not restore permissions on old SQL connections.

The [acceptance procedure](../.ael/authority_retry.k) combines the permission and request ID rules in the [management API and CLI contract](../.ael/control.k) with [recovery after a leader change](../.ael/quorum.k).

## Example after a lost response

A user creates trial from main in the same database. The creation commits with branch ID A, but the response never arrives. A second attempt to create trial with a different request ID fails because the name is already in use. The system records this outcome too.

An administrator separately grants the user SQL permissions on A. The user submits two requests to fetch one row each from the same portal on A. On another connection, the user prepares a write and stops just before commit. The administrator's CLI also resolves trial to A and prepares a drop request. Its first transmission never reaches the server.

| Sequence of operations | Expected result |
| --- | --- |
| Start the first fetch and revoke the user's administrative and SQL permissions. Change leaders and retry the creation request. | The service is unavailable during recovery. After recovery, the original result remains private until the user regains permission. |
| Retire A and restore only the administrative permission required for the original creation request. Retry the request that failed because of the duplicate name. | The system returns the recorded duplicate-name error even though trial is available again. |
| The administrator recreates trial as B and retries the old drop request. | The request still targets A. B survives. |
| Finish the first fetch and start the next one. Try to commit the write on the other connection. | Only the first row may be returned from the pinned branch A. The queued second fetch and the write commit are denied. |
| Reuse the original request ID three times, first with the original payload, then a different payload, then the original payload again. | The responses are A, a request payload conflict, and A, in that order. B, the permissions, and the stored results remain unchanged. |

## Scope of the checks

Starting from the initial state above, the [finite model](../formal/AuthorityRetry.tla) allows repeated retries and at most one occurrence each of revocation, restoration of administrative permission, branch retirement, name reuse, and a leader change. During recovery, the model keeps the administrative state agreed on by consensus separate from the state used to answer requests. The [configured checks](../formal/AuthorityRetry.cfg) verify that the two states match after recovery. They also check each response, the decisions at fetch start and write commit, whether an in-flight fetch can finish, and which row it returns.

The model also checks what happens when administrative permission is restored while A is still active. If both fetches and writes consult the same incorrect permission, checking their decisions alone can miss the error. The model therefore compares permissions before and after the change to verify that only administrative permission can be restored from the revoked state.

The [reachability and counterexample tests](../formal/negative/authority_retry.py) verify that the original transition rules allow all 17 operations in the example to run to completion. The tests then change one transition at a time in a temporary copy and check that TLC reports the corresponding violation and sequence of operations in each case.

| Injected fault | Check that detects it |
| --- | --- |
| During recovery, restore the permissions that were revoked | `RecoveredRegistry` |
| Let the new leader return the original result to an unauthorized user | `RetryAnswer` |
| Replace the original creation result with B, which has the same name | `RetryAnswer` |
| Resolve the name again at drop time and retire B | `DropTarget` |
| Resume fetching after recovery despite revocation if one row has already been fetched | `FetchBoundary` |
| Allow a write to commit with administrative permission alone | `WriteBoundary` |
| Restore SQL permissions when restoring administrative permission | `ManagementOnly` |

Run `nix develop -c python3 -I formal/negative/authority_retry.py` from the repository root. The exhaustive check of the original model is part of `nix develop -c bash formal/check.sh`.

This example starts with two results already agreed on by consensus and covers the case where SQL execution survives the leader change. It combines consensus and publication into a single operation. [Quorum](../formal/Quorum.tla) checks elections and replication separately. Tests of the Blood implementation still need to cover expiration checks and isolation across databases, customer branches, and users. They also need to cover actual WAL handling and response loss, connection loss, CLI request persistence, SQL row data, and communication.
