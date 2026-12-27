# 5種類のORMが実際に発行するSQL

**同じ親子関係でも、親のIDを変更できるか、いつエラーになるかは、各マイグレーションが作った外部キーで変わります。** PostgreSQL 18.7で5種類のORMを動かし、作成した表の定義と、アプリから見える結果の両方を確認します。

[合格条件のAEL](../.ael/orm_reference.k) ／ [実行と照合](../formal/postgres/orm.py) ／ [Phase 1のクライアント一覧](phase-1.md)

## 外部キーの違い

各ORMが作成した表に、著者1と、その著者を参照する本10を用意します。別接続から著者のIDを1から2に変える場合と、著者を削除する場合を独立に試します。ORM自身による関連行の削除を避けるため、ここだけはデータベースに直接SQLを送ります。各試行は取り消します。

| 今回の移行で作られた外部キー | 親のIDを変更 | 親を削除 |
| --- | --- | --- |
| SQLAlchemy、Active Record、Drizzleの即時NO ACTION | UPDATEで `23503` | DELETEで `23503` |
| Djangoの遅延NO ACTION | UPDATEは1行成功 | DELETEは1行成功 |
| Prismaの更新時CASCADE・削除時RESTRICT | 子の参照も2に変わる | DELETEで `23001` |

Djangoの2例は続く `SET CONSTRAINTS ALL IMMEDIATE` で `23503` になります。Djangoで指定した `on_delete=models.CASCADE` を、生成されるデータベースの外部キーの削除動作と同一視すると、この違いを取りこぼします。表と参照列の組、検証済みか、遅延可能か、初期状態、更新と削除の動作は `pg_constraint` でも照合します。

## 共通の操作

1. 空のDBに著者表と本の表を作ります。著者名は一意、本は著者IDを参照し、メモにはNULLを許します。
2. 著者 `(1, ivy)` と本 `(10, 1, NULL)` を追加します。関連を読み込み、メモがNULLであることを確認します。
3. メモを `O'Brien 日本` に変えて確定します。引用符と日本語を含む文字列が正確に戻ることを確認します。
4. 新しいトランザクションでメモを `undo` に変更し、同じ接続で読み直します。別の著者IDで同じ名前を挿入し、ORM固有の例外とサーバーの `23505` の両方を確認します。
5. ROLLBACK後に接続を閉じ、新しい接続で元の著者と本を読みます。メモは `O'Brien 日本` に戻ります。子、親の順に削除し、独立した接続で両表の残りが0行であることを確認します。

## 何を固定したか

| バージョンと実行コード | 移行と読み取りの方法 | SQLとエラーの記録 |
| --- | --- | --- |
| [SQLAlchemy 2.0.54、Alembic 1.19.1](../formal/postgres/orm/sqlalchemy_case.py) | Alembic OperationsでDDL実行、制約の取得、joinedload | [40件](../formal/postgres/orm/sqlalchemy.jsonl) |
| [Django 5.2.19](../formal/postgres/orm/django_case.py) | Migration.apply、制約の取得、select_related | [29件](../formal/postgres/orm/django.jsonl) |
| [Active Record 7.2.3](../formal/postgres/orm/active_record.rb) | Migration、外部キー照会、eager_load | [49件](../formal/postgres/orm/active_record.jsonl) |
| [Drizzle 0.45.4](../formal/postgres/orm/drizzle_case.cjs) | [固定した移行SQL](../formal/postgres/orm/drizzle/0000_library.sql)をmigratorで適用、innerJoin | [27件](../formal/postgres/orm/drizzle.jsonl) |
| [Prisma 7.10.1](../formal/postgres/orm/prisma_case.cjs) | [モデル](../formal/postgres/orm/schema.prisma)からクライアントと差分DDLを生成、db executeで適用、includeで関連を取得 | [26件](../formal/postgres/orm/prisma.jsonl) |

PythonはPsycopg 3.3.6、Rubyはpg 1.6.2、Node.jsはpg 8.23.1です。環境は[Nix](../flake.nix)と[Node依存関係](../formal/postgres/orm/package-lock.json)で固定します。`nix develop -c tools/postgres` で5つのDBと一時ディレクトリを作り、終了時に削除します。

171件はクライアントの送信内容に対応するサーバーログの記録です。うち5件が意図した一意制約違反です。1件の送信に複数のDDLが含まれる場合があります。検証用の別接続で行う外部キー試験と残存行の確認は件数から除外します。

- PostgreSQLが記録した文、実行順、バインド値が記録された場合の内容、SQLSTATEを比較します。Djangoではクライアント側で値が展開される例があり、ほかのドライバーではSQLと値が分かれて記録される例があります。
- セッションIDは初出順に置き換えます。SQLAlchemyの制約照会で使う表OIDは、そのDBの `public.authors` のOIDと一致することを検査したうえで名前に置き換えます。これにより、別の表を調べる誤りも検出します。
- 各ORMの標準的な移行・読み書きの一例を固定しました。移行履歴管理の全機能、全ドライバー設定、通信上の全フィールド、Bloodやその分岐先での動作は、この実行だけでは判定できません。
