# アーカイブの公開と旧世代の回収

**復元できる位置は、必要なファイルと連続した確定済み WAL を検証し、公開記録を切り替えたときだけ進みます。** 切り替え後も、子や読み取り中の処理が旧世代を参照する間は、その世代の WAL を含めて保持します。

[合格条件](../.ael/archive_gc.k)と[検査コード](../formal/archive_gc.py)は、[公開中断の試験](../.ael/records.k)と[容量の計算例](../.ael/workspaces.k)を組み合わせています。リポジトリ直下で `nix develop -c python3 -I formal/archive_gc.py` を実行します。

## 障害の直後に何が戻るか

| 障害時の公開記録 | チェックポイント | 再生する WAL | 復元位置と行 |
| --- | --- | --- | --- |
| 旧世代 G | 位置 1 に `(1, old)` | 2 で `(2, keep)` を追加 | 2 で `(1, old), (2, keep)` |
| 新世代 A または B | 位置 2 の 2 行 | 3 でキー 1 を `new` に更新、4 でキー 2 を削除 | 4 で `(1, new)` |
| 公開済み世代の必須データが欠落・破損 | — | — | 復元を拒否。旧世代が残っていても自動で戻さない |

ローカルでは位置 5 の追加も確定済みです。位置 5 は外部復元に含めません。外部で未保護の WAL は G の公開中は 3〜5、切り替え後は 5 です。通常の再起動については[ローカル復旧](recovery-order.md)で扱います。

- 共有 run はすでに存在します。A のマニフェスト、ディレクトリ、カタログ、専有 run、WAL 2 件の計 6 個について、アップロード済みの組み合わせを全 64 通り調べます。同じ内容の再送を含め、公開前後でキャッシュなしの復元結果を比較します。
- G を入力に作った A と B の両方が完成した状態から、どちらが先に公開される順も試します。応答を失って再試行しても、もう一方が遅れて完了しても、最初に公開された世代が残ります。
- G の 5 個、A の 7 個の依存対象をそれぞれ一つずつ欠落または破損させます。書きかけのマニフェストも破損に含めます。WAL は先頭・末尾の欠落、重複、逆順、公開位置の超過、未確定を試します。参照先を確定できない場合は GC も削除を中止します。
- アップロード内容とは別に保持したチェックポイントの位置と依存先、各確定記録を照合します。位置 2 までのチェックポイントを位置 3 までと申告して WAL 4 だけを適用すると、キー 1 が `old` のまま復元されてしまいます。この申告や、同じ世代名でディレクトリ・カタログ・run・WAL を差し替えた場合は、最終行が偶然一致しても公開・復元・GC を止めます。

## Publishing across checkpoints

A copy restored at position 2 writes 99 at positions 3 and 4 and checkpoints at 5. If the original database has already published 30 at position 3, even the latest publication token cannot authorize the copy to replace it. A restore still returns 30. The [disk tests](../pkg/host/archive_tests.blood) and [publication model](../formal/ArchiveLineage.tla) cover this case.

Local publication requires a writable source and a dedicated destination. Before replacing `selected-v2`, the publisher syncs a 172-byte `ZAL3` receipt in `log2-<generation>/lineage.v3` on the source. It records both verified tokens, the manifest digest and the published WAL extent and digest. If the process stops on either side of the switch, a retry can compare both tokens with the actual selector. A checkpoint verifies the receipt and writes it into the next log before switching `current.v3`. Collection removes the old receipt with its log.

Suppose publication stops after preparing 3 against 2. Copy the source to A and B. A checkpoints and prepares 4, then B publishes 3 first. The store rejects A's stale ETag. A can retry with the latest token once it verifies that its history includes 3. The [S3 test](../formal/s3_restore.py) repeats interrupted preparations through 6 with competing publications at 3 and 4.

When a new preparation displaces an unresolved one, the publisher writes and reads back an immutable `ZLP2` object containing the old base and candidate tokens and the SHA-256 digest of any previous link. A 204-byte `ZAL4` receipt stores the newest link digest. A retry in a later generation follows these links from newest to oldest only if neither local token proves ancestry. Missing or damaged evidence required for the update stops publication. Confirming the latest candidate releases the local reference. Other copies may still need the remote objects, so the publisher leaves them in place. Restore needs only the selected dependencies.

Two histories can diverge at position 3, writing 30 and 99, then both write 40 at 4 and checkpoint at 5 after the retention window. Even with identical remaining rows and timestamps, the second writer cannot reconfirm 5 or advance to 6 after the first publishes 3 and 5.

