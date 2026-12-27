# SQLancer による PostgreSQL 18.7 の意味検査

`nix develop -c tools/sqlancer` で実行します。一般ユーザーで実行してください。
Nix が SQLancer 2.0.0 と JDBC、Unix ソケット用ライブラリをハッシュで固定します。
毎回 UTF-8、C ロケール、UTC のクラスタを作り、TCP を無効にします。
接続先の指定は受け付けません。Java 側も PostgreSQL の版、データディレクトリ、
Unix ソケット接続を確認してからテーブルを作ります。終了時にクラスタを削除します。

## 合格条件

SQLancer の PostgreSQL 用 NoREC は、生成した述語が `WHERE` で残す行数と、
同じ述語を各行で整数に変換して合計した値を照合します。例えば初期データでは
`SELECT c1 FROM t0 WHERE c1` の行数と `SELECT sum(c1::int) FROM t0` がともに 2 です。

- [入力と実行条件](../nix/SqlancerCheck.java) は整数、真偽値、テキストの 4 行で、
  NULL と重複値を含みます。seed 42、式の最大深さ 2、単一スレッドで 64 回試行します。
  SQLancer 2.0.0 が生成する DDL には PostgreSQL 18.7 が拒否する
  `UNLOGGED` のパーティションテーブルもあるため、スキーマと初期データは固定します。
- 32 回の照合完了を要求します。残り 32 回は SQLancer が除外した試行です。
  例として PostgreSQL が実行できない `FULL JOIN` の条件や不正な型変換があります。
  生成した SQL 全体と除外分を別々にハッシュ照合します。件数や対象が変わった場合、
  値の不一致、例外、タイムアウトの場合はいずれも失敗します。
- [independent_checks](../.ael/simulation.k) のうち、ここで確認するのは
  PostgreSQL 内の行数の整合性です。Blood との同一入力での差分検査、行の内容や型、
  SQLSTATE、トランザクション状態、最終書き込みの照合は別途必要です。

## 再現と調査

同じリビジョンで同じコマンドを実行します。実行ごとに表示される
`target/sqlancer/run.*/` に、SQLancer の実行途中までの入力 `postgres-cur.log`、
除外分 `skipped.sql`、診断 `sqlancer.log`、サーバー記録 `postgres.log` が残ります。
正常終了時には先頭の時刻を除いた `generated.sql` も残ります。
不一致は両方の SQL と行数を確認し、初期データと SQL を最小化して回帰例を保存します。
生成器や入力の変更時は、除外分も含めた差分を確認した上でハッシュを更新してください。
