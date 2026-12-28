# PostgreSQL互換性の確認用仕様

**既存アプリのSQLとトランザクションは、原則としてPostgreSQL 18と同じ動作を目指します。** 解釈が分かれたら、まず同じデータと手順で実機の動作を確認します。耐久性、分岐の隔離、運用コストなどと大きく衝突する場合は、具体例・選択肢・影響を示して判断を仰ぎます。実装の都合だけで互換対象を削りません。

現時点で確認できるのは**比較基準となるPostgreSQLの挙動**です。以下の実測例はPostgreSQL 18.7で確認しました。Bloodサーバーは未実装なので、製品が互換性試験に合格したという意味ではありません。

[実装前の検証範囲と境界例](verification-map.md) ／ [並行トランザクションの操作順](transaction-schedules.md) ／ [ポータルの応答順](pgwire-portals.md)

## 1. 同じトランザクションで2回読んだら何が見えるか

接続Aでトランザクションを開始し、最初に残高10を読みます。接続Bが残高を30に変更して確定します。ここでAが同じ行を再度取得します。

| Aの分離レベル | 2回目の通常のSELECT | 続いてその行をFOR UPDATE |
| --- | --- | --- |
| READ UNCOMMITTED | 30 | 30を取得してロック |
| READ COMMITTED（標準） | 30 | 30を取得してロック |
| REPEATABLE READ | 10 | 競合エラー `40001` |
| SERIALIZABLE | 10 | 競合エラー `40001` |

- どの設定でもBの未確定の変更は見えません。READ UNCOMMITTEDは指定した名前を表示し、読み取りはREAD COMMITTEDと同じです。
- READ COMMITTEDの通常の読み取りは実行用のスナップショットを取得した時点が基準です。表ロックの解放待ちが先に発生した場合、待機中に確定した更新を読めることがあります。
- READ ONLYでは永続テーブルの更新や行ロックは拒否します。すでにある一時テーブルでは更新と行ロックができます。
- REPEATABLE READとSERIALIZABLEは、最初にスナップショットを必要とする処理で読み取り時点を決めます。`BEGIN` から最初の読み取りまでに確定した変更は見えます。自分が直前に書いた内容は自分から見えます。
- **REPEATABLE READとSERIALIZABLEの違い**も調べます。2人の当番がそれぞれ「2人在席している」と確認して、自分だけを外します。前者では2人とも外せます。後者では片方が失敗し、当番が1人残ります。
- `40001` が返ったらアプリ側でトランザクションの最初から判断をやり直します。外部送信などを伴う処理の再実行はアプリ側で管理します。

時点を指定して開いた履歴接続は、選んだ状態を読み続ける読み取り専用接続です。上の表は通常のライブ接続についての仕様です。