Every `ZJM3` manifest includes 32 bytes of history, initially all zero. Each checkpoint hashes the previous sealed manifest, the committed WAL prefix (including an empty prefix) and each ordered new block separately with SHA-256. It hashes the concatenated digests again. The publication token covers the entire manifest, preserving the distinction after WAL collection. This digest cannot recover discarded updates or authenticate a writer with unrestricted access to the files.

An exact retry can reconstruct a missing local receipt. Restore writes one for the selected position. If collection has removed the old logs and ancestry cannot be proven, publication fails. Recovery refuses older manifest formats.

## ディスク消失後に公開位置で止める検査

[Blood の復元試験](../formal/archive_restore.py)は、実際のチェックポイントと WAL を退避してから元のディレクトリを削除します。位置 10 でチェックポイントを作り、11 でブランチ 9 を更新、12 でスナップショット 5 を解放し、13 で同じ値をもう一度書きます。位置 13 までの完全な WAL が外部にあっても、公開位置に応じて次の結果を要求します。

| 公開位置 | スナップショット 5 の解放 | その後の書き込み位置 |
| --- | --- | --- |
| 11 | 成功して位置 12 に進む | 13 |
| 12 | 解放済みのため拒否し、位置 12 を保つ | 13 |

11 と 12 は全ブランチの行と差分が同じなので、解放の結果を調べると古い版に戻ったことが分かります。通常のローカル復旧では `head` は保証済みの下限です。12 の `head` と 13 までの完全な WAL を渡すと 13 まで復旧します。外部復元では、[host.restore](../pkg/host/restore.blood) が 13 までの WAL を受け取り、選択した位置までのバイト列だけを隔離先に書きます。

[順序モデル](../formal/ArchiveRestore.tla)から各位置で中断なし、先頭の WAL 再生中、再生後の同期直後の 3 通りを生成します。中断時には別プロセスの同時オープンが失敗することを確かめてから復旧プロセスを強制終了します。各経路で 2 回開き直し、行と差分、上表の結果を照合します。位置 12 で必須 run または末尾の WAL が欠落・破損した場合は、入力を変えずに復旧を拒否します。

選択済みの公開記録には、世代、DB 全体の位置、WAL の終端、マニフェスト・head・WAL の公開範囲・各 run のキーと SHA-256 を渡します。移行前のBloodの復元処理はテナントと DB の ID、世代、依存先、head の終端を照合します。空の専用ディレクトリを排他ロックし、`.restore` で再生して DB 全体の位置が一致した後に `db` へ改名し、親ディレクトリを同期して位置を返します。強制終了の前後で `db` が存在しないことを確認し、新しい空のディレクトリで再試行します。

Run `nix develop -c tools/verify branches` for these cases. The local restore fixture supplies the selected publication and objects.

## Conditional publication on S3

The same command runs an [anonymous loopback test](../formal/s3_restore.py). It first verifies that the pinned `rclone serve s3` rejects duplicate creation and replacement with a stale ETag with HTTP 412.

The publisher locks a quiescent database and stores its manifest, head, committed WAL prefix and runs under database-specific keys derived from SHA-256 digests. It never overwrites an existing immutable object. It reads every object back, verifies the bytes and replays the database in a private directory on the source. It then creates `selected-v2` with `If-None-Match: *` or replaces it with `If-Match` using the ETag from the selector read. Retrying the same publication resolves an uncertain outcome after a lost reply.

Stopping just before the switch from 11 to 12 leaves 11 restorable. Losing the reply after the switch leaves 12 selected. A delayed writer with a divergent history through 13 cannot overwrite it even with the latest token. After deleting the sources, the test restores 12 into two empty directories and checks the installed bytes and reopened state. Removing the required WAL prevents restore.

## Running the single_s3 SQL server

