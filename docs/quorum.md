# 3 台の WAL とリーダー交代

**過半数で合意した履歴は、公開前や応答前にリーダーが停止しても残します。** `ha_s3` では、同じデータベースの全ブランチで履歴の順序を共有します。1 台だけが残った場合は書き込みの成功応答も最新状態の読み取りも止めます。S3 への転送完了や、同じ 1 台からの複数の応答は過半数に数えません。

[受け入れ条件 `replicated_quorum_cases`](../.ael/quorum.k) は、[コミットと復旧](../.ael/commit.k) のうち、永続化、合意、公開、成功応答と切替の順序を扱います。ここでの読み取りは新しく取得する最新のスナップショットです。取得済みのスナップショットや過去の時点を指定した読み取りは対象外です。

## 観測する履歴

空の表に旧リーダー 1 が A、B の順で別々のトランザクションを提案し、交代後に新リーダー 2 が C を追加します。各操作で別の行を挿入し、コミット順に識別子を比較します。A、B、C はデータベース全体の履歴上の操作です。ブランチ作成に置き換えた場合は、作成と親の履歴の保持を同じ 1 操作として確認します。

| 交代時の状態 | 引き継ぐ履歴と応答 |
| --- | --- |
| A は 1 台だけに同期済み | 成功を返せません。回復時の合意で A が採用される場合と、除かれる場合があります。 |
| A は 2 台が同じ世代で受理し同期済み。未公開 | 新リーダーは A を引き継ぎます。交代前の公開が間に合わなければ、その時点の読み取りは空でも構いません。 |
| A を公開し、成功応答が消失 | 交代後の最新読み取りは A を含みます。タイムアウトだけで SQL を再送すると処理が重複し得ます。 |
| A は確定。B は 1 台だけ。残る 2 台は A を採用して C を確定 | 履歴は A、C です。旧ノードの A、B を同じ長さだからと採用せず、B を取り除き C に追いつかせます。 |
| A、B ともに過半数で確定 | 交代後は A、B を順に復旧し、その後の C を含めて A、B、C とします。 |
| 切替の前後で全台を分断 | 新たな成功応答や最新読み取りを認めません。分断前に送信済みの応答が届くことはあります。 |

## 有限モデルでの決め方

[Quorum.tla](../formal/Quorum.tla) は固定の 3 台と 2 世代、1 回の交代を扱います。各台の `wal` は完全に同期した操作の列です。旧世代の A と B は最初から送信済みとし、各台で順に同期します。通信できる組は 3 台全部、いずれかの 2 台、または全台孤立の間で何度でも変えられます。分断後や交代後にも、遅延していた旧世代の要求が届き得ます。

1. 候補 2 は以後の旧世代の要求を拒否する約束を永続化します。もう 1 台も同じ約束を永続化し、2 台の受理済みログから引き継ぐ列を選びます。旧世代の提案者が 1 台だけなので、両者は必ず片方が他方の先頭部分になり、長い方を採用できます。**複数世代で分岐したログを長さだけで選ぶ規則には一般化できません。**
2. 各台は引き継いだ列を新世代の記録とともに再び永続化します。選挙に参加しなかった台の異なる末尾はこの時点で置き換えます。新リーダーは自身ともう 1 台でこの処理を終え、復旧した列を公開してから最新読み取りや C の処理を開始します。空の列でも新世代の確認が必要です。
3. 公開には、リーダー自身と別の 1 台が同じ先頭部分を同期済みであることを求めます。最新読み取りと成功応答のたびに、その世代に応じる過半数を改めて確認し、公開した列を使います。確認と応答の許可を 1 操作にまとめ、実際の到着はモデル化しません。

[検査設定](../formal/Quorum.cfg) の `PrefixSafety` と `Preserve` は、投票結果とは別に、ディスクの全 3 組から同じ先頭部分を持つ組を探します。未公開を含めて、2 台にある先頭部分の消失と交代時の取りこぼしを検出します。この比較が成立するのは上記の有限な履歴に限ります。実機で異なる世代のログを単純に数えて合意を判定することはできません。

