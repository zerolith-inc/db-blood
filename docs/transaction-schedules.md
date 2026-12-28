# トランザクション競合の再現手順

[既存の分離レベル・ロック行列](../formal/postgres/isolation.py)を補う、PostgreSQL 18.7 の固定スケジュール47本です。[AEL の合格条件](../.ael/contention.k)と[実行する SQL](../formal/postgres/contention.py)を対応させています。

## 読み方

- 各試験は独立したスキーマで、`accounts(id PRIMARY KEY, v)` の初期行は `(1,10), (2,20)` です。特記のない操作は READ COMMITTED で行い、表中の値は主に id=1 の v を示します。
- A・B・C は別接続です。B→A は B が A を待つことを示します。観測専用の接続から `pg_blocking_pids` で待ち先を確認してから次へ進みます。安全なスナップショットの待機には `pg_safe_snapshot_blocking_pids` を使います。経過時間だけで待機を判定しません。
- 全接続のトランザクション終了後、観測接続で主キー順に全行を照合します。明示的なブロック内で文が失敗した場合は、失敗状態、次の通常文の `25P02`、COMMIT の応答 `ROLLBACK`、待機状態への復帰も検査します。

## DROP INDEX と名前の再利用

| 試験名（`test_` を省略） | 操作と期待結果 |
| --- | --- |
| `primary_name_after_drop` | A が表 `t` を作成中に、B も主キー付きで同名の表を作成します。B→A を確認し、C が別表の索引 `t_pkey` を削除・確定した後も B→A が続きます。A がロールバックすると B は `t_pkey` を主キー名に使えます。重複挿入は同じ制約名で `23505` になり、行は 1 件です。 |
| `select_during_drop_index` | A が索引 `ix` を削除し、B の `SELECT * FROM ix` が A を待ちます。同名の表を確定すると 1 行、ロールバックすると `42809`、削除だけを確定すると `42P01`、別表の索引として再作成すると `42809` です。エラー位置はすべて 15 です。 |
| `drop_index_rechecks_owner` | A が `t` の索引 `ix` を削除し、同名の索引を `u` に作成します。B の `DROP INDEX ix` が `t` で A を待つ間に C が `u` を読みます。A の確定後、B は `u` で C を待ち、`pg_locks` に B の `t` のロックは残らず、C は `t` を読めます。C の確定で B の削除が成功し、C が再び `u` を読むと B の確定まで待ちます。確定後に `ix` が消えたことを確認します。 |

## 待ち行列と SAVEPOINT

