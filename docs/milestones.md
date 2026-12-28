# Phase 1 実装マイルストーン

M5 covers direct SQL execution. In M6, a local administrator can edit branches independently through `psql`, compare them through the CLI and read them again after restart. M8 requires all [Phase 1 acceptance flows](../.ael/phase1.k).

上から順に、最初の未完了項目が次の着手点です。各項目は、その段階のBlood実装で完了条件を再現できた時点でチェックし、確認手順と結果へのリンクを添えます。パッケージ名は主な実装先を示します。後の段階で必要な機能は順次追加します。

## 永続化とブランチ

- [x] **M1　Bloodワークスペースと実行環境**

  ルートの実行パッケージと `pkg/*` をまとめ、`types` に共通のIDと版を置きます。時計・乱数・スケジューラ・I/Oを[実環境とシミュレーションで差し替える境界](../.ael/simulation.k)を作ります。

  **完了条件**　Nixからワークスペース全体を検査・テストでき、リリース出力が[既存の12ケース](../formal/vectors/visibility.tsv)と一致する。パッケージ分割後も検証内容と実行件数が保たれ、同じ入力と障害順序で同じ結果を再現できる。

  **確認結果**　`nix develop -c tools/verify blood` でVM 5件・ネイティブ4件・全256バイト値とリリース出力を確認しました。[実行環境の試験](../runtime_tests.blood)では実ファイルとループバックTCPで1バイトを転送し、VMでは読み取りエラー、接続タイムアウト、復旧後の転送成功を記録して2回再現しました。乱数の記録が余る場合も検出しました。DBの障害復旧はM2以降で検証します。

  [検証ツール](../tools/evidence)は変更前後のテストをそれぞれのコードで実行して比較します。内部APIの旧版を残す必要はありません。テスト内の引数順などを変えてテスト宣言のハッシュが変わる場合は、検証内容の変更として別途レビューします。PostgreSQLは最新安定版とのアプリケーション互換を目指し、当面は18を基準にします。Zerolith DB独自のAPIと保存形式は正式リリースまで原則として後方互換性を保証しません。

- [x] **M2　ローカルで永続化できるバージョン付きKV**

  `storage` で版付きの点・範囲読み取り、`wal` でログの記録と同期、`commit` でDB単位の順序付け・一括公開・復旧を実装します。

  **完了条件**　複数キーの更新を[同期・公開・応答の前後](recovery-order.md)で中断しても、成功応答済みの更新が残り、部分更新が見えない。繰り返し復旧しても結果が変わらず、確定範囲の破損は検出できる。

  **確認結果**　`nix develop -c tools/verify kv` で、実プロセスの強制終了14回、未確定末尾の切断217通り、確定位置の保存後の欠損651通りを確認しました。[操作手順と復旧の保証範囲](local-kv.md)に読み取り例と障害条件を記載しています。

- [x] **M3　ブランチ対応KV**

  `branches` で分岐時点・名前付きスナップショット・差分・履歴の保護を管理します。親の不変ファイルと確定済みのWALを共有し、子の変更分だけを保存します。

  **完了条件**　全件コピーや外部転送を待たずに分岐できる。下の例で[全件コピーを使った参照モデル](branch-oracle.md)と読み取り・差分が一致し、再起動後も維持される。

  **確認結果**　`nix develop -c tools/verify branches` で[14段階の操作](branch-kv.md)を全コピーと照合しました。強制終了4回、親ファイルの再利用、不要な更新の回収、必須ファイル破損時の起動拒否を確認しました。

### M3で実際に試すこと

1. `main` に `1=base` と `2=keep` を確定し、不変ファイルへの書き出し前に `trial` を分岐する。
2. `main` で `1=parent` に更新する。`trial` ではキー1を削除し、`2=child` に更新する。
3. `trial` のスナップショットを保存し、孫の `leaf` を作る。`trial` を削除し、保存した時点から別のブランチを復元する。
4. 履歴保持期間を過ぎてからファイルの再編と回収を行い、プロセスを強制終了する。再起動後、点読み取りと範囲走査の両方で以下を確認する。

| ブランチ | キー1 | キー2 |
|---|---|---|
| `main` | `parent` | `keep` |
| `leaf` と復元先 | 存在しない | `child` |

## SQLとアプリケーション接続

