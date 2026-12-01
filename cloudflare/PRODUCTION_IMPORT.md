# WTARG production-import preparation

The production package is fully staged and verified in the existing D1 database. The live
Worker and website continue serving the current release. WTARG activation awaits verified
catch-up and cutover checks. The immutable ranking files are live.

## Prepared baseline

The package uses the verified immutable ranking deployment described in
[RANKING_FILES.md](RANKING_FILES.md). Its public and source manifests have a new release identity;
the local preview's simulated origin and acceptance markers are not imported.

- D1 contains all 274,753 canonical records across the nineteen WTARG tables.
- The four full WTA ranking CSVs and all historical WTA ranking rows remain in the ranking files.
  D1 receives their week metadata and the existing ITF ranking rows.
- Bootstrap, identities and match-history public parts use D1. They require no local-only asset
  binding or additional Worker static-asset deployment.
- 234 supporting snapshots contain 56 private recovery blobs, 88 public parts, their receipts,
  and the staged source/read manifests. All 48 source files restore with their original hashes.
- The additive schema creates only the WTARG tables/indexes. Rehearsal sentinels, old source-byte
  snapshots, old import receipts and the other sites' data are excluded.

`cloudflare/.local/production-import-latest.json` identifies the immutable package and its totals.
The package contains `import-plan.json`, bounded `batches/`, `schema.sql`, `manifest.json`,
`source-manifest.json`, and an unapplied `acceptance-plan.json`. Each batch and artifact has a
checksum. Repeating preparation preserves the package; missing files from an interrupted build
can be filled, while changed or undeclared files are rejected.

## Free-plan write budget

The current package has **1,213 batches and 687,221 modeled writes**, including indexes and batch
bookkeeping. Its original 60,000-write planning allowance divides those batches into **12 UTC-day allowances**.
This is a conservative planning model, not billed D1 usage or an account-wide quota reservation.
The remote importer additionally reserves fourteen writes per attempt and 512 per schema bootstrap.
Reservations are durable and are not refunded after a failed or interrupted attempt. Actual D1
write metadata is checked after execution; exceeding a reservation blocks further staging for review.
The other websites' activity still needs account-wide monitoring.