| 試験名（`test_` を省略） | 操作と期待結果 |
| --- | --- |
| `queued_exclusive` | A が通常の SELECT を行い、B が ACCESS EXCLUSIVE、C が SELECT を要求。B→A、C→B の順に確認。A の終了後も C は B を待ち、B が 11 を確定した後に 11 を読みます。 |
| `disjoint_table_queue` | C と F が共有する表を D が要求し、別の表で D→F→E→D の循環が生じます。F が先に進んでも、最初の表では C は B を待ち、更新後の 11 を読みます。 |
| `linked_table_queues` | 上の F を A と同じ接続にして、最後に要求した D が最初に循環を検出するように `deadlock_timeout` を設定します。A が E より先に進むだけで循環が解け、C は B の後で 11 を読みます。検出者が違えば C が先に進む場合もあります。 |
| `queued_cancel` | 同じ順で B を取り消すと `57014`。A が読取ロックを持ったまま C は 10 を読みます。 |
| `upgrade_rollback` | A が ACCESS SHARE を取得し、SAVEPOINT 後に ACCESS EXCLUSIVE を追加。ROLLBACK TO で B の SELECT は通り、C の ACCESS EXCLUSIVE NOWAIT は `55P03` です。 |
| `row_upgrade_rollback` | A が FOR KEY SHARE を取得し、SAVEPOINT 後に FOR UPDATE を追加。ROLLBACK TO で B の非キー更新は 11 を確定できます。C の FOR UPDATE NOWAIT は A の終了まで `55P03` です。 |
| `released_write_queue` | A の更新と RELEASE の後、B→A と C→B を観測し、A の確定後も C→B を確認します。更新は 10→11→13→17 です。 |
| `rolled_back_release_queue` | B→A と C→B の後で A が外側まで戻すと、新規 NOWAIT は 10 を取得できます。既存の待ち順は変わらず、A の終了後に B が 10→12、C が 12→16 に更新します。 |
| `cancel_before_rewind`・`cancel_after_rewind` | B を取り消して C が A を待ち始めた後に A が外側まで戻すと、C は A の終了まで待ちます。A が先に戻してから B を取り消すと、C は直ちに 10→14 に更新します。 |
| `wait_across_release` | 内側のロック取得または更新の時点から待機し、RELEASE で待ち先が最上位に切り替わることを確認します。 |
| `release_ownership` | 外側・内側・RELEASE 後にロックだけの取得や更新を行う18通りで、待機対象の XID と外側への巻き戻し後の再開時点を照合します。 |
| `compatible_row_reader` | A の FOR KEY SHARE に対して B が FOR UPDATE を待っていても、C の FOR SHARE は NOWAIT、SKIP LOCKED、通常のいずれでも 10 を取得します。C が表の ACCESS SHARE を持ち D が ACCESS EXCLUSIVE を待つ場合も確認します。 |
| `first_conflicting_xid` | A と B が行1を SHARE で持ち、B は行2で C を待ちます。C が行1を要求すると待ち先は A だけです。B を取り消すと循環は起きず、先に A を終了すると B と C の一方だけが `40P01` を受けます。 |
| `row_xid_order` | 行1で共存できる A、B の6組と、片方以上に競合する C の要求を組み合わせた13通りを検査します。A が先に行1を取得する順に固定し、B が事前に行2をロックする場合も加えた計26通りで、C は競合する保持者のうち XID が先に割り当てられた側を待ちます。両方に競合すれば、その終了後にもう一方を待ちます。 |
| `row_xid_survives_rollback` | B が別の行をロックして SAVEPOINT まで戻すと、行を解放しても最上位 XID は残ります。表の ROW SHARE だけを取得して戻す場合は XID が割り当てられず、後続の待ち先が逆になります。 |
| `reversed_share_cycle` | B が行3をロックした後、行1を A、B の順に SHARE で取得します。B が行2で C を待つと、行1を更新する C は B を待ち、A が SHARE を保持したまま B、C の一方が `40P01` を受けます。B の中断時は C が改めて A を待ちます。 |
| `released_row_relock` | 内側の行ロックを RELEASE して外側で再取得する16組に、競合するロック要求を組み合わせた50通りと非キー更新15通りを検査します。弱い6組と同等4組では B が最上位 XID を待ち、外側の ROLLBACK TO 後も待つ間に C の新規 FOR UPDATE NOWAIT は通ります。強い6組では B が外側のサブトランザクションを待ち、ROLLBACK TO で再開します。 |
| `released_row_modes` | 行ロックの競合10組それぞれで、内側の RELEASE 後に待ち始めた B が外側の ROLLBACK TO を越えて A の最上位 XID を待つことを確認します。 |
| `long_tuple_queue` | 行1で C→F→B→A の順に待ち、C は行2を保持します。別表で A→E→D が成立し、D が行2を要求します。A が E より先に進んでも、行1は B、F、C の順で取得します。 |
| `row_holder_recheck` | 行1を SHARE で持つ A を B が待ち始めた後、C が SHARE を取得し、行2で B を待ちます。A の終了で B の待ち先が C に変わり、初めて循環が成立します。B・C の一方だけが `40P01` を受けます。 |
| `tuple_wait_chain` | A が内側の FOR UPDATE を RELEASE し、B→A、C→B となった後に外側まで戻します。D は行1を NOWAIT で取得し、行2で D→C→B→A を確認します。C を取り消すと D が行2を 20→24 に更新でき、B は A の終了を待ちます。 |
| `table_cycle_preserves_tuple_order` | 行1で C→B→A、別表で A→E→D が成立した後、D が C の行2を要求します。表では A が E より先に進み、行1では B が 11→12、C が 12→13 の順で更新します。 |
| `tuple_lock_cycle` | B が A の最上位 XID を待ち、C が B のタプルロックを待ちます。A が外側まで戻して C の行を要求すると、3者のうち1者だけが `40P01` を受けます。 |
| `replacement_cycle` | A が外側まで戻した行を C がロックし、B の行を待ちます。A の終了で B の待ち先が C になり、循環が成立します。どちらか一方だけが `40P01` を受け、他方の更新だけが残ります。 |
| `rolled_back_lock_read` | SERIALIZABLE の A、B が別々の行を FOR UPDATE で読んで ROLLBACK TO した後、相手が読んだ行を更新します。A の確定後に B の COMMIT が `40001` となり、最終値は 10 と 21 です。 |
| `prior_row_lock` | A が FOR UPDATE 後に SAVEPOINT を設け、11 への変更を取り消すと値は 10。B の更新は A の終了を待ち、10 から 11 に変えます。 |
| `nested_release` | A が内側の変更を RELEASE すると A は 11、C は 10 を読みます。B の更新が A の最上位トランザクション ID を待つことを `pg_locks` でも確認。外側の ROLLBACK TO 後、C の新しい FOR UPDATE NOWAIT は 10 を取得できますが、すでに待っていた B は A の終了を待ってから 10 を 11 に変えます。 |

