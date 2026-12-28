# Replaying M3 writes and failures

Run these commands inside `nix develop`.

```sh
mkdir -p target
blood build zerolith.nativeprobe.main --release -o target/nativeprobe
python3 -I formal/native_probe.py target/nativeprobe
```

The [generator](../formal/native_probe.py) starts with an empty main and runs 18 operations for each of 12 seeds.
It compares the first run with two replays, checking operation order, final random generator state, invocation times, responses, fault locations and every read.
Counts include only the first run for each seed.

- Update the edges in one batch so that four keys form a single cycle. The first eight bytes of each value encode the operation number. Check that all edges have the same generation and that generations never go backward across reads of the same head.
- On a fork, update and delete a fifth key in the same batch. Drop the original branch, checkpoint after history expires and restore a snapshot under the same name. Check that the deletion persists, point reads agree with scans and keys are ordered and unique.
- The [Blood probe](../nativeprobe.blood) uses the actual `branches.Database`. The parent process signals receipt of the response through a pipe and the probe reopens the disk with a separate handle. Compare the head, each database position and named snapshots with [full copies](../formal/branch_oracle.py). Require rejection of future, pre-creation and expired positions.

Each seed selects a write fault location. A random draw determines whether to inject the fault for each eligible batch. Check the location reached in SimDisk and the response. The run fails if any fault type goes unexercised.

| SimDisk stop point | Call result | After reopening |
| --- | --- | --- |
| Just before 1 (before WAL append) | Unknown | Old version |
| Just after 2 (after WAL sync) | Unknown | New version |
| Just after 7 (after syncing the head directory) | Unknown | New version |

The probe saves the revision, generator hash, inputs and observations in `target/evidence/native-replay.json`.
If a comparison fails, it searches for the shortest prefix of operations that reproduces the same failure.
It also runs against a temporary copy of the product code modified so the first write to a key wins. It saves the three operations that resurrect a deleted key in `target/evidence/first-write-wins.json`. Build failures and unrelated errors do not count as detections.

Coverage is limited to serial execution in a single process using local KV and SimDisk.
Concurrent transactions, visibility across replicas and physical power loss are outside this check.
