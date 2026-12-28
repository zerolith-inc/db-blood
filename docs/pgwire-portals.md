# PostgreSQL 18.7 の拡張問い合わせとポータル

**最終行を受け取った時点でも、問い合わせは中断中のことがあります。** クライアントが指定した件数にちょうど達すると、次の行がなくても `PortalSuspended` が返ります。結果を読み切ったか、変更が確定したかは別々に判定します。

[受け入れ条件の AEL](../.ael/portals.k) ／ [実機で照合するメッセージ列](../formal/postgres/portals.py) ／ [既存のセッション仕様](../.ael/sessions.k)

## 1. 3行を分けて読む

`Parse` で次の SQL に名前 `q` を付けます。`Bind` で作るポータル `p` は、実行に使う値、結果の形式、次に読む位置を保持します。

```sql
SELECT n FROM (VALUES (1),(2),(3)) AS t(n) ORDER BY n
```

明示的なトランザクションを開始せず、表の各行で応答を読み終えてから次の行を送ります。括弧内の最後の数字は Execute で要求する最大行数です。

| 送信順 | 受信順 |
| --- | --- |
| Parse(q) → Bind(p, q) → Execute(p, 2) → Flush | ParseComplete → BindComplete → DataRow(1) → DataRow(2) → PortalSuspended |
| Execute(p, 1) → Flush | DataRow(3) → PortalSuspended |
| Execute(p, 1) → Execute(p, 0) → Sync | CommandComplete(SELECT 0) → CommandComplete(SELECT 0) → ReadyForQuery(I) |

- 最後の行を含む回でも、上限に達した場合は完了タグが付きません。読み切った後の Execute でも先頭には戻りません。
- 2回目を上限2件または無制限の0に変えると、3行目に続いてその場で `SELECT 1` が返ります。最初から0なら3行と `SELECT 3` です。タグの件数は完了した回に送った行数です。
- Execute 自体は列情報を送りません。Flush に専用の応答はなく、Sync を送る前にそれまでの応答を読めます。

### INSERT RETURNING の完了タグと保存行数

一時表に `INSERT INTO events VALUES (1),(2),(3) RETURNING 1` を実行します。返す値を定数にして、挿入順が結果の順序を保証するとは仮定しません。

| 最初の Execute | 次の操作と応答 | Sync 成功後に増えた行 |
| --- | --- | --- |
| 上限1件で1行、中断 | 無制限で2行、`INSERT 0 2` | 1、2、3 |
| 上限3件で3行、中断 | 無制限で0行、`INSERT 0 0` | 1、2、3 |
| 上限1件で1行、中断 | 別のポータルで件数を確認後、Close で CloseComplete | 1、2、3 |

1回目の挿入を確定し、同じ文をもう一度実行して1行だけ受け取ると、同じ接続からは **Close 前に既に6行** 見えます。残りの結果を破棄して確定しても、再読した値は 1、1、2、2、3、3 です。

## 2. Flush までに成功しても取り消される例

主キー付きの空の一時表に対して `INSERT INTO events VALUES($1)` を準備します。各段階で同じ接続を使います。

1. 値1を Bind → Execute → Flush すると、BindComplete と `INSERT 0 1` を読めます。ReadyForQuery は届きません。
2. 同じ1を Bind → Execute → Flush すると、BindComplete に続いて ErrorResponse（SQLSTATE `23505`）が届きます。
3. 値2の Bind → Execute → 準備済み文の Close → Sync を送ります。Sync より前の操作は飛ばされ、応答は ReadyForQuery(I) だけです。
4. 残っている準備済み文に3を渡して実行し、同じ送信単位で全行を読むと3だけが返ります。1は取り消され、2は実行されていません。Sync は ReadyForQuery(I) を返します。

明示的なトランザクションでは正常時の Sync は `T`、エラー後は `E` を返します。`E` のまま再度 Sync しても `E` が続きます。下記の SAVEPOINT の例では `ROLLBACK TO` で `T` に復帰します。

## 3. 準備済み文とポータルの寿命