D1 Free currently includes 100,000 row writes per account per day, and index updates count toward
that total. The historical import allowance increased to 70,000 on 2026-11-16 and to
**80,000 writes per UTC day** on 2026-11-27. The current allowance leaves 20,000 writes outside the
import's reservation cap. Monitor account-wide usage for the existing apps.
See [D1 pricing](https://developers.cloudflare.com/d1/platform/pricing/).
Creating indexes after loading does not remove their write cost. A giant SQL import also blocks
the shared database while it runs; this package is intended for bounded, parameterized requests.
See the [import API](https://developers.cloudflare.com/api/resources/d1/subresources/database/methods/import/).

Source blobs and public parts can exceed D1's 100 KB SQL-statement limit when embedded as literals.
The rehearsal inserts rows through `json_each(?)`, keeping values in a bound parameter and SQL
small. Batch bodies are at most 500,000 bytes and 250 rows. Refer to [D1 limits](https://developers.cloudflare.com/d1/platform/limits/).

## Prepare and rehearse locally

From WTARG, using the existing locked environment:

```powershell
.venv\Scripts\python.exe -B -m cloudflare.prepare_production_import
$package = (Get-Content cloudflare/.local/production-import-latest.json -Raw | ConvertFrom-Json).output
.venv\Scripts\python.exe -B -m cloudflare.rehearse_production_import --package $package --simulate-days 20
```

The first command verifies the full ranking package, its matching public-deployment proof,
the complete source checkpoint and all public parts before producing artifacts. It contacts no
provider or Cloudflare API. The second uses local SQLite and advances simulated UTC dates only.
Neither command can write to Cloudflare. Local reports/databases stay under
`cloudflare/.local/production-rehearsals/`.

For an interruption, use `--stop-after-batches 2`, then rerun against the same package/database.
The journal, rows, progress and daily usage commit together. Completed rows are checked on resume;
retries do not duplicate rows or reset the day's allowance. Corrupt accounting, changed rows,
conflicting import ownership and altered batches stop the rehearsal.

## Controlled remote staging

The private administrative connection reuses the existing encrypted Wrangler OAuth login. A local
CommonJS bridge carries bounded JSON over stdin/stdout; it opens no public SQL endpoint and does
not deploy the live Worker. The importer validates the exact account/database, additive schema,
immutable package, ownership, completed rows, durable reservations and batch receipts.

From WTARG, inspect the existing import without writing data:

```powershell
$package = (Get-Content cloudflare/.local/production-import-latest.json -Raw | ConvertFrom-Json).output
.venv\Scripts\python.exe -B -m cloudflare.stage_production_import --package $package
```

The reviewed schema is already initialized. `--initialize` explicitly installs only the additive
schema/ownership if initialization remains incomplete. `--apply` stages batches until the current
server UTC-day allowance is exhausted; `--max-batches N` imposes an earlier review stop:

```powershell
.venv\Scripts\python.exe -B -m cloudflare.stage_production_import --package $package --apply
```

Daily continuation is **not scheduled**. After the server's date changes at 00:00 UTC, rerun the
same `--apply` command to consume the next allowance. The remote importer has no simulated-date
option and cannot reset a day's usage by restarting. An ambiguous result must be resolved through
the saved receipts before another mutation. Reports stay in ignored
`cloudflare/.local/production-import-remote-latest.json`.

The approved increase from 70,000 to 80,000 uses this command once:

```powershell
.venv\Scripts\python.exe -B -m cloudflare.stage_production_import --package $package --apply --daily-writes 80000
```

The importer records the increase in D1 starting on the server's current UTC day and charges
sixteen reserved writes to that day. Earlier allowances, reservations, and receipts stay in the
ledger. The immutable package retains its 60,000 planning field, identity, and batch hashes.
Ordinary `--apply` runs use the recorded allowance. If the final import day has already exceeded
the 60,000 allowance shared by the collector and administrative cutover, catch-up waits for the
next UTC day.

## Remaining production work

Staging must remain hidden. The prepared acceptance file is deliberately separate; this step never
writes `wtarg:read_accepted`, `wtarg:read_current` or `wtarg:source_current`. It cannot enable the site
or collector. Restoring the whole shared database is not a WTARG rollback strategy.

The legacy updater continues while a free-plan import spans several days. Before acceptance,
reconcile a fresh source snapshot and its normalized changes; enabling an old frozen checkpoint
can miss events outside the provider's recent-fetch windows. Both the plan and local report mark
activation blocked until that catch-up is verified. Finish the Worker/site deployment, rollback and
live-provider checks before switching the repository and Worker gates.

## Historical staging complete, 2026-12-01

The final **176 batches** added **17,202 canonical records and 234 supporting snapshots**.
D1 now holds all **1,213 batches and 274,753 canonical records**. The importer reserved
**38,259 of 80,000 writes** and measured **35,561 writes**.

Verification matched the final records and snapshots to the immutable package, checked all
table counts and foreign keys, and linked all 1,213 batch receipts to their attempts.
D1 reported 151,715,840 bytes and zero WTARG publication pointers. The public endpoint
checks returned HTTP 200. Fresh catch-up remains required before cutover.

The load report is `cloudflare/.local/production-import-load-20261201T081249505262Z.json`.
Verification is in `cloudflare/.local/production-import-live-verification-2026-12-01.json`
and `cloudflare/.local/production-import-live-health-2026-12-01.json`.

## Live staging, 2026-11-30

The standing 80,000-write allowance covered **103 batches / 25,750 entry changes**.
D1 now holds **1,037 of 1,213 batches / 257,551 canonical rows**. The importer reserved
**79,310 writes** and measured **77,868 writes**. The remaining 690 fall short of the
next batch's 770-write reservation. The next allowance begins at 01:00 Madrid on December 1.

Read-only verification matched the new rows to the immutable package, linked all 1,037
receipts to their attempts, and checked table counts, foreign keys and daily reservations.
D1 reported 111,767,552 bytes. The public endpoint checks returned HTTP 200.
The load report is `cloudflare/.local/production-import-load-20261130T071437634496Z.json`.
Verification is in `cloudflare/.local/production-import-live-verification-2026-11-30.json`
and `cloudflare/.local/production-import-live-health-2026-11-30.json`.

## Live staging, 2026-11-29

The one-day 90,000-write allowance covered **130 batches / 31,857 canonical rows**. The load
completed the match participant table and staged 36 entry lists, 7,029 entries and 23,500
entry changes. D1 now holds **934 of 1,213 batches / 231,801 canonical rows**.

The importer reserved **89,830 writes** and measured **87,995 writes**. The 170 remaining
fall short of the next batch's 770-write reservation. The standing 80,000-write allowance
resumes at 01:00 Madrid on November 30.

Read-only verification matched the new rows to the immutable package, linked all 934
receipts to their attempts, and checked table counts, foreign keys and daily reservations.
D1 reported 100,208,640 bytes. The public endpoint checks returned HTTP 200.
The load report is `cloudflare/.local/production-import-load-20261129T192213499558Z.json`.
Verification is in `cloudflare/.local/production-import-live-verification-2026-11-29.json`
and `cloudflare/.local/production-import-live-health-2026-11-29.json`.

## Live staging and one-day top-up, 2026-11-28

The one-day 90,000-write allowance added **20 batches / 5,000 match participant records**.
D1 now holds **804 of 1,213 batches / 199,944 canonical rows**. The importer reserved
**89,976 of 90,000 writes** for the day and measured **87,539 writes** across both runs.
The remaining 24 fall short of the next batch's 520-write reservation. The standing 80,000-write
allowance resumes at 01:00 Madrid on November 29.

Read-only verification matched the extra rows to the immutable package, linked all 804 receipts
to their attempts, and verified the next day's allowance. The public endpoint checks returned
HTTP 200. The top-up reports are
`cloudflare/.local/production-import-load-20261128T142612081385Z.json` and
`cloudflare/.local/production-import-live-verification-2026-11-28-90k.json`.

The first run added **153 batches / 38,250 match participant records**, reaching **784 of
1,213 batches / 194,944 canonical rows**. The importer reserved **79,560 of 80,000 writes**
and measured **77,418 writes**. The remaining 440 cannot cover the next batch's 520-write
reservation under its 80,000-write cap.

Read-only verification matched all new rows to the immutable package, linked all 784
receipts to their attempts, and checked table counts, foreign keys and daily reservations.
D1 reported 84,779,008 bytes. The staging ledger has zero pending or blocked operations
and zero WTARG publication pointers. Worker health, Tracker entry data, Haute Cadence
calendar and the WTARG homepage returned HTTP 200.

The load report is `cloudflare/.local/production-import-load-20261128T141319836448Z.json`.
Verification reports are `cloudflare/.local/production-import-live-verification-2026-11-28.json`
and `cloudflare/.local/production-import-live-health-2026-11-28.json`.

## Live staging and allowance increase, 2026-11-27

After the morning load, the approved 80,000-write allowance added **19 batches / 4,750
match participant records**. D1 now holds **631 of 1,213 batches / 156,694 canonical rows**.
The second amendment reserved 16 writes, and the extra load brought today's total to
**79,576 of 80,000 writes reserved** and **77,419 measured writes**. The remaining 424 cannot
cover the next batch's 520-write reservation. The next allowance starts at 01:00 Madrid
on November 28.

Read-only verification matched all rows and receipts to the package, checked foreign keys
and confirmed the earlier daily reservations and 70,000-write amendment. Worker health,
Tracker entry data, Haute Cadence calendar and the WTARG homepage returned HTTP 200.
The extra load is recorded in `cloudflare/.local/production-import-load-20261127T092059172044Z.json`
and `cloudflare/.local/production-import-live-verification-2026-11-27-80k.json`.

The morning load added **134 batches / 33,500 match participant records**, reaching
**612 of 1,213 batches / 151,944 canonical rows**. Server UTC day `2026-11-27` has
**69,680 of 70,000 writes reserved**. D1 measured **67,804 batch and protocol writes**.
The morning run stopped with 320 writes left under the 70,000 cap.

Read-only verification matched every staged row to the package, linked all 612 receipts
to their attempts, and checked the progress ledger, nineteen canonical table counts and
foreign keys. D1 reported **74,629,120 bytes** at `2026-11-27T08:54:10Z`. The staging
ledger has zero pending or blocked operations and zero WTARG publication pointers.
Worker health, Tracker entry data, Haute Cadence calendar and the WTARG homepage returned HTTP 200.

The load report is `cloudflare/.local/production-import-load-20261127T085213351692Z.json`.
Verification is recorded in `cloudflare/.local/production-import-live-verification-2026-11-27.json`,
`cloudflare/.local/production-import-exact-rows-2026-11-27.json` and
`cloudflare/.local/production-import-live-health-2026-11-27.json`. Continuation remains manual.
Fresh catch-up is required before activation.

## Live staging, 2026-11-26

This daily load added **94 batches / 23,346 canonical rows**, reaching **478 of 1,213 batches /
118,444 canonical rows**. It added 21,096 matches and 2,250 match participant records.
Server UTC day `2026-11-26` has **69,668 of 70,000 writes reserved**, and the import measured
**68,352 batch/protocol writes**. The remaining 332 cannot fit the next 520-write batch.
The next allowance starts at `2026-11-27T00:00:00Z` (01:00 Madrid).

Read-only verification checked the exact staged rows, all 478 linked batch receipts and attempts,
the nineteen canonical table counts, foreign keys and the daily write accounting. D1 reported
**66,904,064 bytes** at `2026-11-26T07:34:59Z`. There are no pending or blocked operations or
WTARG publication pointers. Worker health, Tracker entry data, Haute Cadence calendar and the
WTARG homepage all returned HTTP 200.

The load report is `cloudflare/.local/production-import-load-20261126T073327274486Z.json`.
Verification is recorded in `cloudflare/.local/production-import-live-verification-2026-11-26.json`,
`cloudflare/.local/production-import-exact-rows-2026-11-26.json` and
`cloudflare/.local/production-import-live-health-2026-11-26.json`. Continuation remains manual.
Fresh catch-up is required before activation.

## Live staging, 2026-11-25

This daily load added **90 batches / 22,319 canonical rows**, reaching **384 of 1,213 batches /
95,098 canonical rows**, and stopped with `daily_budget`. The new rows comprise 1,069 ITF ranking
rows and 21,250 matches. The existing 70,000 daily allowance persisted without another amendment.
Server UTC day `2026-11-25` has **69,826 writes reserved**; the load measured **68,566 batch/protocol
writes**. The remaining 174 cannot fit the next 770-write batch. Earlier daily reservations are
unchanged. The next allowance starts at `2026-11-26T00:00:00Z` (01:00 Madrid).

Read-only verification checked every completed batch's exact rows, all 384 linked receipts and
attempts, nineteen canonical table counts, foreign keys and daily reservation accounting. There
are no pending/blocked operations or WTARG acceptance/current pointers. At
`2026-11-25T05:09:40Z`, D1 reported **47,575,040 bytes**. Worker health, Tracker entry data, Haute
Cadence calendar and the WTARG homepage returned HTTP 200; these are public availability checks.

The successful load report is retained as
`cloudflare/.local/production-import-load-20261125T050725041474Z.json`. Read-only evidence is in
`cloudflare/.local/production-import-live-verification-2026-11-25.json`,
`cloudflare/.local/production-import-exact-rows-2026-11-25.json` and
`cloudflare/.local/production-import-live-health-2026-11-25.json`. The immutable package and prior
dated reports remain unchanged. Collection/publication are disabled, continuation is not
scheduled, and no Worker/site deployment or Git push ran. Fresh catch-up is still required before
activation.

## Allowance increase and additional load, 2026-11-16

The approved 70,000 runtime allowance was recorded without changing the frozen package. Its
sixteen-write amendment reservation was added to the existing UTC-day total; prior reservations
and all earlier receipts remain intact. The increase persists for subsequent daily loads.

Using today's extra capacity added **21 batches / 5,017 canonical rows**, reaching
**294 of 1,213 batches / 72,779 canonical rows**. Today's total reservation is **69,078 of 70,000**;
the remaining 922 cannot fit the next 1,020-write batch. The additional load measured **8,853
writes**, including the actual amendment write. Earlier UTC days retain their original limits.

All 294 batches' exact rows, linked receipts/attempts, nineteen canonical table counts, foreign
keys and amended daily accounting verified. There are no acceptance/current pointers or
pending/blocked operations. At `2026-11-16T00:37:32Z`, the shared database occupied **29,609,984
bytes**. The four public availability checks returned HTTP 200.

The additional-load report is
`cloudflare/.local/production-import-load-20261116T003510313607Z.json`; current evidence is in
`cloudflare/.local/production-import-budget-amendment-verification.json` and the latest dated
verification/allowance reports. All 80 focused staging, production-import and cutover compatibility
checks passed; Ruff passed both changed Python files. No Worker/site deployment or Git push ran.

## Initial daily load, 2026-11-16

The third daily load added **71 batches**, reaching **273 of 1,213 batches / 67,762 canonical
rows**, and stopped with `daily_budget`. Server UTC day `2026-11-16` has **59,916 writes reserved**
within the existing 60,000 allowance; this load measured **58,922 batch/protocol writes**. The
remaining reservation is 84 writes, below the next batch's 520. The next allowance starts at
`2026-11-17T00:00:00Z` (01:00 Madrid).

The canonical rows are 13,428 players, 21,122 provider IDs, 15,088 aliases, 12,124 tournaments and
6,000 tournament-source records. Every completed batch's exact rows, all nineteen canonical table
counts, and all 273 linked receipts/attempts verified. Reservations include durable bootstrap
charges. Foreign keys passed, with no pending/blocked operation or acceptance/current pointer.
The shared snapshot table also contains the other sites' data and protocol records; only the
import's own supporting snapshot kinds were compared with its prepared inventory.

At `2026-11-16T00:08:40Z`, D1 reported **26,238,976 bytes**. Worker health, Tracker entry data,
Haute Cadence calendar and the WTARG homepage returned HTTP 200; these are availability checks.
The successful load report is retained as
`cloudflare/.local/production-import-load-20261116T000447785123Z.json`. Read-only evidence is in
`cloudflare/.local/production-import-live-verification-2026-11-16-before-70k.json`,
`cloudflare/.local/production-import-exact-rows-2026-11-16-before-70k.json` and
`cloudflare/.local/production-import-live-health-2026-11-16-before-70k.json`. Collection/publication remain
disabled, continuation is not scheduled, and no Worker/site deployment or Git push occurred.

## Live staging, 2026-11-15

The second daily load added **114 batches**, reaching **202 of 1,213 batches / 50,138 canonical
rows**, and stopped with `daily_budget`. Server UTC day `2026-11-15` has **59,700 writes reserved**
within the existing 60,000 allowance; the successful load measured **58,102 batch/protocol writes**.
The remaining reservation is not reused to force another batch. No mutation was retried during
post-load verification. The next allowance starts at `2026-11-16T00:00:00Z`.

The staged rows are 13,428 players, 21,122 provider IDs, 15,088 aliases and 500 tournaments. All
202 receipts and durable attempts match the immutable package; every completed batch's rows and
all nineteen table counts verified. Foreign keys are valid, there is no pending/blocked operation,
and no WTARG acceptance/current pointer exists. At `2026-11-15T00:07:12Z`, D1 reported
**16,269,312 bytes**. The Worker health, Tracker data, Haute Cadence calendar and WTARG homepage
returned HTTP 200; these are availability checks, not full browser tests.

The successful load report is retained as
`cloudflare/.local/production-import-load-20261115T0003433019570Z.json`; read-only evidence is in
`cloudflare/.local/production-import-live-verification-2026-11-15.json` and
`cloudflare/.local/production-import-live-health-2026-11-15.json`. The latest verification report is
updated, with the first day's report preserved separately. Collection and publication remain
disabled, daily continuation is not scheduled, and no Git changes were pushed.

## Live staging, 2026-11-14

The first live slice completed **88 of 1,213 batches**, then stopped with `daily_budget`.
Its durable reservation for server UTC day `2026-11-14` is **59,556 writes**, below the 60,000 import
allowance. Confirmed batch/protocol writes total **57,809**, excluding schema/bootstrap operations.
The difference remains reserved; it is not reused automatically.

The live slice contains **21,928 canonical rows**: 13,428 players and 8,500 provider IDs. All 88
receipts and 88 durable attempt reservations verified. At `2026-11-14T21:10:36Z`, the shared database
occupied **12,959,744 bytes**, with no pending attempt, blocked state or WTARG acceptance/current
pointer. A same-day rerun applied zero batches and used zero additional mutation writes.

The existing Worker health, Tracker entry data, Haute Cadence calendar and WTARG homepage each
returned HTTP 200. These are availability probes, not a repeat of the earlier complete browser
checks. The verification reports are `cloudflare/.local/production-import-live-verification.json`
and `cloudflare/.local/production-import-live-health.json`.

All 65 focused Python import/publisher/read-release checks and eight Node bridge checks pass. The
full site/collector migration remains disabled, and the next allowance requires another explicit
run. These are actual D1 staging results, separate from the complete local rehearsal below.

## Local verification, 2026-11-14

The full package staged successfully after an interruption at batch two. All 1,213 batches completed
across twelve simulated UTC days, with each day's modeled usage below 60,000 writes. Table counts,
foreign keys and SQLite integrity checks passed. Haute Cadence and Tracker sentinel data stayed
unchanged; no WTARG acceptance or current pointer was installed. These are local results, not a
Cloudflare import or a live-provider collection test.

A completed-run retry applied zero batches. All 88 staged public parts and their receipts verified,
and all 48 source files restored from the staged checkpoint with fingerprint
`c43d8253460a471ae3514fb9d3c95382263851bd148e57aa9995446f56195932`.
The isolated staged database occupies 147,410,944 bytes. The non-secret evidence is
`cloudflare/.local/production-import-verification.json`.
All 47 focused production-import, ranking-publisher and read-release tests pass, as does Ruff on
every changed Python file. The tests include accounting-reset refusal, transactional rollback and
the package's declared row/byte limits.

A pre-staging read-only D1 information check on 2026-11-14 reported 4,890,624 bytes in the existing shared
database and 11,484 rows written over its trailing 24 hours. This is one database's observed usage,
not remaining account-wide UTC-day allowance or the measured size of a future D1 import. No remote
schema/data operation was performed. The report is
`cloudflare/.local/production-import-remote-readonly.json`.