最後の例では、変更が取り消された時点と、既存の待機者が再開する時点が異なります。内部のトランザクション ID は参照機の待ち先を特定するために使います。

## 更新と外部キー

| 試験名 | 操作と期待結果 |
| --- | --- |
| `committed_middle`・`aborted_middle` | A が +1、B が +2、C が +4。B→A、C→B を確認し、`RETURNING old.v,new.v` を照合。A は 10→11、B は 11→13。B の確定時は C が 13→17、取消時は 11→15 です。 |
| `replaced_candidate` | A がキー1を削除し、B の UPDATE が A を待っている間に A が同じキー・値を再挿入して確定します。B の更新件数は0です。SQL では同じ主キーの再利用と同じ行の更新を区別する必要があります。 |
| `locking_predicate` | B の `WHERE v=10 FOR UPDATE` は A が 11 を確定するまで待ち、条件を再評価して 0 行を返します。 |
| `conditional_upsert` | B の UPSERT は A の確定後に `WHERE accounts.v=10` が偽になり、戻り行は 0 件。C の FOR UPDATE NOWAIT は `55P03`、通常の更新は B の確定を待って 11→12 です。 |
| `fixed_snapshot_commit`・`fixed_snapshot_abort` | B が REPEATABLE READ で 10 を読んだ後、A が +1、B が +2。A が確定すると B は `40001` で最終値 11。A が取り消すと B が 10→12 を確定します。 |
| `child_commit`・`child_abort` | A が親 1 を参照する子を追加。C の非キー更新は 11 を確定できますが、B の親削除は A を待ちます。A が確定すると DELETE が `23503` で親子とも残り、取り消すと削除できて親 2 だけが残ります。 |
| `deferred_parent_commit`・`deferred_parent_abort` | A が親 1 を削除。B は親 2 を 99 に変更し、遅延外部キーで親 1 を参照する子を追加できます。B の COMMIT が A を待ち、A の確定時は `23503` で直ちに待機状態に戻り、親 2 は 20、子は 0 件。A の取消時は親 1 が残り、親 2 は 99、子は 1 件です。 |

## 直列化と中断