| 操作 | 準備済み文 | ポータル |
| --- | --- | --- |
| 無名 Parse | 無名の文を置換 | 元の文に結び付けた無名・名前付きの両方を続行可能 |
| 無名 Bind | そのまま | 無名だけを置換し、名前付きの読み取り位置を維持 |
| 明示的なブロック内で空文字の Simple Query | 無名の文が消える | EmptyQueryResponse → ReadyForQuery(T) の後も無名を再開可能 |
| 同じブロック内で Simple Query の `SAVEPOINT s` | 無名が消え、名前付きが残る | 無名が消え、名前付きが残る |
| 正常な明示的ブロック内の Sync | 維持 | `T` を返し、中断位置を維持 |
| 暗黙の確定、または拡張問い合わせで COMMIT・ROLLBACK | 無名も名前付きも再度 Bind 可能 | 中断中でもどちらも終了 |

トランザクション終了の試験では、別名の文とポータルで COMMIT または ROLLBACK を実行します。Simple Query による無名オブジェクトの置換と、トランザクション終了の効果を区別できます。

- 文とポータルに同じ名前 `q` を使えます。1行目で中断し、文だけを Close して同名の `SELECT 9` を Parse しても、元のポータルは2、3を返します。ポータルも Close して新しい文を Bind すると9を返します。どちらも Close を繰り返すと毎回 CloseComplete が返ります。
- 完了済みでも Close 前の名前付きポータルに重ねて Bind すると `42P03` です。存在しないポータルの Describe・Execute は `34000`、存在しない文の Describe・Bind は `26000` です。
- SAVEPOINT 前に作った outer と、その後に作った inner で各1行読みます。`ROLLBACK TO` すると outer の次は2、inner は `34000` です。Sync → `ROLLBACK TO` で復帰して inner を作り直し、1行目で中断して RELEASE すると、inner は2、3を、outer は3を返します。

## 4. Describe の列情報と形式

`SELECT $1::int AS k, $2::text AS v, $3::bytea AS b` では次の順に照合します。

1. Parse → Describe(文) → Flush に対して ParseComplete → ParameterDescription(23, 25, 17) → RowDescription が届きます。列名は k、v、b、型長は 4、−1、−1 です。
2. Bind → Describe(ポータル) に対して BindComplete → RowDescription が届きます。パラメータ型の通知は付きません。ポータルごとに指定した形式で、同じ文の再 Describe は全列テキストのままです。
3. 形式コードは0がテキスト、1がバイナリです。指定なしは全列0、1個なら全列共通、列数分なら列ごとに適用します。入力と出力を独立に切り替えます。例えばテキストの `-42` と `\x00ff` はバイナリでは `ff ff ff d6` と `00 ff` です。逆方向も照合します。
4. 形式を (1, 0, 1) にしたポータルで −42、「日本語」、`00 ff` を読み、中断中に別のポータルで7、空文字、NULLを読みます。元のポータルを Describe し直しても形式と位置が保たれます。長さ −1 は NULL、長さ0は空の値です。

一時表 `items(id int, label varchar(5))` から `SELECT label AS renamed, id + 1 AS computed, id FROM items` を実行した場合、行がなくても以下の列情報を返します。表の OID は同じ接続で `'items'::regclass::oid` から取得して照合します。

| 列 | 表 OID | 表の列番号 | 型 OID | 型長 | 型修飾子 | 形式 |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| renamed | items の OID | 2 | 1043 | −1 | 9 | 0 |
| computed | 0 | 0 | 23 | 4 | −1 | 0 |
| id | items の OID | 1 | 23 | 4 | −1 | 0 |

### 空の問い合わせ、0列、0行の区別

| SQL | ポータルの Describe | Execute |
| --- | --- | --- |
| 空文字 | NoData | EmptyQueryResponse |
| `CREATE TEMP TABLE empty(i int)` | NoData | CommandComplete(CREATE TABLE) |
| `SELECT` | RowDescription(0列) | DataRow(0列) → CommandComplete(SELECT 1) |
| `SELECT 1 AS n WHERE false` | RowDescription(整数1列) | CommandComplete(SELECT 0) |

