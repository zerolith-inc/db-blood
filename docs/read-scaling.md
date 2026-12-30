# Parallel point reads with independent writers

This run covers [#197](https://github.com/zerolith-inc/db/issues/197), including the [socket experiment](read-sockets.md). It keeps the single change and the combined release separate. The workload, log checks and affinity differ from the historical Wave 9 run, so its absolute numbers are not a baseline here.

## Procedure

- Build with Blood 0.0.28 using `nix develop -c blood build --release -o target/zerolith`. The base is `f0082055`. The socket-only version is `0f91fa7e` on that base, including the singleton and terminal-event fixes. The combined tree uses admission `5806a656`, Prepared `b0e61233`, generation `56b29f36` and socket `0f91fa7e`. For the overlapping completion path, process Extended replies with finish_execute_read and keep them inline. Only completed plaintext Simple replies can enter the sender batch. The timing tree predates the separate buffered-write change in #212. The combined correctness runs also cover that change.
- Run local durable servers on the same shared i5-12400 with NVMe/ext4 and loopback TCP. Use CPU 0 or CPUs 0,2,4,6 for each server including its workers. Pin clients to 8–11. Use PostgreSQL 18.7 with fsync and synchronous_commit verified on. Start fresh servers per cell. Run one measured server at a time, alternating base → socket → combined → PG and the reverse for seven rounds after a warmup of eight queries per client. Exclude PG from the branch comparison because it lacks this branching model.
- Use `items(k int PRIMARY KEY,v int)` with k = 0…127 and v = 3 × k. Also create a protected east fork, adding 1,000 to every east value. Use one main group or split clients equally across main and east, with odd remainder on east. The single-client split control reads east only, with the independent writer on main when enabled. Each client repeatedly reads its own key in autocommit. Set k to client_id plus the group offset, zero on main and the main group size on east.
- Run pgbench 18.7 with `-n -M simple|prepared -c GROUP_SIZE -j THREADS -T 1 -l --random-seed=37` and the script below. Use up to four client threads on main alone or two per group. Substitute the offset and expected branch adjustment. Reject errors, missing or wrong values and any mismatch between transactions and logs. Reconcile both tables after each sample.
- In mixed cells start an independent autocommit pgbench client on main 250 ms before readers. Use `-n -c 1 -R 200 -T 2 -l --random-seed=37` with `UPDATE items SET v=v+1 WHERE k=99`. Check the change against all successful writer transactions. Report finishes whose log timestamps fall within the reader process window separately. This measures actual overlap under variable storage load. The target rate is not guaranteed.

```sql
\set k :client_id + 0
SELECT v FROM items WHERE k = :k \gset
\if :v != :k * 3 + 0
  \set bad 1 / 0
\endif
```

## Reading the tables

The first table for each branch layout shows median queries/s [minimum–maximum] · median run p95/p99 in µs. Sum group rates and pool individual transaction logs within each run for percentiles. The last column takes the median of the seven within-round throughput changes for each build against base.

The second table reports reactor / sum of other server threads as percentages of one core, then process RSS in MiB. Use the change in the first field of Linux per-thread schedstat divided by reader wall time, sampling by TID. Worker CPU includes the read pool, the sender where present, and background work including WAL. Concurrent startup can assign the sender or WAL worker different thread IDs, so the table avoids inferring roles from ID order. Read VmRSS at the end of each reader window. It includes retained allocator pages. PG backends are separate processes, so postmaster CPU and RSS are excluded. The final column reports median overlapping writer completions.

## Publication and DDL checks

With the journal detached and a cold cache, a bound Execute and a Simple lookup entered the pool together. Execute returned 10 before allowing the append of 20. The other reader retained 10 across publication and a new query saw 20. The probe uses the first admission test with the first client bound to `SELECT v FROM t WHERE id=$1` and queued for Execute(0) with parameter 1.

The engine keeps relation admission on its owner. A generation protects data lifetime but does not register a reader with the DDL queue. In a disposable build, granting a read with no read_relations call when no DDL was present at admission let a later ALTER TABLE pass both active readers. The Wave 9 assertion that this ALTER waits failed. Keep the owner's AccessShare registration and share the committed generation for worker lookup. A lock-free alternative would still need to register readers before a concurrent DDL grant.

In [the generation experiment](https://github.com/zerolith-inc/db/pull/215), the first pin after the 2,048-node merge copied 12,161 buffers on both revisions. The 8,193-write refresh after an 8,192-write generation copied three buffers on both. Cache-hit acquisition, reply retention and release for four sealed chunks went from four allocations and two copies to zero of each. First publication and final generation release still traverse chunk handles. A cache miss during local publication also clones the published run index once.

## Findings and limitations

The 48 cells contain 1,176 measured samples, 56,337,418 verified reads and 106,395 writer commits. Every mixed sample had at least 33 commits in the reader window. The measurement process stopped partway through the first four-core, eight-client cell. We discarded that incomplete cell and repeated all seven rounds from fresh stores, preserving the earlier 32 complete cells.

With eight clients on main, four cores and no writer, the base and combined medians were 107,950 and 124,374 queries/s for Simple and 24,646 and 35,136 for Prepared. The sender alone reached 122,498 and 24,930 respectively. Prepared reads used four execution threads, although the reactor still consumed 82% of a core. Parse, Bind, admission, Sync and Extended sends remain serial. The server is still well behind PostgreSQL in these cells.

At eight clients with a writer the combined Simple p99 rose from 174 to 221 µs against base even as the read rate rose. Prepared p99 fell from 484 to 424 µs. At 32 clients with a writer on main, combined Prepared p99 and RSS rose from 1,838 µs and 28.3 MiB to 1,893 µs and 35.4 MiB. On one core the eight-client mixed runs regressed in both protocols. The isolated sender has costs too. For example the one-core eight-client Simple median without a writer fell from 74,632 to 70,740 queries/s. Thread transfers compete with the reactor on one core.

The combined four-core to one-core ratios of medians without a writer on main were 1.75× Simple and 1.98× Prepared at eight clients, and 2.24× and 1.78× at 32. The eight-client Simple baseline here was 1.45×. The historical 3.5× goal remains open. Core counts ran in separate windows on a shared machine, so these ratios include host load changes. Compare builds within a cell. The writer targeted 200 updates/s but frequently achieved less. Do not infer a latency guarantee or a uniform speedup from these samples.

### Single branch

| Cores / clients / protocol / writer | Base | Socket only | Combined | PG 18.7 | Paired Δ vs base, socket / combined |
| --- | --- | --- | --- | --- | --- |
| 1 / 1 / simple / no | 28100 [23249–35002] · 37/152 | 29661 [22159–33600] · 38/157 | 31264 [9228–37983] · 36/155 | 30818 [9849–40697] · 34/143 | +3.8% / +5.7% |
| 1 / 1 / simple / yes | 33619 [17796–42390] · 36/70 | 37041 [27620–43015] · 32/78 | 34199 [5950–42457] · 35/76 | 34311 [20005–38934] · 42/96 | -1.4% / -1.2% |
| 1 / 1 / prepared / no | 26494 [21713–31086] · 52/95 | 28654 [12190–32341] · 45/88 | 25594 [18114–32494] · 52/100 | 54329 [40766–67436] · 21/30 | -7.8% / -4.3% |
| 1 / 1 / prepared / yes | 28637 [11753–33814] · 54/151 | 30717 [5186–32499] · 43/139 | 27459 [11582–33863] · 52/157 | 54568 [22816–63163] · 21/32 | +5.5% / +5.7% |
| 1 / 8 / simple / no | 74632 [72827–75699] · 178/226 | 70740 [70170–71685] · 175/212 | 71178 [53333–72313] · 173/210 | 55211 [39109–57374] · 188/256 | -5.5% / -5.1% |
| 1 / 8 / simple / yes | 71615 [57769–74786] · 154/349 | 74032 [64001–77456] · 148/319 | 57203 [51124–58920] · 245/402 | 54373 [39167–56418] · 218/301 | +2.3% / -21.5% |
| 1 / 8 / prepared / no | 12361 [4477–23906] · 1992/3886 | 14689 [5468–22730] · 1969/3836 | 17748 [2534–27195] · 884/2978 | 68227 [7851–89479] · 175/313 | +2.8% / +69.8% |
| 1 / 8 / prepared / yes | 21085 [6311–29768] · 460/1023 | 21634 [6327–30448] · 961/1991 | 10682 [5844–26562] · 1391/2147 | 52982 [48272–92062] · 277/525 | +0.2% / -23.9% |
| 1 / 32 / simple / no | 55147 [50437–75505] · 1064/2050 | 71224 [35641–80790] · 732/1198 | 66228 [56247–75231] · 838/1361 | 41501 [29356–47593] · 1278/1844 | +11.3% / +7.7% |
| 1 / 32 / simple / yes | 41522 [25753–65520] · 1364/2070 | 45420 [35827–67888] · 1276/1819 | 48358 [33220–68699] · 1145/1587 | 37069 [21963–51737] · 1430/2067 | +4.7% / +10.5% |
| 1 / 32 / prepared / no | 16560 [9855–22273] · 2595/3099 | 13921 [10204–20401] · 2616/3388 | 18992 [13436–23750] · 2886/3471 | 57393 [37385–66326] · 951/1884 | -5.0% / +20.6% |
| 1 / 32 / prepared / yes | 26017 [17664–26968] · 1505/1947 | 25236 [22530–26265] · 1652/2130 | 23277 [17115–24901] · 1845/2341 | 79534 [57822–82038] · 550/798 | -1.9% / -7.7% |
| 4 / 1 / simple / no | 38790 [34872–43681] · 34/49 | 38987 [32571–42685] · 34/51 | 41026 [37720–43385] · 31/41 | 45595 [40570–48241] · 26/34 | -1.9% / +5.9% |
| 4 / 1 / simple / yes | 47450 [41270–49516] · 25/41 | 49540 [43501–50623] · 23/33 | 48002 [42579–48959] · 25/35 | 46367 [32963–49093] · 29/39 | +5.4% / +0.2% |
| 4 / 1 / prepared / no | 28574 [17200–32932] · 51/91 | 25494 [17163–32439] · 54/127 | 21496 [8306–33849] · 60/269 | 39809 [14195–63214] · 25/102 | -1.5% / -3.8% |
| 4 / 1 / prepared / yes | 19665 [1251–30252] · 54/142 | 29879 [8947–34008] · 45/114 | 28223 [20539–34437] · 42/99 | 52798 [21371–64920] · 21/43 | +5.5% / +15.9% |
| 4 / 8 / simple / no | 107950 [104009–112733] · 134/164 | 122498 [111044–137241] · 89/168 | 124374 [107714–133034] · 90/170 | 211948 [196209–237740] · 63/81 | +16.9% / +14.8% |
| 4 / 8 / simple / yes | 72089 [57071–76221] · 151/174 | 68235 [62205–75327] · 151/194 | 111254 [59433–145089] · 105/221 | 170927 [114347–252911] · 74/104 | -0.3% / +55.8% |
| 4 / 8 / prepared / no | 24646 [23292–25830] · 469/619 | 24930 [21818–26337] · 470/596 | 35136 [31783–35866] · 382/459 | 287560 [262913–306609] · 41/55 | +0.2% / +38.9% |
| 4 / 8 / prepared / yes | 31796 [21656–32547] · 353/484 | 31062 [29174–33095] · 367/463 | 34149 [31802–35811] · 335/424 | 303558 [228786–376427] · 38/53 | +3.0% / +10.9% |
| 4 / 32 / simple / no | 118885 [94173–131856] · 428/614 | 148926 [121368–164010] · 317/369 | 148037 [110029–162450] · 333/376 | 179238 [146059–207743] · 287/406 | +25.2% / +28.1% |
| 4 / 32 / simple / yes | 48437 [29154–68818] · 867/1338 | 51933 [40694–70026] · 836/1529 | 122502 [22211–154677] · 504/1117 | 160544 [62455–179929] · 351/513 | +7.5% / +131.4% |
| 4 / 32 / prepared / no | 23982 [23591–24615] · 1536/1767 | 23459 [21674–24651] · 1592/2063 | 33797 [31035–36079] · 1364/1524 | 314506 [277685–330715] · 141/207 | -2.2% / +40.8% |
| 4 / 32 / prepared / yes | 25375 [22372–27124] · 1519/1838 | 23898 [21638–26468] · 1629/1968 | 28892 [27441–30314] · 1637/1893 | 322158 [227866–354840] · 147/203 | -0.9% / +14.0% |

| Cores / clients / protocol / writer | Base CPU · RSS | Socket CPU · RSS | Combined CPU · RSS | Overlapping commits, base / socket / combined / PG |
| --- | --- | --- | --- | --- |
| 1 / 1 / simple / no | 61.9/0.0 · 21.1 | 57.7/0.0 · 20.9 | 59.7/0.0 · 21.1 | — |
| 1 / 1 / simple / yes | 53.8/1.9 · 21.7 | 51.3/2.0 · 21.8 | 52.6/2.1 · 21.8 | 52 / 56 / 63 / 185 |
| 1 / 1 / prepared / no | 75.7/0.0 · 21.1 | 74.6/0.0 · 21.0 | 72.5/0.0 · 21.0 | — |
| 1 / 1 / prepared / yes | 65.8/4.1 · 22.2 | 65.6/4.0 · 22.2 | 67.0/3.9 · 22.4 | 107 / 117 / 183 / 185 |
| 1 / 8 / simple / no | 53.0/30.9 · 21.4 | 42.3/42.1 · 21.2 | 42.1/42.2 · 21.3 | — |
| 1 / 8 / simple / yes | 73.3/2.7 · 23.4 | 71.7/2.7 · 23.0 | 29.6/49.0 · 23.4 | 67 / 72 / 65 / 185 |
| 1 / 8 / prepared / no | 56.4/0.0 · 21.6 | 57.2/0.0 · 21.5 | 58.4/10.9 · 22.0 | — |
| 1 / 8 / prepared / yes | 70.1/2.0 · 23.8 | 61.4/3.5 · 23.8 | 50.8/17.7 · 27.2 | 67 / 70 / 181 / 185 |
| 1 / 32 / simple / no | 46.1/27.9 · 22.3 | 36.5/40.5 · 22.1 | 36.0/40.2 · 22.2 | — |
| 1 / 32 / simple / yes | 43.9/3.8 · 25.2 | 45.0/4.0 · 24.9 | 17.8/29.9 · 25.0 | 47 / 50 / 49 / 152 |
| 1 / 32 / prepared / no | 76.3/0.0 · 23.8 | 69.9/0.0 · 23.6 | 67.4/12.4 · 24.0 | — |
| 1 / 32 / prepared / yes | 50.6/1.7 · 26.9 | 48.8/1.9 · 27.8 | 37.2/11.5 · 29.7 | 52 / 51 / 54 / 139 |
| 4 / 1 / simple / no | 75.6/0.0 · 21.1 | 76.2/0.0 · 20.9 | 76.0/0.0 · 21.0 | — |
| 4 / 1 / simple / yes | 58.5/1.8 · 21.7 | 59.9/1.9 · 21.6 | 59.4/1.8 · 21.7 | 64 / 62 / 62 / 186 |
| 4 / 1 / prepared / no | 78.5/0.0 · 21.1 | 76.0/0.0 · 20.9 | 60.5/0.0 · 21.1 | — |
| 4 / 1 / prepared / yes | 49.7/1.9 · 21.8 | 59.3/1.9 · 21.7 | 64.3/1.8 · 21.7 | 48 / 47 / 48 / 186 |
| 4 / 8 / simple / no | 76.3/69.0 · 21.3 | 87.2/109.4 · 21.2 | 87.8/105.6 · 21.3 | — |
| 4 / 8 / simple / yes | 73.0/3.2 · 22.3 | 73.7/3.4 · 22.4 | 70.4/120.8 · 22.4 | 58 / 56 / 54 / 186 |
| 4 / 8 / prepared / no | 81.2/0.0 · 21.6 | 80.9/0.0 · 21.5 | 82.0/28.8 · 22.0 | — |
| 4 / 8 / prepared / yes | 72.6/1.9 · 23.4 | 72.9/1.8 · 22.7 | 70.1/29.6 · 27.6 | 58 / 59 / 58 / 185 |
| 4 / 32 / simple / no | 71.9/60.9 · 22.2 | 87.2/99.1 · 22.1 | 86.0/97.4 · 22.2 | — |
| 4 / 32 / simple / yes | 65.2/6.0 · 24.8 | 61.2/7.3 · 25.0 | 60.1/106.0 · 24.0 | 79 / 86 / 81 / 185 |
| 4 / 32 / prepared / no | 79.8/0.0 · 23.7 | 79.8/0.0 · 23.6 | 80.1/23.2 · 24.1 | — |
| 4 / 32 / prepared / yes | 64.7/3.0 · 28.3 | 68.6/3.8 · 27.5 | 57.2/25.0 · 35.4 | 79 / 88 / 75 / 185 |

### Two protected branches

| Cores / clients / protocol / writer | Base | Socket only | Combined | Paired Δ vs base, socket / combined |
| --- | --- | --- | --- | --- |
| 1 / 1 / simple / no | 29452 [20388–36117] · 42/125 | 32768 [22549–39544] · 37/90 | 36366 [11713–41344] · 35/85 |  +9.5% / +11.2% |
| 1 / 1 / simple / yes | 38202 [9893–47865] · 32/95 | 43682 [2309–48418] · 29/50 | 41022 [9704–46748] · 30/68 |  +1.2% / -1.9% |
| 1 / 1 / prepared / no | 28984 [22794–32004] · 49/99 | 29578 [16221–31188] · 47/104 | 29869 [17255–31513] · 46/103 |  -1.0% / -1.5% |
| 1 / 1 / prepared / yes | 34181 [28634–34934] · 38/55 | 34731 [24635–35563] · 36/59 | 35473 [27854–36479] · 33/51 |  +2.8% / +6.3% |
| 1 / 8 / simple / no | 59942 [43881–64624] · 189/299 | 61637 [40558–64971] · 181/291 | 61702 [38756–65618] · 210/267 |  -0.6% / +2.9% |
| 1 / 8 / simple / yes | 60630 [9911–75027] · 172/388 | 53438 [16260–74203] · 207/707 | 46368 [14926–63686] · 307/1255 |  -1.1% / -23.5% |
| 1 / 8 / prepared / no | 23653 [16370–24405] · 481/578 | 23886 [20611–24452] · 471/569 | 21437 [19291–25081] · 560/677 |  +1.0% / -9.2% |
| 1 / 8 / prepared / yes | 27788 [27054–28929] · 380/617 | 26639 [21745–28036] · 425/657 | 26245 [25941–27366] · 433/660 |  -3.5% / -5.4% |
| 1 / 32 / simple / no | 46679 [35083–58915] · 930/1144 | 44984 [39478–60181] · 973/1140 | 49855 [32895–62954] · 994/1459 |  +8.4% / +6.9% |
| 1 / 32 / simple / yes | 47444 [40109–63795] · 1000/1240 | 42526 [36830–61707] · 1062/1317 | 38188 [35253–57869] · 1297/1895 |  -10.4% / -16.0% |
| 1 / 32 / prepared / no | 21230 [14432–22764] · 1900/2301 | 21825 [17683–22420] · 1765/2212 | 21498 [19870–22831] · 2035/2432 |  +0.2% / -1.1% |
| 1 / 32 / prepared / yes | 23559 [21127–24154] · 1708/1803 | 22777 [20109–24247] · 1923/2174 | 18711 [14501–21851] · 2497/2799 |  -4.8% / -20.1% |
| 4 / 1 / simple / no | 35909 [29075–40019] · 36/66 | 36736 [28247–39165] · 36/47 | 34498 [31493–41720] · 38/55 |  -0.1% / +10.0% |
| 4 / 1 / simple / yes | 29972 [23043–46716] · 44/118 | 33208 [26642–45016] · 40/111 | 32194 [25837–47686] · 38/103 |  -1.9% / -1.8% |
| 4 / 1 / prepared / no | 19464 [13312–30205] · 66/198 | 20748 [8423–28767] · 60/172 | 23918 [13905–29842] · 56/141 |  -7.9% / +3.9% |
| 4 / 1 / prepared / yes | 25192 [22802–34485] · 49/116 | 28157 [18108–32867] · 46/89 | 24783 [17984–33008] · 48/140 |  -4.7% / +1.3% |
| 4 / 8 / simple / no | 56641 [34193–61757] · 195/326 | 59047 [29113–62933] · 191/334 | 66164 [38505–83945] · 157/547 |  +1.0% / +27.6% |
| 4 / 8 / simple / yes | 69391 [40595–74226] · 154/260 | 70590 [34412–73072] · 156/195 | 92405 [75488–99272] · 122/152 |  -1.2% / +35.1% |
| 4 / 8 / prepared / no | 23582 [22994–24695] · 490/576 | 23681 [20660–24773] · 491/587 | 28764 [27811–29356] · 386/474 |  +0.3% / +19.0% |
| 4 / 8 / prepared / yes | 28589 [23981–29558] · 355/486 | 28287 [22779–29196] · 317/522 | 30774 [27726–32975] · 303/507 |  -1.2% / +11.6% |
| 4 / 32 / simple / no | 59332 [50695–61459] · 717/821 | 58807 [44495–63260] · 701/829 | 77439 [53267–79948] · 584/658 |  -0.9% / +30.4% |
| 4 / 32 / simple / yes | 65908 [57950–70104] · 598/746 | 68133 [55885–70947] · 559/680 | 82082 [69676–86218] · 556/621 |  +2.7% / +20.2% |
| 4 / 32 / prepared / no | 22804 [21328–22893] · 1610/1963 | 22406 [22279–22507] · 1654/2135 | 25800 [24915–26216] · 1432/1829 |  -1.8% / +14.6% |
| 4 / 32 / prepared / yes | 23944 [22936–24261] · 1546/1958 | 24039 [23166–24543] · 1643/2032 | 25726 [24936–26501] · 1432/1789 |  +2.0% / +9.8% |

| Cores / clients / protocol / writer | Base CPU · RSS | Socket CPU · RSS | Combined CPU · RSS | Overlapping commits, base / socket / combined |
| --- | --- | --- | --- | --- |
| 1 / 1 / simple / no | 69.9/0.0 · 21.1 | 69.7/0.0 · 20.9 | 72.5/0.0 · 21.2 | — |
| 1 / 1 / simple / yes | 55.1/2.8 · 22.1 | 57.2/2.3 · 22.0 | 56.0/2.3 · 21.6 | 83 / 70 / 63 |
| 1 / 1 / prepared / no | 76.1/0.0 · 21.1 | 75.6/0.0 · 21.0 | 75.3/0.0 · 21.1 | — |
| 1 / 1 / prepared / yes | 65.9/1.6 · 21.9 | 64.9/1.6 · 21.8 | 65.2/1.5 · 21.8 | 52 / 53 / 57 |
| 1 / 8 / simple / no | 82.9/0.3 · 21.4 | 83.3/0.1 · 21.2 | 65.6/18.7 · 21.3 | — |
| 1 / 8 / simple / yes | 70.5/2.2 · 22.3 | 64.5/1.9 · 22.3 | 43.5/19.4 · 22.6 | 52 / 54 / 50 |
| 1 / 8 / prepared / no | 78.7/0.0 · 21.7 | 78.9/0.0 · 21.5 | 73.5/8.4 · 22.1 | — |
| 1 / 8 / prepared / yes | 68.0/1.6 · 23.3 | 68.6/1.6 · 23.1 | 61.7/11.4 · 25.9 | 57 / 55 / 54 |
| 1 / 32 / simple / no | 79.4/0.2 · 22.2 | 79.5/0.4 · 22.1 | 63.3/17.4 · 22.2 | — |
| 1 / 32 / simple / yes | 46.5/1.9 · 23.9 | 48.1/1.8 · 24.9 | 38.8/13.7 · 25.2 | 47 / 46 / 48 |
| 1 / 32 / prepared / no | 78.1/0.0 · 23.7 | 78.1/0.0 · 23.4 | 72.9/7.5 · 24.5 | — |
| 1 / 32 / prepared / yes | 54.1/1.8 · 26.6 | 54.0/1.9 · 26.7 | 51.0/8.3 · 29.6 | 60 / 58 / 63 |
| 4 / 1 / simple / no | 75.3/0.0 · 21.1 | 76.8/0.0 · 20.9 | 77.3/0.0 · 21.1 | — |
| 4 / 1 / simple / yes | 70.3/5.9 · 22.5 | 69.0/5.3 · 22.5 | 72.7/5.6 · 22.5 | 184 / 184 / 184 |
| 4 / 1 / prepared / no | 74.1/0.0 · 21.1 | 72.1/0.0 · 21.0 | 73.2/0.0 · 21.1 | — |
| 4 / 1 / prepared / yes | 70.3/3.3 · 22.5 | 68.8/3.4 · 22.4 | 66.4/5.0 · 22.4 | 108 / 109 / 184 |
| 4 / 8 / simple / no | 83.4/0.5 · 21.4 | 81.6/0.6 · 21.2 | 72.3/32.9 · 21.3 | — |
| 4 / 8 / simple / yes | 72.7/2.2 · 22.6 | 73.1/2.2 · 22.3 | 72.3/41.8 · 22.1 | 53 / 51 / 56 |
| 4 / 8 / prepared / no | 79.3/0.0 · 21.6 | 79.3/0.0 · 21.4 | 79.9/12.1 · 22.1 | — |
| 4 / 8 / prepared / yes | 74.1/3.2 · 23.6 | 73.3/3.2 · 23.4 | 74.4/17.3 · 28.6 | 103 / 104 / 102 |
| 4 / 32 / simple / no | 81.5/0.6 · 22.3 | 82.0/0.2 · 22.2 | 80.2/31.2 · 22.3 | — |
| 4 / 32 / simple / yes | 56.0/1.9 · 24.8 | 53.9/1.8 · 24.7 | 59.6/22.5 · 24.6 | 56 / 60 / 67 |
| 4 / 32 / prepared / no | 78.5/0.0 · 23.7 | 78.8/0.0 · 23.5 | 79.5/12.2 · 24.4 | — |
| 4 / 32 / prepared / yes | 53.6/1.9 · 26.9 | 53.4/2.3 · 26.9 | 54.4/11.8 · 29.0 | 56 / 55 / 56 |

### Per-thread CPU with eight clients on main and four cores

Medians by ascending Linux thread ID within each server process. The first number is the reactor. IDs do not fix the other roles. Without a writer the WAL worker is idle. Prepared completion stays inline, so the four active non-reactor threads in that case are read workers.

| Protocol / writer | Base | Socket only | Combined |
| --- | --- | --- | --- |
| simple / no | 76.27 / 0.04 / 0.00 / 13.87 / 18.49 / 18.44 / 18.47 | 87.20 / 0.02 / 0.00 / 17.46 / 23.32 / 23.34 / 23.49 / 21.47 | 87.81 / 0.00 / 0.00 / 16.70 / 22.57 / 22.66 / 22.70 / 21.60 |
| simple / yes | 72.98 / 0.00 / 2.25 / 0.19 / 0.23 / 0.21 / 0.27 | 73.72 / 0.00 / 2.33 / 0.26 / 0.23 / 0.23 / 0.25 / 0.16 | 70.43 / 0.00 / 2.09 / 27.91 / 20.09 / 27.70 / 12.28 / 27.38 |
| prepared / no | 81.16 / 0.02 / 0.00 / 0.00 / 0.00 / 0.00 / 0.00 | 80.94 / 0.02 / 0.00 / 0.00 / 0.00 / 0.00 / 0.00 / 0.00 | 82.00 / 0.00 / 0.00 / 6.61 / 7.31 / 7.19 / 0.00 / 7.21 |
| prepared / yes | 72.61 / 0.00 / 1.89 / 0.00 / 0.00 / 0.00 / 0.00 | 72.87 / 0.00 / 1.83 / 0.00 / 0.00 / 0.00 / 0.00 / 0.00 | 70.10 / 0.00 / 1.92 / 6.67 / 7.24 / 7.13 / 7.06 / 0.00 |