| 試験名 | 操作と期待結果 |
| --- | --- |
| `range_repeatable_read`・`range_serializable` | A・B がともに id 3〜9 の空きを確認し、それぞれ 3 と 4 を追加してから確定。REPEATABLE READ では両方残ります。SERIALIZABLE では一方の COMMIT が `40001`。失敗側は BEGIN からやり直すと既存の 1 行を読み、追加を見送ります。 |
| `safe_snapshot` | SERIALIZABLE の A が 11 に更新中、SERIALIZABLE READ ONLY DEFERRABLE の B の最初の SELECT が A を待ちます。この例では A の確定後も B は 10 を 2 回読み、終了後の新しい読み取りは 11 です。 |
| `cancel_releases_earlier_writes` | A が 1 行目を変更。B が 2 行目を 99 に変えてから 1 行目で待ち、C が 2 行目で B を待ちます。B を取り消すと `57014`。B の失敗状態を解消する前に C は 20→22 を確定でき、最終値は 11 と 22 です。 |
| `three_way_deadlock` | 3 行目に 30 を追加。各接続が担当行に +1、次の行に +2 を要求し、A→B→C→A の循環を確認。`40P01` は 1 接続だけ。中断される接続を固定せず、成功した 2 接続の加算だけを初期値に適用して全行と比較します。 |

[SavepointWaiters](../formal/SavepointWaiters.tla) は1行に対する RELEASE 後の既存の待機順と、新しい NOWAIT の取得を扱います。TLC で56状態を探索し、再試行と終了結果16通りの到達、順番の入れ替わり2通り・早期再開・取り消した値の公開の検出を確認します。取り消し時点の違いと2行の循環は PostgreSQL と Blood で別に検査します。

## 実行と検証範囲

リポジトリ直下で `nix develop -c tools/postgres` を実行します。専用 Unix ソケットの一時クラスタを作り、終了時に破棄します。同じ一時クラスタの環境でこの試験だけを起動するコマンドは `python3 -I formal/postgres/contention.py -v` です。`ZDB_REFERENCE_SOCKET` はそのクラスタのソケットディレクトリを指します。

この結果は参照機で指定順に実行した場合に限ります。SQL 経由の Blood との比較、任意の実行順での直列化可能性、待ち時間の上限や公平性は別途検証が必要です。

[待ち先の観測](https://www.postgresql.org/docs/18/functions-info.html) ／ [ロックの競合と寿命](https://www.postgresql.org/docs/18/explicit-locking.html) ／ [分離レベルと直列化](https://www.postgresql.org/docs/18/transaction-iso.html)

## BloodのKVで確認する範囲

`nix develop -c blood test --engine native -k transactions -k locks` で実行できます。[取引エンジン](../pkg/transactions/engine.blood)が1つのDBを所有し、呼び出し側は複数の取引IDを使って操作を交互に進めます。

- READ COMMITTED と READ UNCOMMITTED は文ごとに読み取り時点を固定します。読み取り中に2キーがまとめて更新され、24時間を過ぎて回収処理が走っても、同じ文では古い2件が見えます。次の文では両方とも新しくなります。
- REPEATABLE READ と SERIALIZABLE は最初の文で時点を固定します。SERIALIZABLE の書き手は確定時に、空の範囲も含めて読み取ったキーの更新を調べます。競合すると取引全体を取り消します。この判定は保守的で、PostgreSQL が許す直列化可能な履歴でも再試行が必要になる場合があります。
- 書き手はキーのロックを要求し、待機時は同じ引数で再開します。取得した時点の値で更新式を計算できます。SAVEPOINT 後の取消、同名の再利用、ロックと更新の取得元によって内側の RELEASE 後の待ち先が変わる18通り、待機の取消による先行書き込みの解放を検査します。
- 実ディスク上で、親の書き込み中に子を分岐して同じキーに別の値を確定します。終了時の未確定更新が再起動後に見えず、親子の確定済みの行だけが残ることを確認します。

[ロック管理の試験](../pkg/locks/manager_tests.blood)では、保持者の片方ずつを別の行で待たせ、循環が成立するかどうかで上記26通りの待ち先を識別します。再取得の50通りでは、ROLLBACK TO 後の再試行と新しい NOWAIT の結果を照合します。非キー更新15通りの SQL は PostgreSQL 側で検査します。

ロック管理単体では行4モードと表8モードを検査し、取引からの書き込みには行の UPDATE モードを使います。SQL のロック選択、待機後の述語評価、制約、タイムアウト、接続の応答は後続の検証対象です。
