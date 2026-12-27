# Apalache による状態不変条件の照合

`nix develop -c tools/apalache` で 4 モデルを検査します。
x86-64 Linux 用の [Nix 定義](../nix/apalache.nix) で Apalache 0.63.0 の配布物を
SHA-256 で固定し、同梱の Z3 で `Init` から `Next` を展開します。
境界は初期状態を 0 とした遷移回数です。

| モデル | TLC と共通の INVARIANT | 上限 | 必ず検出する反例と最短の遷移数 |
| --- | --- | ---: | --- |
| [Visibility](../formal/Visibility.tla) | DeleteHidesBase, PutShadowsBase | 4 | fork 後の削除で親の値が復活する（2） |
| [Retention](../formal/Retention.tla) | NoResurrection | 6 | 未公開のアップロードだけで WAL を切り詰める（2） |
| [Outcome](../formal/Outcome.tla) | Evidence | 6 | 行を反映せずにコミット記録を公開する（1） |
| [Extended](../formal/Extended.tla) | IdleIsClean | 6 | 書き込み後の Sync 失敗で未確定の値が残る（2） |

[検査スクリプト](../formal/apalache/check.py) は各モデルの一時コピーに型注釈だけを加えます。
`VARIABLES` の名前ごとに文字列を `Str`、真偽値を `Bool`、Outcome の行を `Int` とし、
`vars` は同じ宣言順のタプルとして扱います。変数や `.cfg` の不変条件が変わったら対応を確認してください。

各モデルで先に一箇所だけ壊したコピーを検査します。終了コード 12、違反した深さ、
ITF 形式の状態列の長さと終状態がそろった場合だけ、元のモデルの検査に進みます。
反例の状態列は標準出力に残します。元のモデルでは各不変条件から検証条件が生成され、
初期状態から上限まで検査が進んだことも確認します。起動失敗、型エラー、各実行の
120 秒超過、想定外の反例はいずれも失敗です。

ここで確認できる範囲は表の深さまでの状態不変条件です。他のモデル、`PROPERTY`、
公平性を含む時相的な性質の検査は引き続き [TLC](../formal/check.sh) が担います。
Blood 実装の挙動は別途検証が必要です。
