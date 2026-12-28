# Zerolith DB　Phase 1 確認用仕様

**普段はPostgreSQL用のアプリから使い、エージェントには本番のある時点から分けた書き込み可能なDBを渡せます。** エージェントが列を増やしても、行を消しても、本番には反映されません。作業後は差分を見て、ブランチごと破棄できます。通常の分岐から成果を取り込むには、本番に生じる変更を審査し、管理者がその内容を明示的に承認します。

初期製品のサーバー、SQL、ストレージ、複製、管理API、CLIを **Blood** で作ります。Linuxで単一バイナリを動かすセルフホスト型OSSを目指します。現在は[ローカルのブランチ対応KV](branch-kv.md)で[複数の取引](transaction-schedules.md#bloodのkvで確認する範囲)を実行し、[デモのSQLをBloodに直接渡して検証](verification-map.md#m5-の分岐と-ddl)できます。[ローカルサーバー](verification-map.md#m6-のローカル接続)では、管理者が `psql` から `main` に接続できます。以下は管理APIやCLIを含むPhase 1の仕様です。

[実装マイルストーン](milestones.md)で、開発の順序と各段階の完了条件を確認できます。

## エージェント利用時の標準動作

| 場面 | 確定した仕様 | 利用上の注意 |
| --- | --- | --- |
| 多数のブランチが同時に重い処理を始める | 復旧とキャンセルに必要な余力を確保します。作業ブランチは通常処理の空きを使えます。競合時は `main` を含む保護ブランチを優先し、接続数にかかわらずブランチごとに公平に割り当てます。 | 優先順位だけで実行中の処理を打ち切りません。混雑が続くと作業ブランチの待ち時間が延びます。 |
| ローカルでSQLの実行中に届いたキャンセルを、ファイル記述子不足で受け付けられない | 完了したQueryの応答は返し、その接続の次のQueryは、先に届いたキャンセルを処理してから開始します。 | 別の接続は読み取りを実行できます。その完了時にも受付が止まっていれば、その接続も次のQueryは受付の回復を待ちます。送信終了時に次のQueryが未完成なら取引を取り消してロックを解放し、受信済みなら回復後に応答を返します。 |
| 同じSimple Queryの途中で、確定直後に時計が戻り次の文を開始できない | 完了済みの応答を順に1回ずつ返し、`FATAL 57P01` で接続を閉じます。 | `COMMIT` の応答を受けた取引は確定済みです。切断時に `ReadyForQuery` は返りません。 |
| ローカルの接続上限を引き上げる | WALとキャンセル用の空きがあれば、回復直後の接続から通常どおり認証してSQLを実行できます。 | キャンセル専用の枠しか残っていないときは通常接続に `53300` を返します。 |
| 分割取得の途中で認証情報やブランチの期限が切れる、または権限を取り消す | 実行中の1回分を返し、次の `Execute` や `FETCH` は行を返す前に拒否します。 | 送信済みでも待機中なら実行開始時に再確認します。[取得件数による違い](pgwire-portals.md#分割取得と権限の失効)があります。 |
| 過去の状態を参照する | 通常の履歴は初期設定で直近24時間を保持します。長期保存したい時点には名前付きスナップショットを作成します。 | 更新が多いほど必要容量が増えます。別途保護されたデータは24時間経っても回収できないことがあります。 |

[受け入れ条件](../.ael/control.k)と[検証範囲](verification-map.md)を分けて記載しています。

## エージェントの作業を本番へ取り込む

1. 通常の作業ブランチか、元の値を置き換えたマスキング付きブランチを渡します。後者は再分岐や復元後も本番への反映対象外です。
2. 必要に応じて、同じエージェントの全接続に共通の行数・書き込み量・実行時間の上限を設定します。
3. 管理者が本番で生じる変更を連鎖削除まで含めて確認します。検証SQLを実行し、競合や未確認の影響が残っていれば反映を止めます。
4. 承認時に作業側と本番の両方の版を確認します。審査後にどちらかが変われば再審査です。成功時は変更全体を一度に確定します。

[管理者が使うコマンド、予算の数え方、承認できない例、行の由来と容量の確認](agent-work.md)

## 既存の基本方針

| 判断 | 提案 | ユーザーから見た意味 |
| --- | --- | --- |
| 過去に戻す | 保存した時点から新しいブランチを作る | 復元に失敗しても現在のデータはそのままです。元のブランチを削除した後も、保存済みのスナップショットから復元できます。 |
| 差分の見せ方 | 共通祖先から左右それぞれの変更を返す | 両方が同じ行を編集しても、片方が隠れません。主キーのない表は同じ内容の行が何件増減したかを返します。 |
| 本番の分岐権限 | コピー元の全データを持ち出せる権限と作成先の権限を要求する | 一部の行だけ読めるエージェントが分岐して残りの行を取得することを防ぎます。管理者が作業用ブランチを用意して、そこだけの権限を渡せます。 |
| 操作のやり直し | 管理APIの成功結果と確定した業務エラーをリクエストIDでDBの存続中保持する | 作成の応答を受け取れなくても同じIDで照会・再試行できます。リクエスト数に応じた保存コストがかかります。通常のSQLは自動再送しません。 |
| 互換性の合格ライン | PostgreSQL 18を基準に、下記9クライアントの指定操作をすべて通す | SQLの一部が通っただけで互換とは表記しません。バージョンを記録し、確認した範囲を明示します。 |

## 1. エージェントに作業を渡す

ローカルの利用イメージです。初期管理者はそのDBの全ブランチを操作できます。管理者が起動して、別のターミナルから管理者として操作します。接続時の認証情報は表示例から省いています。

```sh
zerolith start
```

```sh
psql postgres://localhost:5432/main -c \
  "CREATE TABLE items (id bigint PRIMARY KEY, label text NOT NULL);
   CREATE INDEX items_label ON items(label);
   INSERT INTO items VALUES (1, 'base'), (2, 'keep');"
zerolith branch create trial --from main --ttl 3600
psql postgres://localhost:5432/trial -c \
  "ALTER TABLE items ADD COLUMN child_only text;
   DELETE FROM items WHERE id = 1;
   UPDATE items SET label = 'child' WHERE id = 2;"
zerolith branch diff main trial --json
```

この時点で `main` には元の2行が残ります。`trial` だけに列が増え、2番の行だけが残ります。サーバーの再起動後も同じ結果を求めます。これが最初に人に見せられるデモです。**Phase 1の完了には、後述の障害試験と互換性試験も必要です。**

### 誰が何をできるか

- 実際に作業を渡すときは、管理者が `trial` の接続・読み取り・書き込み権限と対応するSQLロールを付与します。エージェントはその権限で期限付きの接続情報を取得できます。パスワードは発行時に一度だけ受け取ります。この接続情報で `main` には入れません。
- 管理の起点はDBです。DB内のブランチと名前付きスナップショットには別々に権限を付与します。認可にはDB ID、対象の種類と不変ID、所属する範囲を使います。
- 接続時に対象を決めます。接続中にSQLで別ブランチへ移ることはできません。削除した名前を再利用しても、古い接続、権限、操作履歴は元のIDに紐づきます。
- 読み取り、書き込み、スキーマ変更、分岐、履歴閲覧、管理の権限を分けます。ブランチ権限の内側でSQLのロールと行単位のポリシーを適用します。
- 認証情報とブランチに別々の有効期限を設定できます。期限切れ・権限取り消し後の新しい文やコミットは拒否します。すでに実行中の読み取りは、その取得要求の範囲で完了できます。
- ブランチ管理はCLIと管理APIで同じ操作を使えます。期限の解除は `zerolith branch ttl trial --clear`、応答を受け取れなかった操作の照会は `zerolith request show REQUEST_ID` で行えます。エージェントIDや実行IDで確定した操作を追跡できます。パスワード、SQLの引数、行の内容は履歴に残しません。

[管理APIとCLIの入出力・エラー一覧](../.ael/control.k)

### 顧客ごとに本番ブランチを持つ

[顧客分離の受け入れ条件](../.ael/branch_scope.k)では、アプリが顧客IDごとにDB IDと本番ブランチの不変IDの組を保存します。ブランチIDはDB内でのみ一意です。顧客台帳、組織、契約、料金プラン、配置の自動化はOSSの起動条件に含めません。DB管理者は信頼する前提です。書き込みの確定順、機器、復旧単位はDB内で共有します。処理時間からの推測防止、専用の性能や障害分離は保証しません。

たとえば管理者が `main` の12版のスキーマと初期データに顧客情報が含まれないことを確認し、作成ごとにその版を承認します。以下は実装予定の操作です。

```sh
zerolith branch create A --from-template main --at 12
zerolith branch create B --from-template main --at 12
zerolith branch create A/staging --from A
zerolith branch create B/staging --from B
```

- **分岐元と権限の範囲を分けます。** AとBは独立した保護済みの本番です。共通のテンプレートの権限や過去の履歴は引き継ぎません。作成後に `main` のスキーマを変更しても既存の顧客ブランチには反映されません。全顧客への一括配布はPhase 1の対象外です。通常の分岐・復元は同じ範囲に限ります。別の顧客やマスク済みデータから顧客を初期化できません。
- **名前は親ごと、スナップショット名は分離範囲ごとに解決します。** Aだけに権限があれば、Bの有無で一覧、件数、エラー、統計、差分や再送結果が変わってはいけません。接続プールの再利用時にも照合します。
- **保護中は削除と期限設定を拒否し、許可された通常のSQLは実行できます。** `main` は常時保護します。他は管理者が `branch protect NAME` と `branch unprotect NAME` で切り替えます。期限は保護の前に明示的に解除します。保護を外しても所属や権限は変わりません。
- **移出入は1つの確定版に限定します。** `zerolith branch export A --at VERSION --output FILE` でスキーマ、行、索引定義、採番状態とマスクの由来を取り出します。元の権限、認証情報、履歴は含めません。`zerolith branch import NAME --input FILE` で信頼した出力を検査し、新しいDBの保護済み `main` として一括公開します。既存DBの上書きやマスクの解除はできません。

管理操作の再送はDB・認証済み主体・要求IDで識別します。DB作成と移入はローカルストア・操作者・要求IDを使います。移行前の異なるテナントでDB IDが重複し得るため、旧形式は元のファイルを保持して拒否します。新形式は空の保存先で開始します。

現行のBlood実装では、別の親に同名の `staging` を作ると2件目が拒否されます。顧客分離は[参照モデルでの検証段階](verification-map.md)です。実機で受け入れ試験に通るまでは顧客間の分離に利用できません。

## 2. 同時に変更した場合

[全コピーと差分の照合](branch-oracle.md) ／ [親のトランザクション中に分岐する手順](fork-order.md)に、分岐の受付、親の確定、分岐の確定、親への応答の順で結果がどう変わるかを記載しています。

[ローカルKVの履歴回収](branch-kv.md#履歴回収の追加検証)では、保持する版の間で読み取りと差分が変わらないことをLeanで証明します。Bloodでは操作順を変えて全件コピーと照合し、チェックポイント作成と復旧が続けて失敗した場合にも削除した値が復活しないことを調べます。

次はデモを広げた合格試験です。S3への転送を止めたまま分岐し、親子で別の変更を加えます。

| 読む場所 | 1番の行 | 2番の行 | 追加された列 |
| --- | --- | --- | --- |
| 分岐した瞬間 | base | keep | なし |
| 親の main | parent | keep | parent_only |
| 子の trial | 削除済み | child | child_only |
| trial から作った孫の leaf | 削除済み | child | child_only |

1. 子のスナップショットを保存し、孫を作ります。差分は共通祖先から見て、親では1番が更新、子と孫では1番が削除、2番が更新となります。
2. 子を削除して保存した時点から別のブランチを復元します。スナップショットを削除した後も、復元先の行・列・索引が子と一致し、そこに書き込んでも親と孫が変わらないことを確認します。その後、復元先を削除します。
3. 通常の履歴保持期間を過ぎた後に、ファイルの再編と不要データの回収を行い、プロセスを強制終了します。
4. 再起動後、親と孫が表の結果と一致することを確かめます。全件走査でも索引経由でも、孫で1番の行が復活したら失敗です。子が期限切れで削除される場合も同じです。

**過去の読み取り**ではバージョンか日時を選びます。日時ならその時刻以前の最後の確定状態を返し、同時刻はバージョン順で決めます。保持期間外やブランチ作成前の指定はエラーです。読み取り中の時点と名前を付けて保存した時点は、通常の履歴回収から保護します。

通常の `SELECT` でも、`WHERE` と `ORDER BY` の列名と型は読み取り時点の表定義で確認します。`tableoid` はその表の OID です。`WHERE tableoid=NULL` は0行を返し、単一の表では `ORDER BY tableoid` の全行が同順位です。`ORDER BY xmin` は PostgreSQL と同じく `42883` になります。行の物理位置やトランザクション ID、コマンド ID の実値が必要な式は未対応で、現時点では `0A000` を返します。

履歴接続では、更新や行ロックを伴う読み取りを実行する前に、保存した表定義で列名と型を確認します。例えば `WHERE ctid=1` は演算子のエラー（`42883`）、`FOR UPDATE OF public.t` は対象名の構文エラー（`42601`）です。正しく解決できた場合は読み取り専用エラー（`25006`）を返します。

通常の履歴は過去参照・過去からの分岐・確定した操作履歴に適用します。初期値は経過時間で86,400秒です。ちょうど24時間前を含みます。例えば最後の更新が30時間前なら、24時間前を日時指定するとその更新後の状態が見えます。30時間前のバージョンを直接指定すると期間外です。保存済みの時点は権限のあるスナップショットIDで参照できます。

保持期間を0秒にすると通常の過去参照は無効になります。現在の状態、取得済みの読み取り、子ブランチ、差分の共通祖先、名前付きスナップショット、復旧に必要なデータは引き続き保護します。期間を延ばしても回収済みの履歴は復元されません。

[分岐・時点指定・差分](../.ael/branches.k) ／ [実ファイルと読み取り](../.ael/storage.k)

## 3. PostgreSQLで使っている何が動くか

[互換性の詳細とPostgreSQL実機での確認例](postgres-compatibility.md)に、分離レベル別の読み取り結果、ロック待ち、エラー後の状態、クエリの型と値をまとめました。通常の接続では表の書き換え後に古い読み取り時点から0行に見える場合もPostgreSQLに合わせます。保存した履歴や別ブランチは元の表定義と行を維持します。アプリから見える挙動は原則としてPostgreSQL 18に合わせます。大きなトレードオフが生じる場合は、互換性を変更する前に判断を仰ぎます。

| 利用先 | Phase 1で合格させる操作 |
| --- | --- |
| psql | テーブル作成、パラメータ付き読み書き、重複エラーからの復帰、表定義の表示 |
| DBeaver | スキーマ、列、索引、外部キーの表示と行編集 |
| sqlx、PostgreSQL JDBC | 接続プール、準備済み文、NULL・バイナリ値、ロールバック、エラー後の接続再利用 |
| Drizzle、Prisma、SQLAlchemy＋Alembic、Django ORM、Active Record | 通常のPostgreSQL接続設定でマイグレーション、関連データ取得、作成・参照・更新・削除、一意制約違反、ロールバック、再接続 |

The [extended query process test](../formal/extended_process.py) uses libpq 18.7
`exec_params` and raw frames to compare single DDL, DML and SELECT statements
with unnamed portals and no row limit. An unnamed statement survives Sync.
In an explicit transaction, Describe still works after Execute. A SELECT sees
committed rows and the session's own writes up to Bind. A second Execute on a
drained SELECT returns `SELECT 0`. Repeating DML without RETURNING gives `55000`.

**Analysis and revalidation.** Parse checks relation and column names, WHERE
operators, assignment targets, string conversions and VALUES widths. After an
INSERT, parsing `SELECT * FROM t ORDER BY bad` before Sync gives `42703` at
position 26. Another connection sees only rows committed through the preceding
Sync. The first connection can retry the INSERT. If a concurrent ADD COLUMN
changes the result of `SELECT *`, Bind fails before BindComplete and Describe
statement fails just after reporting zero parameters. Both report `0A000`.
Reparse to see the new column. Replacing a rolled-back column with one of the
same type and a different name also invalidates the old result.

**Batched SELECT.** For a named or unnamed three-row SELECT, limits of 2 then 2
produce two rows and PortalSuspended, followed by one row and `SELECT 1`.
Limits of 2 then 1 suspend on the final row too. The next Execute returns
`SELECT 0`. A limit of zero drains the remaining rows. An explicit transaction
allows resumption across Sync. INSERT RETURNING remains a separate acceptance
target.

**Named portals.** The [portal checks](../.ael/portals.k) also compare named
`prepare` and `exec_prepared` calls with PostgreSQL 18.7. A statement and a
portal can share a name. Duplicate names within one namespace fail with `42P05`
for Parse and `42P03` for Bind. Closing or reusing a statement name preserves
each existing portal's parameters, formats and snapshot. Commit and rollback
release ordinary portals while retaining prepared statements. The [bounded
model](../formal/NamedBindings.tla) checks two portals across one external
commit and reuse of the source name. Each SELECT resumes at its own next row
after Sync, even if another portal is closed and rebound under the same name.

Protocol names match on the first 63 bytes, even when that boundary splits a
UTF-8 character. In an explicit transaction, a named SELECT portal keeps its
table in use from Bind until Close or transaction end. The same session gets
`55006` on `ALTER TABLE ... ADD COLUMN` while that portal is open, even after
fetching all rows or closing the source statement. Parse alone permits the
change.

A Simple Query ALTER TABLE replaces the unnamed portal before checking table
use, so a suspended unnamed SELECT alone allows the change.

After a named SELECT suspends and the client sends Flush, a Simple Query UPDATE
before Sync leaves the bound formats and remaining rows intact. Closing the
portal permits ADD COLUMN. Describe of the original statement then reports its
parameter types and fails with `0A000`. After rollback, the same statement can
bind again.

**Parameters.** For INSERT VALUES and column equality, Parse infers parameter
types from columns when OIDs are omitted or zero. Explicit OIDs 20 and 25 mean
bigint and text. Describe statement lists types in parameter order. Bind accepts
text or binary per parameter and distinguishes NULL from an empty string.
A binary bigint uses eight signed bytes in network order. Short input gives
`08P01` and long input gives `22P03`. Conversion failure skips BindComplete
and discards requests through Sync. Rebinding uses fresh values. Replacing the
statement leaves an existing portal's values intact.

Assigning `9223372036854775808` to bigint gives `22003`. Quoted input fails at
Parse with a position. Numeric input passes Parse and fails at Bind without a
position, even for an UPDATE matching no rows. After Sync without Execute,
another connection cannot see the preceding uncommitted INSERT. A bigint
equality comparison matches no rows and assignment to text preserves the digits.

**Result formats.** Bind defaults to text and accepts one code for all columns
or one per column. Text uses 0 and binary uses 1. Binary bigint and oid use
eight and four bytes respectively in network order. Text retains its UTF-8
bytes. Lengths −1 and 0 distinguish NULL and empty text. Portal Describe and
Execute keep the selected formats across explicit Sync and statement replacement
until the next Bind. Statement Describe and Simple Query always use text.

Multiple result codes must match the number of result columns or Bind returns
`08P01`. Describe portal echoes even an unsupported code. Execute reports
`22023` just before sending the first row. Empty results and commands without
result columns avoid that error.

**Visibility and recovery.** Flush exposes responses while writes stay private.
A successful implicit Sync publishes them. After an error, the server discards
requests through Sync. In a failed explicit transaction it reports `E` and
rejects further writes. A previously bound COMMIT or ROLLBACK cannot end the
failed block. After a Parse error its Execute gives `25P02`. After numeric
overflow during Bind, Execute gives EmptyQueryResponse. A SELECT result format
count mismatch leaves both Describe portal and Execute reporting `25P02`.

With a pending ROLLBACK, an input format count or parameter count mismatch at
Bind leaves Execute reporting `25P02`. A value read or conversion failure
already replaced the portal, so Execute returns EmptyQueryResponse. In the
failed block a parameterized ROLLBACK cannot bind. A fresh parameterless
ROLLBACK bound after failure remains executable across Sync and another Parse
error, and restores idle status `I`.

**Historical sessions.** The original rows and columns survive rebind after a
concurrent UPDATE and ADD COLUMN. DML and DDL return `25006` at Execute and a
locking SELECT returns it at Bind. Reusing a branch or snapshot name cannot
restore access through the retired ID. Even a drained portal rejects Execute.
A fresh ROLLBACK can still run after failure.

[The historical executor test](../pkg/executor/history_fetch_tests.blood) drops
a branch, reaches its TTL or releases a snapshot with unread rows, at
exact-limit suspension, and after completion. Each next Execute fails before
returning a row or completion tag. The internal executor API restores the
committed `application_name`, reports `E` at Sync and accepts a newly bound
ROLLBACK. The SQL server closes the connection with `FATAL 57P01` on target
invalidation.

[pgJDBC 42.7.8 の接続試験](../.ael/startup.k)は JVM が UTC のときにローカルの `main` へ接続し、`DateStyle=ISO` と `TimeZone=UTC`、ドライバーが単独で実行する `SET application_name` の反映を確認します。拡張 Query を使うプールの操作は別に判定します。

Simple Query では、明示的な取引の外での `COMMIT` と `ROLLBACK` は `25P01`、取引中の再度の `BEGIN` は `25001` の警告を、それぞれの完了応答の直前に1回返します。暗黙の取引から最初の `BEGIN` へ移る際は警告しません。失敗中の `BEGIN` は `25P02` で拒否し、`COMMIT` は警告なしで `ROLLBACK` として完了します。

When extended queries follow Simple Query `SET application_name`, warnings
immediately precede the corresponding command completion. After ROLLBACK or
an explicit transaction error at Parse, Bind or Execute, the server reports
the restored value once, immediately before ReadyForQuery at Sync. Flush sends
no notification. Committing the setting or completing COMMIT as ROLLBACK after
failure sends no duplicate. Extended SET remains a separate target.

別の2接続で、Simple Query の `SET application_name` を PostgreSQL 18.7 と照合します。1回の Query に複数の SET があっても、すべての完了応答やエラーの後、ReadyForQuery の直前に最後の有効値を1回だけ通知します。前回の通知と同じ値に戻った場合は通知しません。`DEFAULT` は接続ごとの起動値に戻します。

明示トランザクション中の変更はその Query の末尾で通知します。COMMIT で値を保持し、ROLLBACK で取引前の値に戻します。途中でエラーや待機中の取消が起きると、そのエラー応答で取引前の値に戻るため、続く ROLLBACK では再通知しません。同じ Query の途中で COMMIT が成功した場合、後の文が失敗しても確定した値は残ります。ロック待ちの途中では設定値を通知せず、再開後の完了時に判定します。

- **SQL**　各種JOIN、集計、ウィンドウ関数、再帰CTE、サブクエリ、UPSERT、RETURNING、スキーマ変更、複合索引、主キー・外部キー・一意性・CHECK・NOT NULLを扱います。
- **型**　整数、浮動小数、NUMERIC、文字列、真偽値、バイナリ、UUID、日時、JSONB、配列などが対象です。値の型、NULL、文字表現とバイナリ表現を照合します。
- **トランザクション**　標準はREAD COMMITTEDで、通常の読み取りは文ごとに状態を確定します。READ UNCOMMITTED、REPEATABLE READ、SERIALIZABLE、行ロック、SAVEPOINT、DDLのロールバックも対象です。[索引削除と競合する表作成や読み取り](transaction-schedules.md#drop-index-と名前の再利用)では、待機中に確定した名前の変更を反映します。競合で再試行が必要なら呼び出し元へ通知します。通常の採番はロールバックしても戻りません。新規作成・再開始したシーケンスは例外です。
- **互換性の判定**　同じ初期状態と操作で、PostgreSQL 18と結果、型、件数、エラーコード、トランザクションの状態、最終データを比較します。対応していない機能や分離レベルは明示的に拒否します。

[5種類のORMが実際に発行するSQLと制約の違い](orm-reference.md) ／ [SQLとクライアント別の条件](../.ael/postgres.k) ／ [トランザクションと競合](../.ael/transactions.k)

## 4. どこまで障害に耐えるか

[ファイルの構造と回収](storage-records.md) ／ [3台のWALとリーダー交代](quorum.md) ／ [ローカルWALの停止位置ごとの復旧結果](recovery-order.md)で、同期前後、公開前後、成功応答の消失、復旧中の再停止を区別します。

| 構成 | 書き込み成功を返す条件 | 障害後に戻せる範囲 |
| --- | --- | --- |
| ローカル1台 | ディスクにWALを同期し、確定した変更を公開 | ディスクが残ればプロセス停止前に成功した変更を復旧。ディスクを失うと復旧保証はありません。 |
| 1台＋S3互換ストレージ | ローカルと同じ。S3への転送は非同期 | ディスクを失った場合は、S3だけで復元できると確認した位置までです。 |
| 3台＋S3互換ストレージ | 3台中2台以上がWALを永続化し、合意して変更を公開 | 1台故障しても成功済みの変更を保持します。過半数を失った場合は書き込みと最新状態の読み取りを止めます。 |

- 1つのDBには、全ブランチを通じて書き込み順を決めるリーダーが1つあります。古いリーダーは復帰しても勝手に書き込みを再開できません。
- 確定した変更はまずWALという復旧用ログに記録します。整列済みの読み取り専用ファイルを共有し、子が変更した分だけ別に保存します。S3の転送が遅れていても、必要なログを保持していれば分岐できます。
- 応答を受け取れなかった書き込みは成功している場合があります。管理操作は同じIDで照会・再試行します。確定した重複名エラーも記録します。通常のSQLを無条件に再送すると、二重に反映される可能性があります。明示的な取引では、書き込み前に取得した追跡IDで確定結果を照会できます。証拠が失われた場合は不明と返します。
- ディスク消失後の[外部復元](archive-gc.md)は、報告した位置で止めます。それより後の完全な WAL が残っていても取り込みません。必要なデータが欠けていれば、以前の位置に戻さず復元を拒否します。
- [S3 復元試験](../formal/s3_restore.py)では、ローカルの使い捨て S3 互換サーバーから匿名で取得します。位置 13 までの WAL を含む同じデータを再取得しても、指定した位置 12 で止めます。必要な run の 404、WAL の 1 バイト不足、サーバー停止時には、同名のローカルファイルがあっても復元先を公開しません。公開記録の作成・選択、認証付き通信、DB サーバーへの統合は別途検証します。
- `zerolith status` で確定済みの位置と外部復元できる位置を分けて表示します。転送障害で空き容量が足りなくなれば、復旧に必要な履歴を残して新規書き込みを制限します。
- 自動休止は任意で、既定は無効です。有効時もトランザクションを中断せず、接続受付とログの複製を続けます。再起動、リーダー交代、休止からの再開時には必ず復旧と権限の再確認を終えてから要求を通します。

[コミットとリーダー交代](../.ael/commit.k) ／ [起動・休眠・S3・復旧](../.ael/host.k)

## 5. どうやって完成と判断するか

[PostgreSQLとの比較手順](compatibility-checks.md)では、比較器の校正と製品での実測を区別します。

[実装を始める条件](preflight.md)から、各操作の合格手順と実装を待つ項目を確認できます。[実装前の検証範囲と境界例](verification-map.md)に、事前に固定する期待結果、実機と形式モデルの使い分け、製品で残る検証をまとめています。

| 証拠 | 判断できること |
| --- | --- |
| AEL | 要件、操作、失敗時の結果、検証先の対応関係と未検証箇所 |
| Lean・TLA+ | 値の上書き・削除と3値論理の法則、有限モデルでの同時操作・履歴回収・ポータルの寿命 |
| PostgreSQL実機との比較 | 指定したSQL・クライアント操作が同じ意味で動くか |
| Bloodの検証と実プロセスの試験 | 実装が仕様を満たすか。障害の再現、3台の分断・復帰、S3からの復元を含みます。 |

ローカルKVでは、TLA+で生成した操作をBloodで実行し、記録した順序をTLCで再検査します。復旧した全版は独立した全件コピーと照合します。SimDiskで障害を繰り返し、版検索の二分探索をLeanで検証します。PostgreSQL 3台での停止・昇格試験は履歴の判定器を検査します。M7ではBlood 3台で分断と再参加を含む[多数決の受け入れ手順](../.ael/quorum.k)が別途必要です。

[既定の実行ファイル](../main.blood)は分岐した子から見える値を1キーで確かめます。別の[KV試験用の実行ファイル](../kvcheck.blood)で実際の保存と復旧を検証します。[ローカルKV](local-kv.md)では、親ディレクトリの切り替え時も保存先を維持し、ハードリンクで共有されたWALを拒否します。復旧直後の再停止で確定した履歴が残ることも検査します。通常のビルドとテストにCargoは不要です。独立したRustの比較試験は専用環境に分けました。[検証手法と対象範囲](verification-tools.md)に、各試験で保証できることをまとめています。対象の実装がない試験や未実行の試験は未合格のまま残します。

**後続の範囲**には、自動マージ、スキーマ競合の解決、グラフ、ベクトルと全文の複合検索、型付きSDK、マネージド提供、単一DBの水平分割があります。PostgreSQLの物理ファイル、WALのバイナリ形式、C拡張の互換性もPhase 1では保証しません。

[Phase 1の合格条件と試験手順](../.ael/phase1.k) ／ [検証環境](../README.md)