パラメータのない文を Describe した場合も、先頭に件数0の ParameterDescription が付きます。

## 検証の範囲

[検証用クライアント](../formal/postgres/portals.py) は `ZDB_REFERENCE_SOCKET` が指す一時 PostgreSQL 18.7 の Unix ソケットにだけ接続します。テストごとに新しいプロトコル 3.0 の接続を開き、起動後の応答の種類、順番、内容と、終了時に余分な応答がないことを検査します。エラーの照合対象は SQLSTATE です。既存の [libpq 試験](../formal/postgres/extended.py) と併せて確認します。

[TLA+モデル](../formal/Portals.tla)では、明示的なトランザクション内で名前付きSELECTポータル2個、各3行、取得上限0〜4、SAVEPOINTを1段に限定します。Bind、Execute、Close、Sync、SAVEPOINT、ROLLBACK TO、RELEASE、トランザクション終了の成功する操作を組み合わせ、取得位置、中断の有無、破棄される範囲を検査します。例えば、残り3行を上限3件で取得して完了とする誤った規則は、Bind直後のExecuteで反例になります。読み飛ばしとエラー回復は[別のモデル](../formal/Extended.tla)に分けています。

[The two-server test](../formal/extended_process.py) interleaves named and unnamed SELECT batches while another connection updates and deletes rows. Two portals bound on opposite sides of an update return different versions of the same key, even after the source statement is closed and replaced. It checks the original Bind snapshot, per-column formats, repeated Describe, Flush, Sync, Close and reuse after errors. [The Blood executor tests](../pkg/executor/portal_tests.blood) check that resuming never rescans the table and that branch expiry prevents the next batch or completion tag. The first Execute loads the matching rows into memory and retains their order for ORDER BY. The limit controls how many rows each response returns.

## 分割取得と権限の失効

これはZerolithのブランチと認証情報に適用する追加条件です。PostgreSQL実機で確認した通信順とは区別します。

1. 3行ある結果に対して `Execute(p, 2)` を実行します。1行目を送った後で権限が失効しても、2行目まで返し、`PortalSuspended` で中断します。
2. 続く `Execute(p, 1)` は3行目を返す前に拒否します。失効前にパイプラインで届いていても、実行開始が期限以降なら同じです。残り0行で完了タグだけを取得する場合も再確認します。
3. 最初から `Execute(p, 0)` が実行中なら、その1回で残りをすべて返せます。失効後に新しく `Execute(p, 0)` を始めることはできません。

SQLの `FETCH` も要求ごとに再確認します。`Flush` で処理済みの応答を送ることや、`Sync` で通信を同期することは追加取得の許可にはなりません。書き込みは結果を取得済みでもコミット時に権限を再確認します。

## ローカル接続を実装する前の比較

`nix develop -c python3 -I formal/postgres/local_server.py` は、空の `main` を使い、PostgreSQL 18.7 でデモの一括投入と重複時の取り消しを確認します。同じ接続で16件の Simple Query を送り、空文字・NULL・日本語、構文エラー、途中の COMMIT、失敗した取引と回復を照合します。未確定の追加行を読み取ってから切断し、再接続で確定した2行だけが見え、切断前と同じ主キーを追加して取り消せることを確認します。比較器は列値の取り違えや取引状態の誤りなど12件の負例を拒否します。

続けて psql 18.7 の `\bind` で追加、検索、更新、削除を実行します。重複キーの `23505` を SAVEPOINT で回復し、それより前の変更が確定したことと、`\d` の列・制約・索引の表示を照合します。操作対象外の2行目が最後まで変わらないことも確認します。ここでの合格は参照機の記録に限ります。Blood の起動、認証、再起動とほかのクライアントは別途検証します。

同じコマンドで[通信記録](../formal/postgres/simple_frames.py)も検査します。別の接続で長さの途中と日本語の途中で送信を分け、続く Query をまとめて送ります。14件の応答順、カタログと照合した表ごとの OID、列番号、各 Query の末尾に1回だけ届く ReadyForQuery を確認し、12件の誤応答を拒否します。