[分離レベルの原典](https://www.postgresql.org/docs/18/transaction-iso.html) ／ [トランザクション開始と終了のAEL](../.ael/transactions.k)

## 2. 同じ行に同時に書き込むとき

**待った後、最初の検索を丸ごとやり直すわけではありません。** READ COMMITTEDで次の順序を試します。

1. 2行の値はそれぞれ10、20です。Aが両方に10を加え、まだ確定せずに待ちます。
2. Bが `DELETE FROM accounts WHERE v = 20` を実行します。Bには更新前に20だった2行目が候補として見え、Aを待ちます。
3. Aが確定します。2行目は30になったので削除対象から外れます。1行目は新たに20になりましたが、元の候補には入っていません。
4. Bの結果は **DELETE 0** です。20と30の2行が残ります。

`ORDER BY v FOR UPDATE` でも、並べ替えた後にロック待ちが発生すると、値が更新されて30、20の順に返るケースがあります。通常の順序付き検索と区別します。

### 行ロックの組み合わせ

異なるトランザクションが同じ行を対象にした場合です。「待つ」は先に取得した側が解放するまで待つ意味です。

| 保有中 ＼ 新しく要求 | KEY SHARE | SHARE | NO KEY UPDATE | UPDATE |
| --- | --- | --- | --- | --- |
| KEY SHARE | 取得 | 取得 | 取得 | 待つ |
| SHARE | 取得 | 取得 | 待つ | 待つ |
| NO KEY UPDATE | 取得 | 待つ | 待つ | 待つ |
| UPDATE | 待つ | 待つ | 待つ | 待つ |

- `NOWAIT` は競合時にすぐ失敗します。`SKIP LOCKED` は該当行を飛ばして次の候補へ進みます。テーブル自体のロック待ちは残ります。
- 表のロックは8種類、全64組を検査します。例えば通常の索引作成中に読み取りはできますが、書き込みは待ちます。列追加中は通常の読み取りも待ち、確定・取消後の列構成が結果に反映されます。
- デッドロックでどちらが失敗するかは固定しません。失敗した側の書き込みが残らず、生き残った側が先へ進めることを確認します。

[ロックの原典](https://www.postgresql.org/docs/18/explicit-locking.html) ／ [AELの競合規則](../.ael/isolation.k) ／ [実行する全組み合わせと並行操作](../formal/postgres/isolation.py)

## 3. エラーが起きたら何が残るか

| 操作 | SQLSTATE | アプリ側から見える結果 |
| --- | --- | --- |
| 行・表のNOWAIT、ロック待ち期限切れ | `55P03` | 対象の文が失敗 |
| 文の実行期限切れ、実行中の文のキャンセル | `57014` | 対象の文が失敗 |
| 直列化できない競合、デッドロック | `40001`、`40P01` | 失敗側はトランザクション単位で再試行を判断 |
| 未復旧の失敗状態で通常のSQLを送信 | `25P02` | そのSQLは実行されない |
| トランザクション中の放置、トランザクション外の放置、トランザクション全体の期限切れ | `25P03`、`57P05`、`25P04` | 接続が終了し、未確定分は破棄 |
| 参照中の親キーの削除・変更を RESTRICT が拒否 | `23001` | 遅延可能な外部キーでも、その文で失敗 |
| NOT NULL、外部キーの参照先不在や NO ACTION、一意制約、CHECK違反 | `23502`、`23503`、`23505`、`23514` | 複数行を処理した場合も文の途中までの変更は残らない |

**送信単位**も重要です。次を1つのSimple Queryメッセージで送ると、ゼロ除算で後続処理が止まり、最後のROLLBACKは実行されません。

```sql
BEGIN; SELECT 1 / 0; ROLLBACK;
```

エラーは `22012`、接続は失敗状態です。別のメッセージでROLLBACKすれば復帰できます。この状態でCOMMITを送ると結果のタグはROLLBACKです。明示的なBEGINがない一括送信では、途中でエラーになると同じ暗黙のトランザクション内の変更が取り消され、接続は待機状態に戻ります。

- 同名のSAVEPOINTが複数あるときは直近のものを使います。ROLLBACK TOでそれ以後の行・DDL・ロック・ローカル設定が戻ります。RELEASEだけでは外部から見える状態になりません。
- 通常の `nextval` と `setval` はロールバックしても戻りません。ただし、トランザクション内で新規作成・再開始したシーケンスの変更は取り消されます。例えば1まで採番した後、再開始して80に設定し取り消すと、同じ接続の `currval` は80、共有状態から次に払い出す値は2です。
- 一意な値1と2を `UPDATE t SET i = 3 - i` で交換すると、通常のUNIQUEは行ごとに判定して途中で重複し、`23505` になります。`UNIQUE DEFERRABLE INITIALLY IMMEDIATE` は文末の状態で判定するため、交換できます。
- 遅延可能な外部キー制約は、文が成功しても `SET CONSTRAINTS … IMMEDIATE` やCOMMITで失敗し得ます。COMMIT時に違反が確定した場合は変更全体が取り消されます。

[通信手順](https://www.postgresql.org/docs/18/protocol-flow.html) ／ [タイムアウトの設定](https://www.postgresql.org/docs/18/runtime-config-client.html) ／ [採番の扱い](https://www.postgresql.org/docs/18/sql-altersequence.html)

## 4. クエリの確認例

| SQLの一部 | PostgreSQL 18.7の結果 |
| --- | --- |
| `1 / 2`、`-5 / 2` | 整数の0、−2 |
| `'10' + 1` | 整数の11 |
| `'10'::text + 1` | 演算子が見つからず `42883` |
| `NULL = NULL`、`1 NOT IN (2, NULL)` | どちらもNULL |
| `NULL IS DISTINCT FROM NULL` | false |
| `1 = ANY('{}'::int[])`、`1 = ALL('{}'::int[])` | false、true |
| `0.1::numeric + 0.2::numeric` | NUMERICの0.3 |
| 空の入力に対する `count(*)`、`sum(x)` | 0、NULL |
| `'{"x":null}'::jsonb -> 'x'` と `->> 'x'` | JSONのnull、SQLのNULL |
| `LIMIT -1`、`OFFSET -1` | `2201W`、`2201X` |

結果行が0件でも列名と型を照合します。順序を指定しない検索では重複を含めて比較します。順序が一意に決まらないLIMITでは、特定の1行だけを正解にしません。固定結果で比較するテストでは、一意に並ぶ条件を使います。

[式・型・JOIN・集計・ウィンドウ関数・CTEのAEL](../.ael/semantics.k) ／ [基本SQLと実測結果](../formal/postgres/queries.jsonl)

## 5. 表の定義が途中で変わったら

**通常の接続ではPostgreSQLの挙動を優先します。保存済みの履歴や別ブランチは、分岐・保存時点の表定義と行を維持します。** この違いが出るのは、列の型変更などで表のデータ全体を書き換える場合です。

整数の10が入った表を使います。下記は2つの接続で操作する順番です。

```sql
-- 準備
CREATE TABLE t (v integer);
INSERT INTO t VALUES (10);

-- 接続A。読み取り時点を決めるが、まだ t は読まない
BEGIN ISOLATION LEVEL REPEATABLE READ;
SELECT 42;

-- 接続B。自動コミット
ALTER TABLE t ALTER COLUMN v TYPE text USING v::text;

-- 接続A
SELECT v FROM t;  -- text 型、0行
COMMIT;
SELECT v FROM t;  -- text 型、1行、値は '10'
```

| 操作の違い | 接続Aから見える結果 |
| --- | --- |
| Aが先に表を読んでいた | AのロックでBの型変更が待機。Aは整数の10を読み続けます。 |
| Aが未参照で、Bが表全体を書き換えて確定した | REPEATABLE READとSERIALIZABLEでは新しい列型で0行。READ COMMITTEDの次の文は文字列の10を取得します。 |
| Bが型変更を取り消した | 元の整数の10が残ります。 |
| Bが固定の既定値を持つ列を追加しただけ | 既存行に新しい列の既定値が付きます。明示的な `pg_attribute` の検索では、古い時点の列一覧が返ることがあります。 |
| BがTRUNCATEして別の行を追加・確定した | 未参照だったAの古いスナップショットでは0行。次の新しいトランザクションで追加行が見えます。 |

0行という結果は、**データが消えたことを意味しません**。型変更後の表は参照できますが、書き直された行はAが読み取り時点を決めた後に作られたものです。アプリが件数を基に判断する場合は、マイグレーションと長いトランザクションの重なりに注意が必要です。

**Zerolith独自の合格条件**では、変更前の履歴を指定した接続、変更前に分岐した子、保存したスナップショットから復元したブランチの3箇所で整数の10を読めることを求めます。GCと再起動後にも確認します。この部分は製品実装後の検証です。

[PostgreSQLのMVCCの例外](https://www.postgresql.org/docs/18/mvcc-caveats.html) ／ [AELの判断と試験手順](../.ael/sessions.k)

## 6. 取り消したときに何が残るか

| 操作 | その後のROLLBACK TOでどうなるか |
| --- | --- |
| SAVEPOINT以降の行変更、DDL、ローカル設定 | SAVEPOINT時点に戻ります。対象のSAVEPOINT自体は再度使えます。 |
| SAVEPOINT以降に開いたカーソル | 閉じます。再びFETCHすると `34000` です。 |
| 以前からあるカーソルのFETCHやMOVE | 位置は戻りません。1行読んで取り消しても次のFETCHは2行目です。 |
| 以前からあるカーソルのCLOSE | 閉じたままです。 |
| カーソルの検索自体がゼロ除算などで失敗 | トランザクションは復旧できますが、そのカーソルを再利用すると `55000` です。 |
| 成功したSQLのPREPAREやDEALLOCATE | セッション内の作成・破棄は維持します。トランザクション全体を取り消しても同じです。 |

- **カーソル**　READ COMMITTEDでも、すでに開いたカーソルと新しいSELECTで結果が違うことがあります。WITH HOLDなしのDECLAREを単独で送ると、トランザクション外では `25P01` です。DECLAREとFETCHを1つのSimple Queryで送ると、その中では取得できます。通常のカーソルはトランザクション終了時に閉じます。WITH HOLDなら作成したトランザクションが成功した後も、確定時の結果を取得できます。
- **準備済み文**　検索順が早いスキーマに同名の表を新設しただけでは参照先は変わりません。検索パスの変更や参照先のDDLで再解析が発生すると、参照先が変わる場合があります。列の改名後、旧名を明示した `SELECT id` は再解析で `42703`、再解析に成功しても出力列名が変わる `SELECT *` は `0A000` となります。
- **次のトランザクションへの引き継ぎ**　通常終了時のCOMMIT AND CHAINとROLLBACK AND CHAINは分離レベル、読み取り専用指定、DEFERRABLEを引き継ぎます。読み取り時点、SAVEPOINT、SET LOCALは引き継ぎません。

[ROLLBACK TOの原典](https://www.postgresql.org/docs/18/sql-rollback-to.html) ／ [PREPAREの再解析条件](https://www.postgresql.org/docs/18/sql-prepare.html)

**エラー後にそのまま次のトランザクションを始める場合**には例外があります。SERIALIZABLE・READ ONLY・DEFERRABLEの3つを指定し、ゼロ除算の後にCOMMIT AND CHAINまたはROLLBACK AND CHAINを実行して確認しました。

| エラーが起きた場所 | 終了タグ | 次のトランザクションの設定 |
| --- | --- | --- |
| SAVEPOINTの外 | ROLLBACK | セッションの既定値。今回の環境ではREAD COMMITTED・READ WRITE・NOT DEFERRABLE |
| SAVEPOINTの内側 | ROLLBACK | 外側で指定したSERIALIZABLE・READ ONLY・DEFERRABLE |

## 7. ドライバーからまとめて送った場合

**SQL文字列を1回で送った場合**は、送信全体の構文を最初に検査します。次の2例はそれぞれ待機状態の接続から実行します。

| 1回の送信内容 | 返ってくる結果 | 最後の接続状態 |
| --- | --- | --- |
| `BEGIN; SELECT '猫'; SELCT 2; COMMIT` | 構文エラー `42601` のみ。位置は20文字目 | 待機中。BEGINも未実行 |
| `BEGIN; SELECT '猫'; SELECT nonexistent; COMMIT` | BEGINと「猫」の結果の後、列不存在 `42703`。位置は27文字目 | 失敗中。ROLLBACKが必要 |

エラー位置は対象SQLの先頭を1とし、日本語も文字単位で数えます。準備済み文の再解析では、短いEXECUTEの文字列ではなく、元のPREPARE内の位置が返る場合があります。制約違反ではエラーコードのほか、スキーマ名・表名・列名・データ型名・制約名のうち何が返るかも比較します。返却列が0個で3行ある場合と、行自体がない場合も区別します。

**ドライバーが拡張プロトコルで複数の処理を送る場合**は、どこで `Sync` を送るかで結果が変わります。`Sync` はサーバーから次の要求を受けられる状態を返してもらうための区切りです。

1. BEGINなしで3件のINSERTを送り、2件目が重複すると、1件目の成功応答は届きますが、変更は取り消されます。3件目は実行されません。
2. BEGINありで失敗した場合、同じ区切りの中に先回りして送ったROLLBACK TOも無視されます。Sync後、改めてROLLBACK TOを送ると作業を続けられます。
3. 遅延外部キー制約があると、INSERTの成功応答が届いた後で初めてSync時に `23503` が届く場合があります。この場合は待機状態に戻り、追加した行は残りません。

[拡張プロトコルの原典](https://www.postgresql.org/docs/18/protocol-flow.html) ／ [libpqの実測試験](../formal/postgres/extended.py) ／ [確定条件のTLA+モデル](../formal/Extended.tla)

## 8. 更新結果とマイグレーション

| 操作 | 合格条件 |
| --- | --- |
| INSERT、UPDATE、DELETEの `RETURNING old.v, new.v` | 実際の変更前後の値を返します。通常の追加では変更前、削除では変更後がNULLです。 |
| `ON CONFLICT DO UPDATE … WHERE false` | 戻り行は0件でも競合行はロックされます。別接続のNOWAITが失敗することを確認します。 |
| 部分一意索引 | 競合対象に対応する条件を指定できなければ `42P10`。別の一意制約まで無視しません。 |
| MERGE | 最初に成立した条件を適用します。別の書き込みを待った後は条件を再判定します。同じ対象を2回更新すると `21000` で全体が失敗します。 |
| MERGEの挿入先を別接続が先に確定 | 一意制約違反 `23505` を返す例があります。既存行を自動更新してはいけません。 |
| CHECK … NOT VALID | 既存の違反行を残したまま追加できます。新規の違反は拒否し、既存行を修正するまでVALIDATEは失敗します。 |
| 外部キーのMATCH FULL | 複合キーの一部だけがNULLなら拒否します。参照先の更新・削除がCASCADEやSET NULLの指定どおり反映されるかも確認します。 |

[PostgreSQL 18のMERGE](https://www.postgresql.org/docs/18/sql-merge.html) ／ [列と制約の変更](https://www.postgresql.org/docs/18/sql-altertable.html) ／ [追加したSQLと全応答](../formal/postgres/sessions.jsonl)

## 9. 再現方法と残りの検証

```sh
nix develop -c tools/postgres
```

ローカルの一時クラスタを作り、終了後に破棄します。既存のLean由来の12例に加え、761件のSimple Queryメッセージ、48本のトランザクション・接続試験、23本の拡張プロトコル試験を実行します。80組のロック検査は48本に含みます。さらに、型と代入4,860通り、3値論理・配列の検査、索引と全表走査の比較があります。[検証範囲と前提](verification-map.md)を併せて確認してください。件数は対応率ではありません。

固定例ではSQL、値、列名、組み込み型の識別子、型修飾子、コマンドタグ、エラーコード、トランザクション状態を記録します。複数接続の試験では、待機が必要な処理に対してブロック関係を確認してから先へ進めます。拡張プロトコルでは、準備済み文のパラメーターとテキスト・バイナリ形式での受け取りも一部確認しています。

TLA+では1接続・1行のモデルで、エラー後の読み飛ばし、明示的・暗黙的な確定、Sync時の遅延エラーを検査します。通信データの解釈は実機で確認します。別の[ポータルモデル](../formal/Portals.tla)では、SAVEPOINTを1段に限定し、取得位置や寿命を調べます。

[5種類のORMによる実機試験](orm-reference.md)では、各マイグレーションが実際に作る制約、発行したSQL、重複違反と再接続後の結果も確認します。

今後はBloodサーバーに同じ操作を実行し、製品側の結果を別途照合します。現時点では全SQL構文、すべての型・照合順序、任意の並行実行順、9クライアントの操作全体を検証したわけではありません。

## 10. 変形したクエリと実行履歴の照合

[合格条件](../.ael/query_oracles.k) ／ [PostgreSQLでの判定コード](../formal/postgres/query_oracles.py)

0、1、NULLを長さ0〜3で並べた40通りから、左右の入力1,600組を作ります。左の行の順番と重複を保ったまま、EXISTSと右側を重複排除したJOIN、NOT EXISTSと外部結合による除外を比較します。それぞれ独立に計算した行と列型も照合します。FILTERと条件付きcountも確かめます。

- 左が1、右が1と1の場合、通常のJOINに置き換えると行が2倍になります。
- 左が1、右がNULLの場合、NOT EXISTSは真、NOT INは不明です。

別の試験では、3接続がキー1〜3の範囲を読んでから、それぞれ固有の1件を挿入します。全員が空を見たのに3人とも確定する履歴は、どの順番で1人ずつ実行しても作れません。REPEATABLE READではこの履歴を実際に作り、検証器が直列化できないと判定することを確かめます。SERIALIZABLEでは同じ操作で1人が確定し、残る2人が `40001` になります。最初から順番に動かす対照試験では3人とも確定します。6通りの順序で計18履歴を検査します。対象は固定した範囲読み取りと新規挿入です。

## 11. COPYと接続再利用

[COPYとロックのAEL](../.ael/transfer.k) ／ [実際のクライアント試験](../formal/postgres/transfer.py)

- CSVの引用符なしの空欄と引用符付きの空文字、カンマ、改行、日本語、バイナリのNULLと空バイト列を区別します。入力は1バイトずつクライアントに渡し、出力は順序を決めて全バイトを比較します。
- 65バイトのバイナリ例で、末尾2バイトの終端記号を1〜2バイト省いても、クライアントが正常終了を知らせると3行が入ります。先頭47バイトで終えると完成した2行が入ります。最後の列の途中で切る例や、完全な終端の後に余分なデータを付ける例は `22P04` です。正常終了と、クライアントの中止や通信断は区別します。
- 重複キー、不正な整数、閉じていない引用符を途中に入れると、それぞれ `23505`、`22P02`、`22P04` です。SAVEPOINTまで戻すとCOPY前の行だけが残ります。
- SAVEPOINT以降のトランザクション単位のadvisory lockは取り消しで解放されます。セッション単位で2回取得したロックは1回の解放後にも残ります。DISCARD ALLはトランザクション中は `25001`、外ではロック、準備済み文、一時表、検索パスをリセットします。

### Blood の構文解析

[parser](../pkg/parser/parser.blood) は Nix で固定した libpg_query（PostgreSQL 18.4 由来）で Query 全体を一度に解析します。C の結果を解放する前に AST と診断を Blood の文字列へ移します。エラー位置は先頭を1とする文字数、AST 内の位置はバイト数です。ライブラリの診断には SQLSTATE がありません。実行時のエラーを含めた SQLSTATE の照合は SQL 実行・接続の検査で行います。

`nix develop -c blood test --engine native -k parser` は PostgreSQL 18.7 の参照試験と同じ5ファイルの761メッセージと、失敗の段階を実機で判別した[5件](../formal/postgres/parser.jsonl)を読み、正常終了時の文数、空入力、後続文の構文エラー位置などを検査します。実行エラーで後続文が省略される場合、応答済みの文数を下限にします。この検査だけでは行や型の一致を判定できません。

[実行用の命令への変換](../pkg/parser/statements.blood)では、デモで使う bigint・text の列定義、主キー・NOT NULL、単一列の非一意索引、列追加、行操作、等値条件、昇順の並べ替え、取引開始・確定・中止を扱います。対応外の句を含む文は、元の順番を保ったまま `Unsupported` として渡します。[変換の検査](../pkg/parser/statements_tests.blood)には、複数代入、部分索引、INSERT 内の LIMIT などを落とす誤変換を検出する入力も含めます。カタログ上の名前解決と SQL 実行結果は別に照合します。

### Open projection gap observed in the archive test

On the local Simple Query server at `fbdee60`, the last statement returns
`0A000`. The pinned PostgreSQL 18.7 server returns 1, 2, 3, 4 and 6.
The [single_s3 restart check](../formal/single_server.py) checks both columns
using `SELECT * FROM items ORDER BY id`. Keep this narrower projection as a
separate compatibility case.

```sql
CREATE TABLE items(id bigint PRIMARY KEY, label text);
INSERT INTO items VALUES (1,'saved'), (2,'saved'), (3,'saved'), (4,'saved'), (6,'saved');
SELECT id FROM items ORDER BY id;
```
