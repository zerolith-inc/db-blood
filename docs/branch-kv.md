# M3 — Local key-value storage with branches

The [Blood Database implementation](../pkg/branches/database.blood) supports multiple writable branches in a single database. A fork records the parent’s commit position in the write-ahead log (WAL). It shares the existing data without copying the parent’s rows. Subsequent updates to the parent stay on the parent, and deletions in the child leave the parent untouched.

## Try it

For a short walkthrough with decoded values, [run the branch demo](../README.md#try-a-branch).

Run these commands from the repository root. The first command [compares the results with full copies](../formal/branch_process.py) and runs forced-termination tests. The remaining commands let you try the same operations one at a time in separate processes.

```sh
nix develop -c tools/verify branches
db=$(mktemp -d)
for action in init seed fork parent child pin leaf advance drop restore collect; do
    target/branchcheck "$db" "$action" - || break
done
target/branchcheck "$db" inspect -
```

The [verification program](../branchcheck.blood) uses fixed inputs for each named operation. The trailing `-` disables injected stops. After a restart, the first three lines look like this, with keys and values in hexadecimal.

```text
view 0 3 31=706172656e74 32=6b656570
view 6 6 32=6368696c64
view 9 9 32=6368696c64
```

The numbers after `view` are the branch ID and the version of its last change. On main, key 1 holds parent and key 2 holds keep. Both the grandchild branch leaf and the branch restored from the snapshot lack key 1 and hold child at key 2. The next line, `diff 6 9 4`, means that their common ancestor is version 4 of the deleted branch trial and that neither branch differs from it. When there are differences, the output shows the before and after values for each key, with L for the left side and R for the right. An empty string represents an empty value, and `-` represents an absent value.

## Reads, writes, and history

- Use `Database.open` with `.Create` to create a database in a dedicated empty directory. To reopen it, use `.Recover` with the same database ID. A single writer holds an exclusive lock on the root directory until the database closes. As in [M2](local-kv.md), this assumes Linux procfs is available and the storage medium retains synced data.
- `apply` returns a database-wide sequence number for each update, fork, named snapshot creation or release, restore, branch deletion, and checkpoint. The ID of main is 0. Forks, restored branches, and snapshots use their creation version as their ID. Names are 1–255 bytes long. Reusing a name does not let an old ID update the new object. Use `heads` to list branches and `pins` to list snapshots.
- The caller supplies nondecreasing timestamps in UTC seconds. Ordinary history covers the last 24 hours, including the lower bound. Use `acquire` to select the current state, a database version, a timestamp, or a snapshot ID. If several versions share a timestamp, the last one wins. If only other branches advanced at the selected version, the read returns the target branch's state just before that version. Use the resulting read ID with `get` and `scan` on the same handle, then release it with `finish`. Ranges include the lower bound and exclude the upper bound.
- `diff` compares two live branches against their most recent common ancestor. It omits changes that reverted to the original value. Restoring a snapshot creates a new writable branch. Named snapshots survive deletion of the source branch, and reads acquired from a snapshot remain valid until they finish even if the snapshot is released.

## Persistence and recovery

The database syncs ordinary operations one at a time to a [WAL for the current generation](../pkg/commit/generation.blood). Each version with changes stores only a reference to the preceding version and a delta sorted by key. A tombstone stops the search for older values. If an append or generation switch fails partway through, close the handle, recover the database, and check the outcome.

For a small edit to a large value, the [branch journal](../pkg/branches/shared_value.blood) can share at least 2 KiB of unchanged prefix and suffix with a single earlier value at the same key. The middle literal can contain up to 256 bytes. ZBE1 reserves value length `0xfffffffe` for the source run ID, prefix and suffix lengths, source CRC32C and length-prefixed literal. For equal-length values with two separated edits, marker `0xfffffffd` adds a shared middle length after the prefix and suffix lengths. Each of the two 128-byte literals starts at the next difference, moving the second window back if it would extend past the row. The three shared ranges and two literals must cover the entire source. Other changes that cannot use these layouts are written in full. The frame checksum covers this entire description. Recovery checks ancestry, key, bounds, checksum and total logical size. A source must be a full value, so a long update history still takes one direct reference. A batch uses the published base even when an earlier write in the group touches the same key.

Sharing reduces WAL and resident tail bytes. SQL budgets and diffs still use full logical values. Worker snapshots preserve the same references across chunk merges and reconstruct only selected rows. Retained checkpoint runs materialize surviving values so they remain independently readable after the old WAL is retired. This can make a checkpoint larger than its compact WAL. The first update for a key after rotation writes a new full literal. Later updates can share that literal without depending on a cold run.

At `.Checkpoint`, the database determines [which history to retain](../pkg/branches/compact.blood) and removes unnecessary updates. That includes the [latest common versions](../pkg/branches/ancestry.blood) that any two live branches, snapshots or versions inside the window share through approvals. It reuses unchanged immutable files. After syncing the new files and the next WAL, it atomically replaces `current.v3`, which lists the files to use, and syncs the directory. Only then does it reclaim the old WAL and obsolete files. Recovery validates every file in the selected generation and replays the subsequent WAL. It rejects a WAL whose file-list checksum differs, even if its generation number matches. Missing or corrupt required files prevent startup.

Each checkpoint reserves its own version. A branch drop or snapshot release needs a separate version. Recovery [replays names and IDs](../pkg/branches/retained_graph.blood) in version order, verifies each management result against the directory at that point, and compares both final directories before admitting the WAL. An occupied result requires an existing name under the same parent or in the same snapshot scope.

The [checkpoint codec](../pkg/branches/codec_blocks.blood) writes a mandatory directory log after the ZBC1–5 metadata sections. It starts with a zero u32 marker, `ZBD1`, a zero u64 origin and a u64 count of raw directory edits. Even checkpoints with no raw edits include this header. Each edit records the version and the ZBE1 fork, pin, drop or release fields. Forks and pins also retain the source branch ID so the selected cut can be checked after collection. No row values are copied into this history. Directory metadata grows with the number and length of names and the number of retirements.

Recovery starts at version zero and replays the recorded edits and management decisions in order. It rejects a checkpoint with no directory log, a nonzero origin or a retention floor inconsistent with its recorded times before replaying or repairing the WAL or collecting files. The original store remains untouched. Before the first checkpoint, a database can still recover from its WAL alone.

The writer checks its selected files before append, after WAL sync and before acknowledging a commit. Metadata checks grow with the number of retained runs. When timestamps cannot distinguish a run change from the previous WAL write, the writer also reads that run. Recovery and checkpointing validate the complete required WAL. Like the [local store](local-kv.md), this requires one writer and stable synced bytes. The directory lock cannot serialize an external process overwriting the WAL during a system call.

At this stage, reclamation runs at explicit checkpoints. Retained data and timestamps for all versions reside in memory, and checkpoints serialize other operations. These tests exclude automatic reclamation, dynamic retention changes, concurrent transactions, SQL, replication, and physical power loss.

## Cost of updating an integer beside a large text value

The [paired release measurements](https://github.com/zerolith-inc/db/issues/198#issuecomment-8235409349) compare `f0082055` and the storage change in `34d96080` on the same i5-12400 and NVMe/ext4 volume with Blood 0.0.28. A single Simple Query client updated one row in `(k int PRIMARY KEY, v int, payload text)` over loopback. After one warmup, each trial committed 32 increments of `v` at `k=1` with local durability enabled. The replacement control alternated seed-35 and seed-36 text, or empty and one byte for the narrow row. PostgreSQL 18.7 used fsync and synchronous commit. The table gives median WAL bytes per commit across seven alternating pairs, using file growth for Zerolith and insert LSN distance for PostgreSQL.

| Payload | Changed columns | Base | Shared | PostgreSQL |
|---|---|---:|---:|---:|
| 0 | v | 187 | 187 | 112 |
| 4096 | v | 4289 | 188 | 168.75 |
| 65536 | v | 65731 | 190 | 168.75 |
| 0 | v + payload | 187.5 | 187.5 | 120 |
| 4096 | v + payload | 4289 | 4289 | 4862.25 |
| 65536 | v + payload | 65731 | 65731 | 72236 |

The table names include the decimal width. With the same table name (`items`), both wide rows used 182 bytes per increment. In the separate syscall trace, 32 hot reads made zero file reads on both builds at every width. Each set of 32 commits made 32 fdatasync and 64 fsync calls on both builds. A shared lookup follows one direct reference and copies the requested value. Comparing or returning the complete row still takes time proportional to its size. These measurements exclude checkpoint writes. Host load varied too much to infer a latency improvement.

The [SQL regression](../pkg/executor/shared_value_tests.blood) limits 32 increments to 8,192 WAL bytes and checks full SQL values, logical diffs and a charge of 51 bytes plus payload length. The [worker image regression](../pkg/branches/shared_image_tests.blood) limits the four revisions after the base to 66,560 payload bytes including one new 64 KiB literal. Expanding them individually took 262,144 bytes. It also checks historical lookups and scans through chunk merges.

## Additional checks for history reclamation

In addition to the 14 fixed steps, `nix develop -c tools/verify branches` runs two more checks.

- The [sequence generator](../formal/branch_stateful.py) passes operations one at a time to the [Blood verification program](../stateful.blood) and compares the results with an independent full-copy model. Using seed 1807, Hypothesis generates 64 sequences of 1–32 operations each. The test reopens the database at the end of each sequence. A separate fixed case deletes an inherited key and verifies that an active read retains its view after the source branch is dropped and the snapshot released.

  Generated tests use three keys, up to four branches, three snapshots, and one active read. After each operation, the test compares point lookups and scans on every branch, the common ancestor and both sides of the diff for every pair, and the rows visible to snapshots and the active read. Forks and snapshots use both the latest state and explicit version numbers. The test checks that versions before branch creation and outside the retention window are rejected. Time either stays in the same second or advances by 86,401 seconds. The test records inputs and observations in `target/evidence/branch-stateful.json`.

- The [combined fault test](../pkg/branches/recovery_tests.blood) deletes key 1 inherited from the parent and writes an empty value to key 2. It takes a snapshot, drops the child, waits for ordinary history to expire, and creates a checkpoint. Each of the four combinations below runs three times, each time on a fresh SimDisk.

| Fault during checkpoint creation | Stop point during the next recovery | Restored branch ID |
| --- | --- | --- |
| Out of space while writing a new file | Just before or just after WAL sync | 7 |
| Response lost just after publishing the new generation | Just before or just after WAL sync | 8 |

The parent and child rows are the same regardless of which generation recovery selects. The checkpoint consumes version 7 only if published, so the ID of the next restored branch reveals whether recovery picked the wrong generation. The test then updates key 2 on the restored branch and stops immediately after syncing the WAL. It checks the results after a restart and again after reopening the next checkpoint. Key 2 must still be empty in the snapshot and hold the updated value on the restored branch. Key 1 must remain absent from both. The test also checks the common ancestor and the diff against the parent. The test simulates these faults.

Run the [Lean proof](../formal/Compaction.lean) separately with `nix develop -c lean -DwarningAsError=true formal/Compaction.lean`. It also runs in regular CI. Assuming the correct selection of protected versions and common ancestors, the proof shows that removing entries hidden by newer updates within each interval and skipping intermediate versions that become empty preserves the value of every key and the net diff on each side. It includes an example where dropping a tombstone as well brings back an empty value from the parent. The proof does not cover how to select protected versions, correspondence with the Blood code, or persistence to disk.
