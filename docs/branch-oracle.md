# Checking branch visibility against full copies

**A child retains the rows and columns it inherited at fork time even after the source branch changes or is deleted.** The [`branch_oracle_cases` acceptance criteria](../.ael/branch_oracle.k) use a full copy of all data on each branch as the reference. The [verifier](../formal/branch_oracle.py) runs the same sequence of operations on two models and compares them immediately after each operation.

| Check | Full-copy model | History and delta model |
| --- | --- | --- |
| Selecting a database version | At each commit, record the head of every branch. Look up the target branch's position in the table for the requested version. | Verify that the requested version has committed, then select the latest change on the target branch at or before that version. |
| Reading at a commit | Copy the dictionary at each commit and remove deleted keys. | Store only the previous commit reference and the changes. Walk backward from the newest commit, taking the first value or tombstone for each key. |
| Most recent common ancestor | Compare the paths from the root and take the last point in their common prefix. | Collect the ancestors of one side and walk back from the other until the first match. |
| Diffs on both sides | Compare all keys in the common ancestor directly with those on each side. | Examine only keys touched since the fork and omit changes that reverted to the original value. |
| GC | Keep every version for inspection and take the union of the paths from all reference sources. | Follow parent links from each reference source and reclaim unreachable history. Compare the sets of retained versions as well. |

A branch ID and a database commit position together identify a point in history. The fork itself gets a new point. The verifier compares every pair of live branches in both orders, including each branch with itself. The models must agree on the common ancestor's version and the before and after states of rows by primary key and columns by stable ID. Applying each side's diff to the common ancestor must reconstruct that side.

## Operation sequences

- `main` starts with rows `(1,base), (2,keep)`. After the fork, update row 1 on the parent. On the child, `trial`, delete row 1 and update row 2. Add a different column on each branch. Take a snapshot of the child, create the grandchild `leaf`, and update the child again. A fork from the saved version has the same contents as the grandchild.
- Create `trial` at version 1. At version 2, add a column and update a row on `main` only. Fork from `trial` at database version 2 both before and after updating `trial`. Both forks inherit the rows and columns from version 1. A snapshot taken with the same selector remains restorable after version 2 expires. The number of a rejected operation cannot serve as a committed version.
- Try to delete `main` when it is the only branch. Try again when `main` has descendants, snapshots, and readers. Verify that both attempts fail and leave the state unchanged.
- Delete a child and create a new branch with the same name. Try writing to the old ID, restoring to a name already in use, and forking from a version before branch creation, in the future, or outside the retention window. Each attempt must fail without changing state. After editing and deleting a restored branch, the grandchild still has `(2,child)` and the added column `child_only`.
- Change a row on the grandchild and revert it. The row disappears from the diff. Recreating a column with the same name and a different ID shows both the removal of the old ID and the addition of the new one.
- Delete a source branch with no remaining descendants, leaving only its snapshot. Run GC and restore from the snapshot. While a read is active, release the snapshot and delete the restored branch. Retain the history referenced only by the reader. Once the read finishes, GC reclaims the entire original branch.
- Create a parent, child, and grandchild, then try all 27 combinations of keeping, updating, or deleting the same row on each. Delete the child, expire ordinary history, run GC, and compare the parent and grandchild again.
- Fork 100 times in succession. After each fork, write to the parent, delete any intermediate parent, and run GC. The last child retains the deletion and extra column from the first child and has the value `100` in row 2.

## Can the verifier detect errors?

In addition to the regular sequences, the verifier injects one error at a time into the delta model alone, using a separate short sequence for each error. The test fails unless the expected mismatch occurs at the expected step.

| Operations and injected error | Mismatch detected |
| --- | --- |
| Fork → update parent → point child at the latest parent version | Row 1 on the child changes from `base` to `later` |
| Fork → delete row 1 on child → remove tombstone | `(1,base)` reappears on the child |
| Fork → take snapshot → start read → delete child → release snapshot → let GC reclaim the reader's version too | The version needed by the reader disappears from the retained set |
| Create child and then grandchild → point grandchild at grandparent | Contents stay the same, but the common ancestor of the child and grandchild shifts from the child's creation point to a point on the grandparent |

Run `nix develop -c python3 -I formal/branch_oracle.py` from the repository root. In addition to the original 840 operations and four injected errors, 21 operations check version selection and protection of `main`. Failures report the sequence name, step number, and arguments.

## Verification scope

The models apply committed operations sequentially within one database. After each operation, the verifier compares selection results for every combination of live branch and retained database commit version. Expiration makes all version numbers up to that point ineligible for explicit selection, even if a number matches the current head. A current read without a version and a read of the head's contents through another unexpired commit position are both allowed. Snapshots and existing readers retain their references separately. GC in the delta model assumes that each version links to its predecessor. The implementation need not physically retain all the same versions.

The models cover rows with primary keys and column names keyed by column ID. SQL NULL, tables without primary keys, indexes, arbitrary timestamp resolution, concurrency, persistence, recovery, and fork cost require separate verification. The [nested branch recovery test](../.ael/phase1.k) checks the behavior of the Blood implementation.
