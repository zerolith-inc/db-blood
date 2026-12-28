# Storage reads and reclamation

**A saved point in history must remain readable after file compaction, with or without a cache.** Reads must fail if the referenced data is corrupt. Returning an older generation or an empty result could bring back deleted rows or hide rows that should be present.

[Physical layout in AEL](../.ael/records.k) / [Comparison key properties](key-order.md) / [Branch comparison tests](branch-oracle.md) / [Recovery and WAL](recovery-order.md)

## 1. File read order

1. Use the read position to pin the target branch, the fork point for each ancestor, and the required manifest and WAL ranges. Reusing a name must not change the target.
2. Read the directory offset and total file length from the end of the immutable file listed in the manifest. The directory records each block's offset, stored length, decompressed length, entry count, and first and last keys.
3. Include the lower bound of the query range and exclude its upper bound. Treat both the minimum and maximum keys of a block as inclusive. If a key spans multiple blocks, make sure the scan finds the required version.
4. Check the byte count read, target database, file ID, offset, version, length, and data integrity. Cache only verified blocks. Discard corrupt cache entries and fetch the same file again. If the original also fails validation, return an error.
5. Determine the visible version of each key and check candidate rows from the index at the same read position. Distinguish a deletion, SQL NULL, a zero-length value, and the absence of a matching version.

## 2. Reference bytes for checks before implementation

The [fixed byte sequence](../formal/vectors/run.hex) and [verifier](../formal/records.py) provide a reference example with a limited set of types and sizes. The example leaves production compression and block size open. All numbers are unsigned and stored most significant byte first. The tenant field belongs to a fixed test of the old format. The [new storage format](../.ael/branch_scope.k) uses the database ID and rejects attempts to interpret old data in the new format.

| Part | Reference layout |
| --- | --- |
| Common header | 48 bytes. The first 4 bytes are `ZR01`. Version and kind take 1 byte each, flags take 2, tenant, database, file, and start offset take 8 each, and stored and decoded lengths take 4 each. |
| Data | 7 bytes per entry. The key takes 1 byte, version 4, kind 1, and value 1. Kind 0 marks a deletion, 1 marks NULL, 2 marks an empty value, and 3 marks a one-byte value. |
| Directory | 12 bytes per entry. The offset takes 4 bytes, total length 4, minimum and maximum keys 1 each, and entry count 2. |
| Footer | Directory offset, total directory length, data entry count, and total file length take 4 bytes each. |
| End of each record | A 4-byte CRC32 over the header and payload detects accidental corruption. |

Three data blocks, the directory, and the footer total 361 bytes. The verifier rejects all 361 possible tail truncations and all 2,888 single-bit flips. It also rejects invalid offsets, kinds, counts, and ordering even with recomputed checksums. The reference payload limit of 4,096 bytes allows up to 585 seven-byte data entries. The verifier rejects 586 entries.

## 3. Compaction and tombstones

In this example, key 1 has a value at version 1, receives an update at version 2, becomes NULL at version 3, is deleted at version 4, and is reinserted at version 5. The protected versions are 0, 1, 3, 4, and 5. Version 2 can be removed. Dropping the tombstone at version 4 would bring back the NULL row from version 3 when reading version 4.

The verifier checks all 64 ways to split seven entries into blocks and all 32 ways to split the six entries left after removing version 2. For each layout it checks five read positions and 15 ranges, including empty ranges. All 7,200 cases must match the independently enumerated expected rows. The test also confirms that dropping the tombstone causes verification to fail.

## 4. Races between publication and reclamation

- If two compactions start from the same generation at once, each must recheck the input generation and retention requirements immediately before publication. Cleanup by the losing operation must preserve the dependencies of the generation published first.
- If a new read or fork starts after the GC reachability scan, recheck references before deletion. Stop deletion if the required dependencies cannot be determined.
- Even when all new files are present in S3, advance the restore position only after the publication record commits. Reject a restore if data is missing at the explicitly requested position.
- If the WAL contains conflicting data for a version, required history is missing, or the committed range cannot be established, halt startup. Never guess where to truncate the tail.

This section defines acceptance criteria for the implementation. At present, the reference run above checks truncation at every byte position starting at the beginning of the file. The [local key-value tests on real storage](local-kv.md) verify WAL sync and tail truncation. Later tests will cover S3 and reads that run concurrently with GC.
