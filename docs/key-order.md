# Key order and column boundaries in sorted runs

The `key_order_cases` in the [contract](../.ael/key_order.k) provide reference examples for comparing
`int2` and `bytea` under a single index definition. In [Lean](../formal/KeyOrder.lean),
`Bytes` is a sequence of unsigned bytes compared lexicographically from the first byte.

## Start with the failure cases

| Input | Incorrect approach | Result |
|---|---|---|
| `(empty, 00)` and `(00, empty)` | Concatenate the raw values | Both become `00`, so distinct rows share a key |
| `-1` and `0` | Compare two's complement representations most significant byte first | `ff ff` sorts after `00 00` |
| Empty and `00` in DESC order | Invert only the raw bytes | Empty still sorts before `ff`, so the endpoints do not reverse |

## Package boundary

The [memkey package](../pkg/memkey/codec.blood) writes and reads signed
integers and byte strings in either direction. It handles NULL tags and the
exclusive end of a byte prefix. A reader consumes the tag before reading a
non-null payload. The caller supplies the same field order for both operations.
The package has no database dependencies, including in its tests.

The [SQL adapter](../pkg/keys/codec.blood) chooses the NULL placement and
maps SQL kinds and text constraints to these fields. The catalog adds its own
namespace and locator. Building a posting needs only the lower key. The scan
path derives the exclusive end from that same prefix. Extraction leaves the
persisted bytes unchanged.

## Reference encoding

- Add 32768 to the `int2` value and write it as two bytes, most significant byte first.
  In ascending order, `-32768, -1, 0, 32767` encode as `00 00`, `7f ff`, `80 00`, and `ff ff`, respectively.
- Encode each byte b of a `bytea` value as `01 b` and append `00`.
  An empty value encodes as `00`, and the value `00 ff` encodes as `01 00 01 ff 00`.
- For DESC, subtract each byte from 255, including the terminator. This completes the value portion.
  Prefix it with `01` to mark a non-NULL value. NULL takes just one byte, `00` for FIRST
  or `02` for LAST. The defaults are LAST for ASC and FIRST for DESC.

Concatenate columns within the same database, branch, keyspace, index, and comparison definition.
In a secondary index, the row identifier follows the columns, followed by the commit version in descending order.
Compare the next column only when the current column ties. For example, `n = 0` selects every row and
version whose first column matches `01 80 00`. The lower and upper bounds fall immediately before and
after this group. To find only rows with an empty value in the next column, extend the prefix through
that column's terminator. A backward scan reverses both the direction and NULL placement of every column.

Comparison uses the catalog metadata at the selected point in time — type, operator class, collation and
its version, direction and NULL placement per column, and encoding version. Never merge raw bytes across
different comparison definitions or use such comparisons to skip blocks. For types whose comparison keys
cannot reconstruct the original values, retain the original values too. The compression scheme for stored
data remains undecided.

## Reference input for PostgreSQL 18.7

Use UTF-8, the C locale, and UTC to match the repository's temporary cluster.
Run the following SQL in a single session.

```sql
CREATE TEMP TABLE k (id int PRIMARY KEY, n int2, b bytea);
CREATE INDEX k_order ON k (n ASC, b DESC NULLS LAST, id ASC);
INSERT INTO k SELECT id, n, decode(h, 'hex') FROM (VALUES
  (1,NULL,NULL), (2,-32768,'ff'), (3,-1,'00'), (4,0,''),
  (5,0,'00'), (6,0,'0000'), (7,0,'ff'), (8,0,NULL),
  (9,0,'00'), (10,32767,'')
) AS v(id,n,h);

SELECT id FROM k ORDER BY n, b DESC NULLS LAST, id;
SELECT id FROM k ORDER BY n DESC, b ASC NULLS FIRST, id DESC;
SELECT id FROM k WHERE n = 0 ORDER BY b DESC NULLS LAST, id;
SELECT id FROM k WHERE n = 0 AND b < decode('0000','hex')
  ORDER BY b DESC NULLS LAST, id;

CREATE TEMP TABLE u (id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  n int2, b bytea, UNIQUE(n,b) INCLUDE(id));
CREATE TEMP TABLE v (id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  n int2, b bytea, UNIQUE NULLS NOT DISTINCT(n,b) INCLUDE(id));
INSERT INTO u(n,b) VALUES (0,NULL), (0,NULL), (1,NULL), (0,''), (0,'')
  ON CONFLICT DO NOTHING;
INSERT INTO v(n,b) VALUES (0,NULL), (0,NULL), (1,NULL), (0,''), (0,'')
  ON CONFLICT DO NOTHING;
SELECT (SELECT count(*) FROM u), (SELECT count(*) FROM v),
       (NULL::bytea = NULL::bytea) IS UNKNOWN;
```

| Query | Expected result |
|---|---|
| Forward | 2, 3, 7, 6, 5, 9, 4, 8, 10, 1 |
| Backward | 1, 10, 8, 4, 9, 5, 6, 7, 3, 2 |
| First column equals 0 | 7, 6, 5, 9, 4, 8 |
| Also require the second column to be less than two zero bytes | 5, 9, 4 |
| Counts for ordinary UNIQUE and NULLS NOT DISTINCT, followed by the NULL comparison | 4, 3, true |

The first four queries use `id` to break ties. In the last two tables, even when `INCLUDE(id)`
stores different values, only `(n,b)` determines whether a row is a duplicate.
Ordinary UNIQUE allows repeated tuples containing NULL.
Even with NULLS NOT DISTINCT, both `(0,NULL)` and `(1,NULL)` survive.

## Verification scope

Run `nix develop -c lean -DwarningAsError=true formal/KeyOrder.lean` to check the following
properties over the full `int2` domain and finite byte sequences of arbitrary length.

- `int2_roundtrip`, `binary_roundtrip`, and `field_roundtrip` recover the first value and leave
  trailing bytes intact. `no_collision` shows that the same encoding cannot yield different
  values or field boundaries.
- `int2_order`, `binary_order`, and `field_order` show that ascending and descending order and NULL
  placement hold even with arbitrary trailing bytes. `pair_order` lets you compose these columns.
  Concrete examples check rejection of malformed inputs.

For the first four queries above, we inspected `EXPLAIN ANALYZE` on PostgreSQL 18.7 and obtained
identical results from a `Seq Scan` and a scan of `k_order` using `Index Only Scan`. The backward query used
an `Index Only Scan Backward`. To reproduce this in the same session, turn off `enable_indexscan`,
`enable_indexonlyscan`, and `enable_bitmapscan` and verify the sequential scan. Turn the first two
back on, then turn off `enable_seqscan` and `enable_sort` and verify the index scan.
Always inspect the actual plan, since the settings alone do not establish which path ran.

The SQL is a manual reference input. The Lean proof excludes collated text, other types,
SQL constraint checks, and physical files.

## Composite keys in Blood

Run `nix develop -c blood test --engine native -k keys` to check [encoding and decoding](../pkg/keys/codec_tests.blood) and [range scans](../pkg/keys/group_tests.blood).
The tests cover int2, int4, bigint, bytea, and UTF-8 text with C collation. Each column has independent settings for direction and NULL placement.

The tests write the ten rows above and a deleted row to the local key-value store. Across WAL replay and a restart after compaction, they check all rows in forward order, first-column matches, duplicates, and both range endpoints. The reverse-order check reverses the results in memory. Backward index scans, rejection of mismatched encoding versions, SQL query plans, and constraints remain for later verification.
