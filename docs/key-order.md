# ソート済み run のキー順と列境界

[契約](../.ael/key_order.k) の `key_order_cases` は、同じ索引定義の下で
`int2` と `bytea` を比較する参照例です。[Lean](../formal/KeyOrder.lean) の
`Bytes` は符号なしバイトの列で、先頭から辞書順に比較します。

## 先に壊れる例を確認する

| 入力 | 誤った扱い | 起こること |
|---|---|---|
| `(空, 00)` と `(00, 空)` | 生の値を連結 | 両方とも `00` になり、別の行を同じキーとして扱う |
| `-1` と `0` | 2 の補数を上位バイトから比較 | `ff ff` が `00 00` の後に来る |
| 空と `00` を DESC | 生の各バイトだけ反転 | 空は `ff` より前のままで、範囲の両端が逆転しない |

## 参照符号

- `int2` に 32768 を加え、上位バイトから 2 バイトにします。昇順の
  `-32768, -1, 0, 32767` は順に `00 00`、`7f ff`、`80 00`、`ff ff` です。
- `bytea` の各バイト b を `01 b` にして、末尾に `00` を付けます。
  空は `00`、値 `00 ff` は `01 00 01 ff 00` です。
- DESC では終端までの各バイトを 255 から引きます。ここまでが値の部分です。
  その先頭に非 NULL を示す `01` を付けます。NULL は FIRST なら `00`、
  LAST なら `02` の 1 バイトだけです。指定を省くと ASC は LAST、DESC は FIRST です。

同じテナント、DB、ブランチ、キー空間、索引と比較定義の中で列を連結します。
二次索引では後ろに行の識別子、さらにコミット版の降順が続きます。
列の比較が同順のときだけ次を調べます。たとえば `n = 0` は、最初の列
`01 80 00` が一致するすべての行・版を対象にします。範囲の下端と上端は
このグループの直前と直後です。次の列が空の行だけを探す場合は、その列の
終端までを含めます。逆走すると全列の向きと NULL の位置が一緒に逆転します。

比較に使う情報は、その時点のカタログの型、演算子クラス、照合順序と版、
列ごとの向きと NULL 順、符号化版です。比較定義の異なるバイトをそのまま
マージしたり、ブロックを読み飛ばす判断に使ったりしません。比較キーだけでは
元の値を復元できない型では元の値も保持します。実データの圧縮方式は未決定です。

## PostgreSQL 18.7 での参照入力

リポジトリの一時クラスタと同条件の UTF-8、C ロケール、UTC で実行します。
下の SQL は 1 セッションで完結します。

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

| 問い合わせ | 期待値 |
|---|---|
| 順方向 | 2, 3, 7, 6, 5, 9, 4, 8, 10, 1 |
| 逆方向 | 1, 10, 8, 4, 9, 5, 6, 7, 3, 2 |
| 先頭列が 0 | 7, 6, 5, 9, 4, 8 |
| さらに 2 バイトのゼロより小さい | 5, 9, 4 |
| 通常の UNIQUE、NULLS NOT DISTINCT の件数と NULL 比較 | 4, 3, true |

最初の 4 問では同順の行を並べるために `id` を指定しています。後の 2 表では
`INCLUDE(id)` に異なる値が入っても、重複の判定に使うのは `(n,b)` だけです。
通常の UNIQUE では NULL を含む組が重複できます。
NULLS NOT DISTINCT でも `(0,NULL)` と `(1,NULL)` は両方残ります。

## どこまで確かめたか

`nix develop -c lean -DwarningAsError=true formal/KeyOrder.lean` で、
`int2` の全域と任意長の有限バイト列について次を検証します。

- `int2_roundtrip`、`binary_roundtrip`、`field_roundtrip` は先頭の値を復元し、
  後続バイトをそのまま残します。`no_collision` は同じ符号列から異なる値や
  境界を取り出せないことを示します。
- `int2_order`、`binary_order`、`field_order` は任意の後続バイトを付けた場合も
  昇降順と NULL 順を保つことを示します。`pair_order` でこれらの列を合成できます。
  不正な入力の拒否は具体例で確認しています。

上記 SQL の先頭 4 問は PostgreSQL 18.7 で `EXPLAIN ANALYZE` を確認し、
`Seq Scan` と `k_order` の `Index Only Scan` で同じ結果を得ました。
逆方向では `Index Only Scan Backward` を確認しました。再現時は同じセッションで
`enable_indexscan`、`enable_indexonlyscan`、`enable_bitmapscan` を off にして
全件走査を確認し、前二つを戻して `enable_seqscan` と `enable_sort` を off にして
索引走査を確認します。設定だけで実行経路を判断しません。

この SQL は手動の参照入力です。Lean の証明は照合順序付きテキスト、他の型、
SQL の制約判定や実ファイルを対象に含めていません。

## Blood の複合キー

`nix develop -c blood test --engine native -k keys` で[符号化と復号](../pkg/keys/codec_tests.blood)と[範囲走査](../pkg/keys/group_tests.blood)を確認できます。
対象は int2、int4、bigint、bytea、C 照合の UTF-8 text です。各列の向きと NULL 順を独立に設定できます。

上の10行に削除済みの行を加えてローカル KV に書き込み、WAL 再生とコンパクション後の再起動を挟んで、順方向の全行、先頭列の一致、重複、範囲の両端を照合します。逆順はメモリ上で結果を反転した検査です。索引の逆走査、異なる符号化版の拒否、SQL 実行計画と制約は後続で検証します。