Use a trusted, anonymous S3 service on 127.0.0.1 with an existing bucket.
This example assumes the [local SCRAM setup](../README.md#run-the-local-server-checks)
and a service on port 9000 that enforces conditional PUTs. The default profile
is still `local`. Each profile requires its own private data directory.

```sh
zerolith start --profile single_s3 --data-dir writer --s3-port 9000 --bucket zdb
```

Save the 32-digit hexadecimal database ID printed to stderr outside the
writer disk. The server uses `database-v2/<id>/` in the bucket. Restart a
surviving writer with the same arguments, including during an S3 outage.
SQL commits wait for the local WAL sync. A worker uploads one pinned image
at a time and retries from the latest local cut on failure. Budget local
space for the live store, a pinned copy and verification replay.

### Check the durability of a surviving writer

Run as the operator with access to the private data directory. Match the
profile and endpoint of the writer. The server may be running or stopped.

```sh
zerolith status --data-dir local-data
zerolith status --profile single_s3 --data-dir writer --s3-port 9000 --bucket zdb
```

`committed` is the database position replayed through the local durable head.
`wal_bytes` counts the current WAL file, including any `unconfirmed_bytes`
beyond that head. Normal recovery may advance through a valid surviving tail.
`run_bytes` counts the runs referenced by the current manifest. The command
leaves the writer and archive unchanged. It requires space in `/tmp` for
private local and external replay copies. A killed probe can leave its
`zerolith-status-*` directory there.

| Sample | Meaning |
| --- | --- |
| `selected=none external=none lag=none` | Local mode has no external coverage. |
| `committed=5` with `selected=3 external=3 lag=2` | The selected archive replayed through position 3 on this history. Two later positions depend on the writer disk. |
| `selected=3 external=unavailable lag=unknown` | Metadata was readable, but independent recovery or ancestry could not be verified. |
| `selected=unknown external=unavailable lag=unknown` | The selector was missing, invalid or unreachable. |

Exit 0 means a verified sample, including positive lag. Exit 1 means
unavailable coverage or a failed local inspection. Retry if a concurrent
commit, checkpoint or publication changed the sample. Exit 2 indicates
invalid arguments. The check reads all selected dependencies and rechecks
the selector. Keep the database ID separately for disaster recovery.

### Restore after disk loss

After losing the writer disk, fence the old writer before restoring. Use
the saved database ID as `DB_ID`. The first command returns
`selected POSITION TOKEN` from the published selector. This metadata lookup
can succeed even if a required object has disappeared. Supply that exact
`TOKEN` to restore into a new empty directory.

```sh
zerolith archive-status --database-id "$DB_ID" --s3-port 9000 --bucket zdb
# Set TOKEN to the selected token before continuing.
mkdir -m 700 recovered &&
  zerolith restore --database-id "$DB_ID" --token "$TOKEN" --data-dir recovered --s3-port 9000 --bucket zdb &&
  zerolith start --profile single_s3 --data-dir recovered --s3-port 9000 --bucket zdb
```

Only start the recovered server after `restore` reports `restored POSITION`.
A missing or changed selector, a missing dependency or a corrupt replay
prevents recovery. Use a fresh empty directory after an interrupted restore.
Later local commits can be lost. The selector reports the last publication.
Restore rechecks all referenced data. This loopback implementation does
not authenticate storage clients or provide distributed writer fencing.

Run `nix develop -c python3 -I formal/single_server.py result/bin/zerolith`
after `nix build` to exercise a disposable rclone service, the SQL server
and [bounded crash schedules](../formal/SingleServer.tla).

## 誰が解放すると回収できるか

子の分岐点から G へ、G からディレクトリを経て共有 run へと参照をたどります。子と読み取り中の処理のうちどちらを先に解放しても、もう一方が残る限り G と WAL 2 を保持します。両方の解放後には G 固有のデータを回収し、勝った世代の共有 run と WAL 3、4 を残します。削除候補の決定後に G を固定した場合も、削除直前に参照を確認し直します。

容量は別の小さな例で run だけを数えます。所有者 1 は共有 10 バイトと専有 3 バイト、所有者 2 は共有 10 バイトを参照します。物理容量は合計 13 バイトです。

| 状態 | 所有者 1 だけを外すと回収可能 | 所有者 2 だけを外すと回収可能 |
| --- | ---: | ---: |
| 読み取りなし | 3 バイト | 0 バイト |
| 専有 run を読み取り中 | 0 バイト | 0 バイト |
| 読み取り終了後 | 3 バイト | 0 バイト |

読み取り中に所有者 1 を外した場合、読み取り終了時点ではまだ 13 バイトを占有します。GC が削除を終えると 10 バイトになります。

## 検査が誤りを見つけられる条件

同じ検査に一つずつ誤りを入れ、想定した操作で不一致になることを確認します。

| 入れた誤り | 最初に失敗する操作 |
| --- | --- |
| マニフェストだけで公開を許す | A のマニフェストだけを転送すると G が A に切り替わる |
| WAL の末尾だけを確認する | 位置 2 の直後に 4 しかなくても公開できる |
| マニフェストの申告した位置を信用する | 位置 3 の更新を飛ばしても公開できる |
| 参照先の識別子を照合しない | A のディレクトリを G のものに差し替えても公開できる |
| 入力世代を再確認しない | A の公開後に B が上書きする |
| GC が削除直前の参照を無視する | 削除候補の決定後に固定した G を消す |

モデルは公開記録の原子的な切り替え、破損の検出、各 WAL の確定情報を前提にします。カタログは参照の有無だけを検査します。実際の S3 通信、確定情報の取得、バイト列の検証、容量制限、並行処理での排他、索引や管理操作を含む Blood の復元は別の試験に残ります。
