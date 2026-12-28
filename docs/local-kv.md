# M2 — Local versioned key-value storage

The [Blood implementation](../pkg/commit/store.blood) stores binary keys and values on one branch in one database. A single process handles writes. The store keeps all versions in memory and recovers from the beginning of the log on restart. Storage requirements and startup time grow with the history. M3 covers branching, writing immutable files, and reclaiming history.

## Read the data from another process

Run these commands from the repository root. The `kvcheck` verification program uses fixed data and IDs. The trailing `-` disables stop points for fault injection.

```sh
nix develop -c tools/verify kv
db=$(mktemp -d)
target/kvcheck "$db" init -
target/kvcheck "$db" a -
target/kvcheck "$db" b -
target/kvcheck "$db" inspect -
```

The last command prints a full scan of each version, with keys and values in hexadecimal.

```text
0
1 01=61 02=61
2 02= 03=ff00
```

Version 1 sets two keys to the same value. Version 2 deletes key 01, sets 02 to an empty value, and writes two bytes to 03. Version 1 remains readable.

## Using the engine

- Pass a dedicated directory, a mode, and stable tenant, database, and branch IDs to [Store.open](../pkg/commit/recovery.blood). `.Create` requires an existing empty directory. `.Recover` fails if any required files are missing. The store holds an exclusive lock on the directory until `Store.close`.
- On Linux, the store uses `/proc/self/fd` to access the WAL and head inside the locked directory. Even if a symlink in the parent path changes targets, the open store keeps using the original directory. Startup requires procfs.
- The WAL must be a dedicated regular file. The store verifies that its hard link count is 1 at open time and before appending or truncating. A database copied with `cp -al` will not open. Avoid changing files or links in the database externally while the store is running.
- `Store.write` commits a nonempty sequence of [Change](../pkg/types/kv.blood) entries as one version. For repeated keys, the last operation wins. A value of `.None` deletes the key, and `.Some([])` stores an empty value. Empty keys are valid too.
- Use `Store.snapshot` to obtain the current version and target IDs. Pass a version from the same store to `get` and `scan`. The store rejects future versions. The [index](../pkg/storage/index.blood) orders keys lexicographically by unsigned byte and uses binary search over the versions of each key. A `scan` includes the lower bound and excludes the upper bound. An upper bound of `.None` scans to the end.
- An I/O failure after an append begins returns `Unknown` and disables reads and writes on that handle. Close the handle, recover the store, and check the outcome. The store does not retry automatically.

## Persistence and recovery boundaries

1. Append one batch as one frame to the [WAL](../pkg/wal/frame.blood). The internal format is little-endian. The maximum frame size, including the header and trailer, is `std.os.IO_MAX` (currently 1 GiB), the largest write Blood can request in one call. The header records the format, local generation, target IDs, version, previous checksum, length, and header CRC32C. The commit record and CRC32C in the trailer validate the entire batch.
2. Sync the WAL itself (`wal_synced`). Even if the process stops immediately afterward, recovery syncs the surviving complete frames again and accepts them.
3. Record the target IDs, committed version, required WAL end position, and checksum in [head](../pkg/commit/head.blood). Sync a temporary file, atomically replace the old file, and sync the parent directory (`head_synced`). This makes missing log data detectable up to the recorded position.
4. Publish the entire change in memory before returning success. Likewise, recovery returns the store only after validating and replaying the required range.

The WAL records a branch change as a single value with an empty key. The maximum change record length is the frame limit minus 92 bytes for the header, key and value length fields, and trailer. Recovery rejects lengths above the limit. Even within the limit, it caps read requests at the number of bytes remaining in the file.

`head` sets the minimum amount of history required for recovery. Missing or corrupt data in the required range prevents startup and leaves the original files untouched. Recovery also replays complete frames beyond that range in order and truncates only a tail it identifies as incomplete.

[Recovery assumes the storage medium retains synced data](../.ael/commit.k). If the process stops after syncing the WAL but before updating `head`, and the medium then loses the tail, recovery cannot distinguish that loss from a partial write before sync. The store does not return success during this interval. These tests provide no guarantee against the loss of a single disk or physical power failure.

## Verification scope

The [process tests](../tools/kv-recovery) cover 14 forced terminations, 217 ways to truncate an uncommitted tail, and 651 cases of missing data after the commit position has been saved. To simulate short tails after a stop, the tests truncate copies of the actual log at individual byte boundaries. They also stop the process during recovery and reopen the store repeatedly to check for consistent results.

In addition, `nix develop -c tools/verify blood` checks [short writes, insufficient space, and sync errors](../pkg/commit/store_tests.blood), [frame corruption](../pkg/wal/frame_tests.blood), and [point and range reads by version](../pkg/storage/index_tests.blood). The test for [a single write larger than 16 MiB](../pkg/branches/large_batch_tests.blood) uses real files and compares the version and all data after WAL recovery and again after recovery from a checkpoint. [Acceptance criteria for SQL, group commit, and replication](recovery-order.md) require separate verification.
