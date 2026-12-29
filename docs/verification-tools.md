# Choosing verification methods

When several tools serve the same purpose, evaluate them in this order. Can they detect the faulty implementations we keep as test cases? Can they check the code we ship directly? Can they minimize and reproduce failures? How much work do they take to pin and maintain? When adding a method, show a case the existing methods miss or a guarantee only the new method provides. See the [AEL selection criteria](../.ael/evidence.k).

The [preflight guide and combined cases](preflight.md) explain which errors each method detects and how to read the results of a run.

## Direct checks in Blood

The [reference function](../visibility.blood) takes the value at the fork point and the child's change. It distinguishes an absent value from an explicit deletion. For example, if the parent's value is 255 and the child deletes it, an implementation that returns the parent's value fails. Later writes to the parent leave the child's value unchanged.

- For routine development, run `nix develop -c tools/verify blood`. It runs VM and native tests, covers all 256 byte values, and compares each of the 12 lines of release build output with Lean's expected results.
- `tools/verify kv` interrupts writes and recovery in a real [local KV](local-kv.md) process, checks full scans at each version, and verifies that the store refuses to open corrupted data. It also runs as part of `tools/verify blood`.
- `tools/verify stress` uses `std.Tape` in the VM to generate 10,000 histories of 32 operations each. After each operation it compares the result with a full copy. These generated tests run only in the VM. On failure, use the replay details in `target/evidence/blood-fuzz.json`.
- The fixed native tests also run under guard, ASan, TSan, and UBSan. UBSan covers only the C code under test. The current tests do not exercise server concurrency, so a passing TSan run cannot rule out races.

### Checking the local KV implementation against the specification

`nix develop -c tools/verify kv` runs three checks alongside the existing corruption and truncation tests.

1. [KVTrace](../formal/KVTrace.tla) generates two-step histories. Each step combines one of [two updates](local-kv.md) with one of six stop points or normal completion. The [test process](../kvcheck.blood) runs all 196 combinations and reopens the store twice at the end of each history. At every version, the test compares scans with expected results from a full copy of the dictionary and checks point reads, including deleted keys. It feeds the [recorded events](../target/evidence/kv-traces.json) back into TLC to check replay into an unpublished index, sync during recovery, completion of open, append, sync, publication, and return from the write function. TLC rejects six cases involving return before publication, a missing sync, too few or too many replay events, a missing restart, or an incomplete final open. Here `ack` means the local function returned. The OS page cache survives SIGKILL.
2. The [SimDisk test](../pkg/commit/simulation_tests.blood) interrupts the native Store before and after each of seven I/O operations on each of two writes. It also interrupts sync during each recovery. These 196 combinations are distinct from the ones in the process test above. For each combination, the test compares the initial run with two replays. Before sync completes, the test preserves the bytes already written. Once sync completes, it crashes the simulated disk. Each write can leave three states — no append, a complete WAL with the old head, or a surviving new head. The test must reach all nine pairs of states across the two writes. Once the fault clears, it checks that a new update succeeds and verifies all versions after restart.
3. The [Lean proof](../formal/IndexLookup.lean) assumes a single key's history is in ascending version order and its length fits in 64 bits. It shows that binary search, including its 64-bit mask operations, selects the last change at or before the requested version and never returns an old value after deletion. A [script](../tools/index-lookup) detects changes to the definitions of the two Blood functions manually translated into Lean. Review both versions whenever they change. The [release build comparison](../pkg/storage/lookup_tests.blood) covers eight histories and 12 points in time. The proof excludes the correctness of the translation and compiler, whether writers always preserve ascending order, and transaction isolation.

### Testing the history checker on three servers

`nix develop -c python3 -I formal/replicas.py` starts three PostgreSQL 18.7 servers in a temporary directory and connects through dedicated Unix sockets. With one standby down, it synchronously writes 1. Once that standby returns, it pauses WAL replay there and writes 2. It then stops the primary and promotes the other, synchronized standby. The [single-key real-time ordering check](../formal/register.py) must accept the read sequence `1, 2, 2` and reject `1, 2, 1, 2`, which includes the stale value observed on the paused standby. PostgreSQL itself permits standby lag.

M3 compares sequences of branch and GC operations with full copies. M4 checks uncommitted changes and the snapshot each statement reads. M7 tests partitions, leader changes, lost responses, and progress after recovery on real Blood replicas. The [verification contract](../.ael/simulation.k) assigns separate verdicts to these checks.

## Independent checks for different failure modes

| Area | Method and acceptance criteria | Limits |
| --- | --- | --- |
| Value semantics and capacity limits | Lean proves pure laws. Z3 finds an example where 64-bit addition wraps and wrongly permits an operation, then checks that a subtraction-based test against remaining capacity agrees with integer arithmetic. | Blood's implementation of arithmetic and conversions needs separate checks. |
| Ordering and permissions | TLC enumerates finite states. [Apalache](apalache.md) explores the same predicates symbolically in four models. The checks must detect a faulty transition in each model. Alloy checks the relationship between masks and ancestors. | States beyond the search bounds and liveness on real nodes are outside scope. |
| Branching and history reclamation | Hypothesis generates up to 200 operation sequences, checks reads after retention, deletion, and restore against full copies, and shrinks failing sequences. | Covers the Python reference model. |
| Recovery | The [file test](../formal/replay.py) stops the process at 13 points during writes, sync, publication, and acknowledgment. TLC replays the histories and must reject three kinds of invalid history. | The OS cache survives process termination. Power loss and the product WAL need separate tests. |
| SQL | Check the full output of 10 upstream PostgreSQL 18.7 regression tests, fixed SQL, protocol, and ORM results, and row counts from different [SQLancer](sqlancer.md) evaluation methods. Compare 32 of 64 generated trials and save the 32 excluded trials as well. | Comparison with the Blood server follows implementation. |
| Isolation levels | [Elle](elle.md) evaluates five histories and distinguishes a history allowed by snapshot isolation that violates serializability. | Fault injection and history collection on real replicas remain to be done. |
| Long-running consistency | Weekly CI runs a one-hour workload against a disposable PostgreSQL instance using four connections and targeting 100 operations per second. After restart, it checks counts, per-account balances, and the total against the history. | Evaluating product performance and durability requires measurements on the product. |

The [isolated Rust job](../verification/rust/README.md) checks reference functions and concurrent schedules in Rust. Those results apply only to the models. Its separate SQLx client runs against PostgreSQL 18.7 and the Blood release executable on `main`.

## Changes to verification

CI uses the base revision's `tools/evidence` to check AEL bindings, calls to existing SQL tests, fixed inputs, and TLC settings. On the current revision it also checks minimum execution counts and the verifiers' ability to reject errors.

For Blood changes, CI runs the tests on both revisions and compares test names, declaration hashes, and execution counts. Test declaration hashes exclude the bodies of functions called by the tests. CI therefore also uses `blood map` to enumerate functions defined in `*_tests.blood` files and compares their names and the declaration hashes from `blood show`. For example, removing the bounded range check from [`check_snapshot`](../pkg/storage/index_tests.blood) fails CI even if the AEL pins are updated. Keep test helpers in files that follow this naming convention. Review changes to verification prompted by internal API changes separately.

Changes to model semantics or rewrites of CI require separate review. Use `ael vet` and the [Phase 1 acceptance criteria](../.ael/phase1.k) to identify product behavior that still needs verification.
