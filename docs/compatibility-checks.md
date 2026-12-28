# PostgreSQLとの比較手順

`nix develop -c tools/verify compat` は一時ディレクトリに独立したPostgreSQL 18.7を2台起動します。通常のCIにも含めます。どちらも外部ネットワークを待ち受けません。ロールを作成するケースがあるためクラスタを分けます。この実行は比較器の校正で、製品のSQL互換性は未判定です。

## M3の実装で確認できること

[ローカルKVの実プロセスとPostgreSQL](../formal/postgres/branch_rows.py)に14段階の操作を行い、毎回開き直した全ブランチのキーと値をバイト単位で比較します。PostgreSQL側では分岐と保存のたびに別表へ全件コピーします。確認できるのは論理行の一致です。SQLの解釈と通信はM6のサーバーで別に検査します。[障害時の繰り返し検証](native-probe.md)は `tools/verify branches` で実行します。

## 比較するもの

- [既存の5ファイル](../formal/postgres/queries.py)を各ファイル1接続で順に再生します。761メッセージそれぞれについて、基準側が保存済みの応答と一致することを先に確認します。もう一方の応答を、列型・型修飾子、SQL NULL、タグ、SQLSTATE、診断、取引状態を含めて比較します。重複行を片側だけに入れて検出を確認します。
- [本家の回帰15本と並行実行4本](../formal/postgres/upstream.py)を pg_regress と pg_isolation_regress で実行します。基準側は本家の期待値、比較側は同じ入力で得た実測出力と照合します。テスト用拡張に依存しない範囲を選び、通常の初期データは本家 test_setup.sql の該当区間を使います。
- 両方で、拡張問い合わせ5件、ポータル18件、COPYなど7件、[5種類のORM](orm-reference.md)の移行・整合性・再接続を検査します。基準専用のSQLログ照合は従来どおり `tools/postgres` が実行します。
- Nixで固定したPsycopgの test_transaction.py は84件を実行します。上流が適用対象外とするパイプライン1件は名前と理由を別に記録します。Django本家のAtomicTests 21件と、Flatpagesアプリのビュー11件も実行します。追加のスキップ、失敗、件数変化はレビューが必要です。

## 結果の見方

[比較器](../formal/postgres/compat.py)は `target/evidence/compat.json` にリビジョン、実行モード、個別の判定、差分とスイート別の結果を出します。失敗で中断した後続の検査は未実行です。入力を再現するときは対象ファイルの先頭からその行までを同じ接続で実行します。校正と候補試験の結果は実行ごとに置き換わります。CIでは実行ごとに保存します。

候補試験は `nix develop -c tools/verify compat /絶対パス/起動プログラム` で実行します。プログラムは唯一の引数で渡された空の一時ディレクトリ内に新規DBとUnixソケット `.s.PGSQL.5432` を用意し、フォアグラウンドで動作してSIGTERMで終了します。postgresユーザー・同名DB、UTF-8、Cロケール、UTC、ISO YMD、IntervalStyle postgres、ローカル信頼接続を使用します。ロールとDBを作成するため、既存のDBに転送しないでください。実行時に起動プログラムのハッシュを記録します。任意のプログラムを渡せるため、この試験単独ではPhase 1の製品合格にしません。

既知の差分は[承認リスト](../formal/postgres/known.json)で管理します。承認されたケースIDに限り、基準・候補の順に並べた応答ペアの `digest` が一致した場合に `known` と判定します。新規差分・差分内容の変化・ケース消失で失敗します。解消時は `improved` と記録し、例外を削除してから合格させます。実行中に基準も承認リストも更新しません。

## 形式仕様と実行結果の照合

[式の比較](../formal/postgres/expressions_probe.py)では、型の組み合わせから代入を除いた4,420件と境界例4件の応答を照合します。関数 `compare_components` はSQLを受け取り [observe](../formal/postgres/queries.py) と同じ形の応答を返す関数を2つ取ります。M5では片方をエンジンに接続できます。

さらにseed 1807で64個の述語を生成します。NULLと重複を含む7行で、TRUE・FALSE・UNKNOWNへの分割（TLP）、指定行を含む条件（PQS）、真の個数（NoREC）、SELECT・UPDATE・DELETEの対象行と最終状態（DQE）、部分式の定数化（CODDTest）、実行した全件走査と索引走査（DQP）を検査します。DQPの観測にはPostgreSQLの設定とJSON実行計画が必要です。[Leanの証明](../formal/Rewrite.lean)は有限リスト上の全域的な述語に対する分割と計数を扱います。評価順や副作用、実装コードの正当性は範囲外です。

[TxProbe](../formal/TxProbe.tla)から4分離レベル・1キー・2取引の160通りを生成します。[実行器](../formal/postgres/tx_probe.py)はSAVEPOINTの解放と巻き戻し、確定と中止、更新とロック読み取りを実行します。64通りでは観測接続が実際の待ち先を確認してから処理を進めます。各文で見える値を独立に再構成し、TLCの履歴と両サーバーの応答に照らします。未確定読み取り、再評価や巻き戻しの誤り、逆向きの待機を含む8履歴を拒否します。複数キーの競合やデッドロックは既存の[別の試験](transaction-schedules.md)で扱います。

失敗後は次のコマンドで個別に再現できます。候補があれば `compat` の直後に起動プログラムを指定します。再現だけの実行は通常の校正の代わりになりません。

```sh
nix develop -c tools/verify compat --replay expressions target/evidence/expressions-failure.json
nix develop -c tools/verify compat --replay tx target/evidence/tx-probe.json
```

生成した式はHypothesisで縮約します。再現を確認した `tree` と `pivot` は[固定回帰集](../formal/vectors/rewrite_regressions.jsonl)に追加し、次回以降は生成に先立って照合します。取引履歴は保存された分離レベルと手順を使い、TLCから期待値を作り直します。