- [x] **M4　トランザクション対応KV**

  `transactions` に文ごとの読み取り時点、未確定の変更、ロック、SAVEPOINTを実装します。

  **完了条件**　[並行操作](transaction-schedules.md)で、他の取引の未確定変更が見えず、自分の変更は読める。READ COMMITTEDでは次の文で他の取引の確定を観測でき、SAVEPOINTまでの巻き戻しと全体の中止を区別できる。

  **確認結果**　`nix develop -c blood test --engine native -k transactions -k locks` で[取引の可視性](../pkg/transactions/transactions_tests.blood)、[実ファイル再起動と待機解除](../pkg/transactions/recovery_tests.blood)、[行・表の競合80組](../pkg/locks/modes_tests.blood)、[待機順と取消・循環](../pkg/transactions/conflict_tests.blood)、[確定中断と2度の復旧](../pkg/transactions/commit_tests.blood)を含む53件を確認しました。[KVでの実行範囲](transaction-schedules.md#bloodのkvで確認する範囲)とSQL接続の合格判定を分けています。

- [x] **M5　エンジンにSQLを直接渡して実行**

  `parser`、`catalog`、[planner](../pkg/executor/planner.blood)、`executor` をつなぎ、テーブル・索引の作成、行の読み書き、列追加を扱います。

  **完了条件**　[最初のデモ](phase-1.md)のSQLを実行し、親子で行と列を独立して変更できる。全件走査と索引経由で結果が一致し、DDLのロールバックを含めて[PostgreSQL 18の観測結果](postgres-compatibility.md)と照合できる。

  **確認結果**　`nix develop -c blood test --engine native -k executor` で53件を確認しました。[実ファイルでの直接実行](../pkg/executor/direct_tests.blood)では、PostgreSQL 18.7と同じ73件のQueryを送り、うち29件で全件走査と索引走査の両方を照合しました。[復元試験](../pkg/executor/retention_tests.blood)では、祖先の削除と履歴回収を経て2回開き直し、列、行、索引を確認しました。[検証範囲と残る制約](verification-map.md#m5-の分岐と-ddl)も参照してください。

- [ ] **M6　ローカルで使えるSQLサーバーと管理CLI**

  `session`、`pgwire`、`control`、`cli`、`host` をつなぎます。

  **完了条件**　クリーンなLinux環境で `zerolith start` から起動し、`psql` で初期データを投入できる。CLIと管理APIから分岐・差分確認ができ、作業ブランチ限定の資格情報では `main` に接続できない。再起動後も親子の行・列・索引がそれぞれ正しい。[顧客ごとの分離](../.ael/branch_scope.k)を同名の作業先、失効後の接続、保護変更と移出入で確認する。

  [Local process checks](verification-map.md#m6-のローカル接続) cover administrator login, initial data, waits, disconnects, branch creation, comparison and recovery of both branches. Branch-scoped credentials and portable export and import remain open.

## 障害対応とリリース

- [ ] **M7　S3、複製、運用機能**

  `host` と `storage` に非同期アーカイブと復元、`replication` と `commit` に3台構成での合意とリーダー交代を実装します。

  **完了条件**　[3構成の障害試験](../.ael/phase1.k)を実プロセスで行う。S3転送中も分岐でき、ディスク消失時は[外部復元可能と報告した位置](archive-gc.md)まで戻せる。[多数決](quorum.md)を失うと書き込みと最新読み取りが止まり、復帰後も成功済みの更新が残る。再起動・リーダー交代時と、任意の休止機能からの再開時に復旧と権限の再確認が完了するまで要求を通さない。

- [ ] **M8　PostgreSQL互換性とPhase 1の受け入れ**

  [9クライアントの指定操作](phase-1.md)、SQL・分離レベル・通信の互換性、[エージェントの権限・予算・変更審査](agent-work.md)、障害と復旧を組み合わせて検証します。

  **完了条件**　[Phase 1の `phase_one_acceptance`](../.ael/phase1.k) から参照される全手順を通し、対象リビジョン・入力・環境・結果・制限を記録する。参照モデルだけの成功、製品未実装、未実行の項目は未合格として扱う。

各段階で、動作を変える前に[検証対象と反例](preflight.md)を確認します。実行コマンドは[README](../README.md)を参照してください。