2 台がそれぞれ A を持つとき、A、A を引き継いでも先頭の A は残ります。この重複を防ぐため、`ElectionSource` は選出時に採用した履歴が投票したどちらか 1 台の選出直前のログと一致し、以後変わらないことを検査します。`LegalHistories` は各台のログと公開済みの履歴を、空、A、A と B、C、A と C、A と B と C の 6 通りに限定して照合します。

`Fencing` は永続化した約束の撤回、旧世代からの追記、権限のない公開を検査します。`Responses` は応答を許可した時点の通信可能な組、世代、公開済みの履歴と応答内容を照合します。`Progress` は候補 2 が立候補済みで同じ相手と継続して通信でき、実行可能な交代・同期・公開の処理を放置し続けない場合に、最終的に C が公開され、その相手も C まで同期し、2 台で応答権限を持てることを検査します。別の 2 台で既に C を公開していた場合も追従が必要です。選挙開始や復旧時間の上限は保証しません。

## 反例の再現

リポジトリのルートから通常の検査を実行し、一時コピーに短い方の履歴を選ぶ誤りを入れます。後半の TLC は `Preserve` 違反で停止します。

```sh
nix develop -c bash <<'SH'
set -eu
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cp formal/Quorum.tla formal/Quorum.cfg "$work"
cd "$work"
tlc -workers 1 Quorum.tla
sed -i 's/Len(wal\[2\]) >= Len(wal\[i\])/Len(wal[2]) <= Len(wal[i])/' Quorum.tla
tlc -workers 1 Quorum.tla
SH
```

最短の反例では 2 が立候補し、1 と 3 が順に A を同期します。続いて 2 が 1 から票を得た時に、1 の A を捨てて自分の空の列を選ぶと、未公開の A が失われます。ほかに以下の誤りも個別に一時コピーで検出できます。

| 誤り | 検出する例 |
| --- | --- |
| 選出時に候補のログへ相手のログを連結 | 1 と 2 が A を 1 回ずつ同期すると、候補 2 が A、A を採用します。[`ElectionSource` の回帰試験](../formal/negative/rules.py)が公開前に拒否します。 |
| `OldSync` が世代の約束を無視 | 2 が立候補した直後に旧世代の A を受理します。 |
| `Serve` が過半数を再確認しない | 全台孤立後に 1 が空の履歴を最新として返します。 |
| 成功応答が公開位置の代わりにローカル WAL 末尾を使う | 1 は A、B を同期、2 は A だけを同期。A の公開直後に B まで成功扱いします。 |
| C 公開後に旧リーダー 1 の再参加を禁止 | 2 と 3 が C を公開した後、1 と 2 の通信だけが安定しても 1 は追いつかず、過半数が回復しません。 |
| `NewSync` を無効化 | 新リーダーと相手が通信できても C を公開できない実行が続きます。 |

The model above treats a stopped member as unreachable. The following tests combine [local WAL recovery](recovery-order.md) with one leadership change. They cover process restarts, durable writes and duplicate or delayed votes and replies.

## Votes and replies across restart

[Handoff](../formal/Handoff.tla) models message ordering during one election. Members 1 and 3 have synchronized A. Leader 1 has published A and sent success. Member 2 has an empty WAL. Object uploads are paused. The relay holds the success reply for A while another connection submits B.

1. After 1 syncs B, replay its vote and an old vote for A from 3. Neither can authorize success for B. In the schedules where 3 also syncs B, hold its vote. Isolate 1 before publication.
2. Restart 3 immediately after 2 and 3 promise the new epoch. Member 3 must refuse an append of B in the old epoch. Delivering its held vote to isolated leader 1 must allow neither a new success nor a fresh read. Drop the old success reply for A or deliver it to the original connection.
3. Recover on 2 and 3, read from 2, then sync and publish C. Switch communication to 1 and 2 and check the rejoining WAL on 1.

| Members that synced B | First fresh read on 2 before C | History on 1 after rejoin |
| --- | --- | --- |
| 1 | A | AC |
| 1 and 3 | AB | ABC |

In the first case neither voter in the new election has B. Other elections can adopt a minority entry if a voter carries it.

