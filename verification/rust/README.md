# 独立した比較試験

製品はルートのBloodパッケージです。ここでは同じLeanの正解データを使い、Rustの参照関数と単一ログのモデルを独立に調べます。結果が保証する範囲はこのワークスペース内に限ります。

リポジトリのルートから専用環境に入ります。初回はRustupとKaniがツールチェーンを取得します。

```sh
nix develop .#rust-reference
cd verification/rust
tools/verify setup
tools/verify quick
tools/verify proofs
ZEROLITH_SEED=42 tools/verify simulation
tools/verify fuzz
tools/verify mutations
```

- quick はClippy、書式、Leanの12件、proptest、Loom、コミット試験を実行します。コミット試験は通常64シードで障害と応答喪失を再現し、Porcupineで単一キーの線形化可能性を確認します。
- proofs はVerusで可視性の事後条件、Kaniでバイト値の全組合せ、Miriで正解データの読み込みと照合を調べます。
- fuzz は4ブランチ分の操作をlibFuzzerとAddressSanitizerで1万件実行します。失敗した入力は `cargo +nightly-2026-12-20 fuzz run visibility <artifact-path>` で再実行できます。
- mutations は一時コピーで関数の戻り値を変え、試験が誤りを検出することを確認します。結果は `mutants.out/` に出ます。

専用のCIジョブではsetup後に `tools/verify all` を使います。
