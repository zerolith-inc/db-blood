# Elle によるトランザクション履歴の検査

`nix develop -c tools/elle` で [Elle 0.2.8](https://clojars.org/elle/versions/0.2.8)
の `elle.list-append/check` を実行します。初回の Nix 環境構築時に
[固定した JAR](../nix/elle.nix) を取得します。以後の検査はオフラインで動き、
DB サーバーや画面は不要です。

[固定履歴](../formal/elle/check.clj) は、初期状態が空のリスト x、y に
2 クライアントが一意の値を追記し、リスト全体を読む操作を扱います。
各トランザクションの呼び出しと完了を Jepsen 形式で記録します。

| 履歴 | Elle のモデル | 期待する判定 |
| --- | --- | --- |
| T0 が空の y を読み x に 1 を追記。並行する T1 が x の 1 を読み y に 2 を追記 | Serializable | T0 → T1 の順で成立 |
| 同じ操作で T1 も空の x を読む | Serializable | 読み書きの依存が循環するため G2-item |
| 同じ書き込みスキュー | Snapshot Isolation | 両者が開始時の空のリストを読めるため成立 |
| x への追記の応答を喪失（`:info`）。別のクライアントが y に追記し、その後両方の値を観測 | Read Committed | x の追記が確定した可能性と整合 |
| 同じ観測で x の追記が中止済み（`:fail`） | Read Committed | 中止された書き込みを読んだため G1a |

正常例は `:valid? true`、異常例は `:valid? false` と指定した異常の証拠を要求します。
判定不能、正常終了したトランザクションがない履歴、件数不足、実行エラーは失敗です。
期待と異なる判定では履歴と Elle の結果を標準エラーに出します。

[独立検査の契約](../.ael/simulation.k) のうち、ここで確認するのは合成履歴の判定です。
単一キーの実時間順序は既存の Porcupine が検査します。実レプリカでの Jepsen による
障害注入・復旧と履歴収集、Blood の SQL 分離レベルとの対応、管理操作の追跡は未検証です。