```sh
nix develop -c bash <<'SH'
set -euo pipefail
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cp formal/Handoff.{tla,cfg} "$work"
(cd "$work" && tlc -workers 1 Handoff) | tee "$work/Handoff.log"
python3 -I formal/negative/handoff.py "$work/Handoff.log"
SH
```

The [checker](../formal/negative/handoff.py) compares all 16 observations in each of the four schedules in order and saves the reference histories in `target/evidence/quorum-handoff.json`. The [mutation tests](../formal/negative/rules.py) inject nine faults separately, including retaining AB when the new leader has the equally long AC.

### Replaying the handoff in three Blood processes

```sh
nix develop -c tools/verify quorum
```

The [relay](../formal/quorum_process.py) launches three [WAL members](../quorumcheck.blood) on one host. Each process opens its own WAL directory. The relay forwards votes over pipes. During isolation it reports a disconnection or replays an earlier reply to a new probe. It drops the success reply already sent by 1 or delivers it over a local socket pair. When 3 promises the new epoch, the relay sends `SIGKILL`, checks the exit status and restarts 3 in the same directory.

The two choices for B (`one` or `two` copies) and A (`drop` or `deliver`) give four keys in `target/evidence/quorum-process.json`. The same `handoff.check` compares 16 ordered observations for each key. Only an explicit `unavailable` counts as a refusal. A timeout or unexpected exit fails the test. Leader 1 must leave B unpublished while isolated. After publishing C, leader 2 must refuse fresh reads alone and resume once 1 catches up.

### Probes and completed decisions

[PeerDecision](../formal/PeerDecision.tla) starts with A published and B synchronized on 1 and 3. For both publication and fresh reads, the model varies when 1 loses contact relative to the probe, the decision on 3 and delivery. It checks the delivered result against the reply saved at failover. Member 3 may join the new majority or lose contact with 1 in the original epoch. Another schedule loses the reply after 3 publishes B. Leader 1 republishes with 2, with or without a restart. The model covers one additional entry B. The process test repeats the loss with C after failover.

The [mutations](../formal/negative/rules.py) check six faults. `NoLateDecision` catches missing epoch and connectivity checks. `PublishedBeforeReply` catches a reply containing unpublished B. `NoRollback` catches losing the pending record at restart and reading A while publication is uncertain. `Recovered` catches returning A after republication.

Four process tests use separate WALs. In each case 2 and 3 publish ABC before the relay delivers the held packet to 1.

| Held packet from 3 | Publication of B on 1 | Fresh read on 1 |
| --- | --- | --- |
| Vote for the current probe | Refuse and keep A published | Refuse |
| Completed decision | Deliver AB | Deliver A |

The tests inspect the publication position on 3 before and after the decision and after restart. Member 3 refuses delayed old-epoch requests. Members 2 and 3 still return ABC and cannot reuse a completed read reply for the next request.

### Delayed requests and lost replies

Eight more schedules use separate WALs. On failure, `target/evidence/quorum-process-failure.json` records the failing schedule, available histories, process starts and restarts, pipe requests and replies. Each exchange has one ten-second deadline from the first write through the reply newline. A partial reply stays in the failure trace alongside the entire attempted request. The [negative controls](../formal/negative/quorum_failure.py) exercise duplicate votes, split replies, premature EOF, silence and stalled or resumed writes.

| Schedule | Required result |
| --- | --- |
| Stop 1 after it requests publication or a fresh read. Restart 1, publish ABC with 2 and deliver the old request to 3. | Member 3 refuses even in epoch 1 and keeps A published. Members 2 and 1 can read ABC. |
| Cut communication before the decision for either operation while 1 remains alive. | Member 3 refuses even while 1 waits. A new request can publish AB after reconnection. |
| Publish AB on 1 and 3 or AC on 2 and 3. Drop the reply from 3 or kill the leader before receipt. | Stop 3 and sync the remaining pair. Refuse fresh reads of A across restarts and failed retries. After republishing the same tail, return AB or AC and check it again after restart. |

Separate cases restart the target while the leader waits. Advancing only the promised epoch must prevent the decision. The relay also injects stale, mismatched and malformed replies. A bad probe or fresh read returns `unavailable`. A missing or invalid publication decision after dispatch returns `unknown`. An explicit refusal returns `unavailable`.

## Handoff on disk

The [replication package](../pkg/replication/quorum.blood) uses the same selection, synchronization and publication rules for direct access to a peer in one process and for votes from another process. Assign each member ID from 1 through 3 a fixed directory for its database. [commit.Journal](../pkg/commit/generation.blood) holds an exclusive lock and checks database and member identity before recovery. Each member processes one request at a time. A remote peer can change epochs while a message is in transit.

1. `promise` persists the epoch and candidate together. It refuses older epochs and a different candidate in the same epoch. A promise leaves the accepted epoch unchanged.
2. The candidate checks promises from itself and one other member. `recover` selects the log with the [newer accepted epoch](../formal/ReplicatedPrefix.lean). For equal epochs, one log must be a prefix of the other and the longer one wins. The candidate saves its selection first and keeps it on retry in that epoch. A returning member promises the new epoch before calling `follow`.
3. `propose` adds an unpublished entry on one member. In the same accepted epoch, `follow` appends missing entries. In an older epoch it replaces even an equal-length divergent history. Before recording the publication position, `publish` requires matching epochs and complete histories on two members. Each `fresh` checks both logs through the published position. A tentative proposal on one member still allows reading the previous publication.
4. The [disk format](../pkg/replication/disk.blood) stores ballot metadata in the first block of a generation and numbered events in subsequent blocks. `ZRP3` binds the database and member IDs. Earlier formats are rejected. Empty WAL records mark publication. The leader syncs one before requesting publication of a new tail and another after confirming the result. The peer syncs one at decision time. Events form one ordered stream of nonempty database journal payloads bounded by `commit.MAX_ENTRY_SIZE`. The implementation holds the history in memory and compares the full prefix on publication.

```sh
nix develop -c lean -DwarningAsError=true formal/ReplicatedPrefix.lean
nix develop -c blood test --engine native -k replication
```

The [handoff tests](../pkg/replication/handoff_tests.blood) reopen independent directories and check AC and ABC. TLC's `Complete` invariant and the Blood read after rejoin both detect retaining an old suffix of equal length. The [branch test](../pkg/replication/branch_tests.blood) records a parent write, a fork and a child write. It replays the published stream into another journal, opens it with `branches.Database` and compares parent and child values.

A [peer vote](../pkg/replication/peer.blood) carries the format, member and database IDs, promised epoch and candidate, accepted epoch, history, publication information and a challenge. Each publication or fresh read uses a new 16-byte random challenge. A matching challenge, epoch and history are necessary but the vote alone cannot authorize a reply. Each pipe handles one request at a time and reads through the newline across multiple reads. Long-term bandwidth and memory costs remain unmeasured.

Before dispatching a new publication decision the leader persists uncertainty. It blocks further proposals and fresh reads until it records the outcome. Recovery replays the same rule when only the first marker exists. The leader can sync the same tail to a stable peer, retry publication and record the result. Retrying does not duplicate the first marker. A newer promise requires a new election and publication before service resumes.

### Decision point on one host

The [decision protocol](../pkg/replication/peer.blood) places sibling WAL directories under a private parent directory. The leader derives a file name from the entire request, including the challenge, operation, destination, epoch and history. It holds an exclusive OS lock while waiting. After checking its promise, history and publication position, the peer checks that the leader still holds the lock. That check authorizes the decision only if the peer also removes the name. This consumes the request once. Exiting releases the lock. The relay can disconnect live processes by unlinking the name. A file left after a crash cannot authorize a decision.

For publication, the peer syncs the chosen position to its WAL before returning the decided history. The leader checks the database, challenge, member, epoch, operation and every entry. It records the same publication position before delivering the result. A completed reply can arrive after failover and cannot authorize another read.

This mechanism assumes trusted IPC on one host. An asynchronous request alone cannot tell the receiver whether the sender still waits or has stopped. Local directories share physical failure modes. Partitions across independent hosts, SQL visibility and responses, peer authentication, S3, physical disk faults, competing candidates and repeated elections require separate safety and progress checks.
