# WTARG catch-up, activation and rollback

The historical D1 import completed all 1,213 batches on 2026-12-01. The existing updater still
owns live collection. Production activation and website publishing await review of the final
legacy snapshot and catch-up plan.

The source checkpoint, canonical SQL rows, public read release and website code form one accepted
generation. Keep their identities together throughout catch-up and rollback. Never restore the
whole shared D1 database to recover WTARG: that would also rewind Haute Cadence and Tracker.

## Work that can be prepared now

1. Keep the immutable initial package and its source/ranking files unchanged while its remaining
   batches are loaded. A newer source snapshot must become a separate catch-up plan, not replace
   files underneath an import that already has durable receipts.
2. Complete the versioned AO-file retirement. Old checkpoints must still restore all original
   files exactly; remove retired files only from an isolated working copy used for the next
   inventory. Preserve the existing source checkpoint as recovery evidence.
3. Configure the matching collector secret and API address without enabling the repository or
   Worker collection gates. Secret values belong only in the approved secret stores, never in
   reports, Pages artifacts or Git.
4. Prepare and inspect a local catch-up delta against a fresh frozen copy of the current sources.
   This can reveal identity, frozen-metric, inventory and write-budget conflicts before staging
   finishes. A local rehearsal is not proof that all remote batches are loaded.

The AO transition is implemented locally and tested: active checkpoints declare `inventoryVersion: 2`
with 46 files; older 48-file checkpoints still restore exactly. The original package stays unchanged.
Git history also matches both retired documents' frozen hashes. Cloud cleanup retains the current
and previous referenced generations, rather than promising to retain every old generation forever.

GitHub's collector secret and API origin are configured. The matching secret is staged in undeployed
Worker version `747a09bf-7b48-4a6f-a93b-f20883b861dd`. The verified active deployment is still
`a69a1ad1-9ba2-4ac0-8dc9-be19c7382dec`; collection is off. Before approved promotion, verify the
new code version carries the secret binding. The local setup report contains metadata only and the
temporary encrypted secret handoff was removed.

The existing remote importer has a read-only default:

```powershell
$package = (Get-Content cloudflare/.local/production-import-latest.json -Raw | ConvertFrom-Json).output
.venv\Scripts\python.exe -B -m cloudflare.stage_production_import --package $package
```

The local catch-up planner uses the same package identity:

```powershell
.venv\Scripts\python.exe -B -m cloudflare.prepare_catchup --package $package
```

Its output must remain local and activation-blocked. Inspect its baseline and fresh source hashes,
normalization contracts, code version, canonical-key overrides and bounded delta before reviewing
any remote catch-up. An uncommitted source or transform cannot be represented as an approved
production revision merely because `git rev-parse HEAD` returns a SHA.

### Local rehearsal, 2026-11-15

The current-workspace rehearsal verified all 274,753 original canonical rows across the nineteen
tables against the immutable package. Its fresh 46-file snapshot preserves 42,346 match keys,
85,042 participant keys and 510 completed/frozen metrics. Source files and the original baseline
remain unchanged; neither a remote progress check nor production approval is implied.

The planner correctly refused the current catch-up at its unchanged **40,000-write ceiling**.
Read-only diagnostics counted **11,394 operations / 1,425 bounded batches / 79,705 modeled writes**.
Entry rows account for 38,213 writes and entry-change records for 40,663; the remaining tables
account for 829. There are no ranking-week/archive-reference rewrites or match/participant changes.
These are normalization estimates, with source/public uploads and administrative overhead still
requiring their own budget. They do not authorize a larger allowance.

The final report and per-table diagnostics are under ignored
`cloudflare/.local/catchup-plans/c1ddb4ca82174576a889998dbc969671/`. This is an explicitly blocked
local rehearsal. A reviewed resumable administrative catch-up must spread the real changes across
allowances before first acceptance; the current all-or-refuse planner does not perform that work.
Repeat the calculation from the final verified legacy freeze, since later data can change the cost.

### Resumable tools

The original single-run checker still refuses changes above 40,000 modeled writes. Explicit
resumable preparation packages the complete change set without increasing that daily ceiling:

```powershell
$catchup = .venv\Scripts\python.exe -B -m cloudflare.prepare_catchup --package $package --resumable | ConvertFrom-Json
.venv\Scripts\python.exe -B -m cloudflare.rehearse_cutover --package $package --catchup-package $catchup.resumablePackage
```

Both commands operate locally. The rehearsal uses a fresh SQLite database, the real guarded
historical-staging protocol and simulated UTC dates. It exercises interruptions, same-day retries,
multi-day catch-up, first acceptance, building website code from the accepted checkpoint, and exact
reverse recovery. Its metadata is not measured Cloudflare billing or a production acceptance.

The immutable package pins its original and fresh models, active source files, executable/frontend
fingerprints, schema, all nineteen canonical table hashes and bounded mutation files. Its effective
after model retains permanent records omitted from a current view. New catch-up plans group up to
30 operations on one table and at most 256 KiB of uncompressed operation JSON per batch. Each transaction
checks every before-image together and applies the same ordered changes. The recovery journal stores
the exact operations compressed, with a 20 MiB storage reserve and checksum verification on resume
and rollback. Rebuild older rehearsal packages to use the new format.

`stage_catchup` inspects through private D1 by default. Future explicit `--apply` resumes canonical
changes; `--rollback` restores their before-images in reverse order. Current local rehearsal
packages cannot mutate remote D1. A production package must first be sealed from a clean reviewed
checkout and the final verified legacy freeze through `cutover_provenance`.

Sealing creates a new package. It checks the exact data-state commit/tree, reviewed authored
overlays, preserved discovered identities, source/code hashes, a successful promotable producer
run, and that the legacy workflow is paused with no queued or running work. Data-only main commits
are allowed only when executable source matches the producing revision. Independent GitHub checks
use the [workflow-run](https://docs.github.com/en/rest/actions/workflow-runs) and
[workflow-job](https://docs.github.com/en/rest/actions/workflow-jobs) APIs. Recovery verifies the
recorded historical producer instead of requiring an advanced data-state ref to rewind.

`cutover_release --package <package>` renders a first release offline. `--prepare-ranking` builds
an exact ranking dataset before separately approved publication when the ranking inputs changed.
An existing prepared release is inspected with `--release <directory>`; only an explicit `--apply`
can upload and accept it remotely, after production provenance and completed catch-up pass.
Support uploads are resumable and use the same durable accounting as canonical batches. Source
blobs, public parts, receipts and complete ranking/public hashes are checked before acceptance.

If the final ranking inputs changed, `Publish Reviewed Cutover Rankings` is the separate manual
bootstrap workflow. It uses the existing Pages token in GitHub and does not require an accepted
checkpoint or enabled collection. Supply the exact reviewed revision, frozen data-state commit,
source hash, capture/normalization times and expected bundle ID from the reviewed local package.
It reconstructs and verifies those inputs before publishing and exports only the public reference
and complete verification proof. Pass those outputs and the matching local ranking-package report
to production sealing, then prepare the accepted release from that new sealed package. This
workflow is prepared only; nothing here dispatches it or changes the existing ranking deployment.

Administrative operations hold `wtarg:admin_lock` across pauses, daily allowance stops and reverse
recovery. The prepared Worker honors that lock at mutation and cleanup SQL boundaries while public
saved-data reads remain available. Deploy that reviewed Worker before using the tools remotely.
The cutover allowance is at most 40,000 writes/day, and the combined initial-import, collector and
cutover reservation pool is at most 60,000. Failed or ambiguous attempts retain their reservations;
unknown/excess actual metadata quarantines the operation. No tool upgrades a Cloudflare plan.

The approved historical import moves to 70,000 writes per UTC day from 2026-11-16 and 80,000
from 2026-11-27. The staging validator checks both amendments and their own write reservations.
Administrative catch-up has a 40,000-write cap under the shared 60,000 allowance. If the final
historical import day has already exhausted that allowance, catch-up waits for the next UTC day.

### Full local verification, 2026-11-15

The complete initial import ran through the real staging protocol over twelve simulated daily
allowances. Eleven same-day retries wrote nothing. The following cutover rehearsal applied all
11,394 canonical changes in 1,425 bounded batches, saved the first matching public/source release,
verified all 48 public resources and restored all 46 active files exactly. A separate website build
from that accepted checkpoint rendered 115 deployable files without network requests.

The accepted-release retry wrote nothing. Post-commit recovery reversed all 1,425 batches and
restored the original canonical hashes, removed the migration's own accepted marker/current
pointers, and released maintenance. Other sites' sentinels, repository source files and the original
baseline stayed unchanged; foreign keys passed throughout.

Including attempt accounting, support uploads and acceptance, forward administrative reservations
were 121,881 over four simulated UTC dates, with no date above 40,000 and no shared pool above
60,000. The first date shared the last historical-import allowance. Reverse recovery reserved
114,001 additional writes across later simulated dates. These are conservative local reservation
figures, not actual D1 billing or a promised production completion date.

All 252 focused Python checks and 77 WTARG backend checks pass; Ruff and diff checks pass. Evidence
and the exact latest package paths are in ignored `cloudflare/.local/cutover-rehearsal-latest.json`
and `cloudflare/.local/resumable-catchup-latest.json`. No live cutover, provider collection, GitHub
workflow dispatch, Worker/site deployment or Git push occurred in this verification.

The final legacy freeze must be recalculated after historical staging finishes. Account for the
time consumed by multi-day catch-up and verify that the first collection reconciles that whole
interval before retiring the old path; a recent-fetch window alone is not evidence of complete
history. Live provider parity, account-wide usage and website rollout checks remain outstanding.

The additional stale-checkpoint guard seeds `matchHistorySince` from the independently verified
legacy producer job's start. Collection refuses a missing boundary or a Madrid week outside either
native match loader's window before provider/profile work. Degraded runs retain the old boundary;
successful runs use their native start time. This prevents an obvious multi-day gap from being
silently forgotten, but is not a complete historical backfill or a late-result completeness proof.
Keep explicit interval recovery and live provider validation in the remaining rollout checks.

The guard follow-up passed 202 focused Python checks and Ruff. The existing shared Worker passed
204 regression checks; its changed source-metadata boundary passed 71 affected checks and three
final timestamp cases after microsecond precision was added. A fresh local package then repeated
all 1,425 forward and reverse batches, accepted the matching release, and built 115 website files
from that saved checkpoint. Original hashes, source files, other-site sentinels and foreign keys
verified after recovery; publication pointers and maintenance were cleared. Current evidence is
`cloudflare/.local/match-history-guard-verification.json`. No provider fetch, deployment or push ran.

### Catch-up budget rehearsal, 2026-11-25

The 2026-11-24 source snapshot produced 37,905 canonical changes. The grouped transactions
applied all 1,274 batches in four simulated UTC-day allowances, reserving 145,755 writes
in total. The older per-row checks would have reserved 380,535 writes for the same changes.
The compressed undo journal used 5.83 MiB, within its 6.89 MiB reservation and the 20 MiB limit.
A same-day retry wrote nothing. Reverse replay restored the original table hashes and foreign-key
integrity, preserved the other sites' records, and released maintenance.

The offline website render sizes first publication at another 8,544 reserved writes with
rankings hosted in static files. That estimate fits in the fourth allowance for this snapshot
(34,570 of 40,000 writes including its canonical batches). It does not establish the cost or
timing of the final freeze. Recalculate from the verified final legacy snapshot and use actual
D1 metadata during remote execution.

### Catch-up rehearsal, 2026-12-01

The successful legacy refresh completed at 08:21 Madrid time. Its validated GitHub data tree
matched the local Git objects exactly. The rehearsal froze the active 46-file inventory from
that tree and prepared 42,248 changes across 1,416 batches. [Legacy refresh run](https://github.com/tomistgg/tenis-fem-arg/actions/runs/46592763278)

The local SQLite replay reserved 161,762 writes over five simulated UTC days with a fresh
40,000-write allowance on the first day. A same-day retry wrote zero rows. The reverse replay
restored the original canonical hashes and verified foreign keys and both other sites' records.

The offline renderer built and verified the changed ranking files. The first publication
estimate adds 8,664 D1 reservations, bringing the estimated forward total to 170,426 and the
fifth day's total to 10,680. Publishing the updated ranking bundle and accepting the live
release require the reviewed production revision and the final approved legacy freeze.
The local report is `cloudflare/.local/catchup-2026-12-01-latest.json`.

### Production readiness review, 2026-12-01

The local candidate passed 251 focused Python tests and 88 Worker tests. An in-memory build
matched the Worker bundle, and the production provenance client reached GitHub. GitHub's
default branch still runs the legacy updater and lacks the migration workflows. The live
Worker is version `9f96cd79-e5e7-4727-8b6b-2ee653f980df`. Prepare reviewed commits for both
repositories and confirm the paired Worker deployment and final legacy producer before freezing.

The provisional cutover window is December 7–11, Madrid time, starting after a successful
December 7 legacy refresh on the reviewed revision. The history guard accepted a Monday freeze
for a Friday collector run and rejected a freeze from the preceding Sunday. Refresh the
budget estimate and verify match coverage for the planned interval before pausing the legacy
updater. Recalculate the catch-up budget from the final frozen data before applying it.

## Finish hidden historical staging

Resume only the same immutable package through the existing bounded importer:

```powershell
.venv\Scripts\python.exe -B -m cloudflare.stage_production_import --package $package --apply
```

The D1 server's UTC date controls the allowance; retries do not renew it. Respect durable attempt
reservations, the storage/recovery reserve and actual write metadata. Stop on a blocked state,
unknown metadata, changed rows, unexpected ownership or an unresolved receipt. Do not clear
receipts, edit counters or rebuild the import under the same identity to continue sooner.

Before catch-up can write remotely, require `nextBatch == totalBatches`, exact per-table counts,
matching batch/attempt receipts, no pending reservation and no blocked state. Recheck foreign
keys, source-file restoration, public-part hashes/receipts and the real immutable ranking files.
Verify that all WTARG acceptance/current pointers are still absent and the other sites remain
available. The complete local rehearsal cannot substitute for these final remote checks.

## Capture the final legacy state

The legacy updater continues during the multi-day initial load. Its later matches and observations
must be included even if they have left the providers' recent-fetch windows.

1. At the approved cutover window, pause new starts of the legacy `Refresh and Deploy` workflow
   and let its in-flight run finish. Keep the existing deployed website available.
2. Freeze the final validated `data-state` commit, its commit/tree identity and its recorded
   `Source revision: <40-hex SHA>`. Verify the producing workflow succeeded and was promotable.
   `main` data or a mutable local working tree alone is not equivalent evidence.
3. Resolve reviewed Git-authored overlays against that exact source revision. Apply the explicit
   AO inventory transition and any approved per-record identity patch in an isolated directory.
   Record the resulting complete source fingerprint and the actual reviewed code/contracts.
4. If source bytes or authored inputs change after the freeze, prepare a new catch-up plan.
   Never silently accept a different snapshot under the old plan identity.

Do not set `WTARG_CLOUDFLARE_ENABLED=false` as an unqualified pause after cutover: that variable
also permits the legacy workflow to run. Control workflow enablement explicitly so two updater
paths cannot become active together.

## Reconcile the fresh generation

Use the completed staged baseline and its original normalization timestamp for the before model.
Apply its accepted canonical-key overrides first. Normalize the frozen fresh sources with the same
timestamp, then reconcile exact provider IDs into the existing stable SQL keys. Similar player
names are not permission to merge identities.

The plan must preserve permanent match history, source provenance, all WTA ranking weeks, nullable
ranking points and completed frozen metrics. A missing old permanent row is not an automatic
deletion. Active lists, calendar changes and retired configuration require their existing explicit
retirement rules. WTN observations and profile eligibility remain singles-only, and keep their
original observation dates. Retain pending GM work and independently verified WTN recovery data.

Apply changed canonical rows only through a bounded, quota-aware administrative catch-up path
with exact before-images, atomic data/receipt updates and a reverse-order undo journal. It must
prove the current rows still equal its before model before each change. If the plan exceeds the
allowance, keep it hidden and spread it across later allowances; do not raise the budget or change
plans without review. Retain the before/after models and reversible plan separately from temporary
collector journals that may later be cleaned.

Render the public projections from that same fresh source generation and reviewed frontend code.
Publish and verify any changed ranking bundle first. Stage every new public/source part, verify
the complete hashes and retain the prior recovery generation. Recheck the source freeze, canonical
keys, normalization result, website application version, foreign keys and quota/storage evidence
before accepting anything.

**The first publication still needs a separate reviewed administrative operation.** The normal
collector `claim` requires an already accepted source checkpoint and enabled collection;
`collector_runner --seed-data` does not bootstrap one. The historical staging adapter deliberately
refuses acceptance pointers. Neither command is an initial catch-up or activation shortcut.

The private `stage_catchup` and `cutover_release` tools implement the administrative path described
above; their production execution has not been authorized or rehearsed against live D1. Do not
execute the old package's `acceptance-plan.json` directly. First acceptance atomically installs the
fresh accepted marker and matching `wtarg:read_current` plus `wtarg:source_current`, with the exact
verified source/public manifests already staged. Constraint-backed guards fence the expected
unaccepted state; a zero-row update alone is not treated as transaction failure.

## Activate only the verified generation

1. Deploy the reviewed shared Worker code/configuration with collection still disabled. Confirm
   the existing Haute Cadence and Tracker routes continue working.
2. Perform the guarded first acceptance above only after all catch-up checks pass. Confirm the
   public manifest and private checkpoint identify the same fresh source generation and every
   part is readable. Do not enable collection to manufacture a missing checkpoint.
3. With the legacy workflow still explicitly paused, enable the approved Worker and repository
   collection gates together. Verify one real collector run, its pacing, saved checkpoint,
   publication outcome and recovery evidence before treating the new collector as operational.
4. Publish the matching website through the manual workflow in [WEBSITE.md](WEBSITE.md). Verify
   API loading, static fallback, historical views, current selections, Refresh progress and the
   shared two-minute cooldown. ITF collection keeps its two-hour interval.
5. Keep the old site artifact, final legacy snapshot and complete recovery evidence until the new
   path is accepted. Retire the old workflow only after review; never delete the retained history.

## Recovery before first acceptance

Leave the live website and legacy updater unchanged while investigating. Stop new staging/catch-up
requests; preserve hidden rows, receipts and consumed reservations. A later run can verify receipts
and resume the same immutable package. If a catch-up transaction has changed canonical rows but is
not accepted, restore those exact changes in reverse journal order and verify every current
after-image before undoing it. Refuse an independently changed row rather than overwriting it.

Do not delete staged rows or restore the shared database just to make the namespace empty. Do not
switch any acceptance/current pointer as a substitute for undoing an interrupted canonical update.

## Recovery after acceptance

First pause new collector workflow starts and website publication dispatches. Inspect the active
job and lease. Let an in-flight job finish or complete its normal repair before changing accepted
generations. The existing `/rollback` operation repairs an **uncommitted** collector job in the
`repairing` phase; it is not a post-commit rollback endpoint. Repair claims may require collection
to remain temporarily permitted while automatic starts are paused. Disable collection once repair
is complete and no live mutation lease remains.

Record the exact current read/source pointer bytes, accepted manifest hashes, canonical state and
last successful job before choosing a recovery target. Validate the retained `wtarg:read_previous`
and `wtarg:source_previous` as a pair: their manifests must agree on `sourceVersion`, all required
parts/ranking files must remain readable, and the website code must match the target application
version. Current/previous names alone do not prove those conditions.

Switching old public/source pointers while leaving newer canonical SQL in place is unsafe: the
next normalized update would use the wrong before-images. Either prove the canonical generations
are identical or use a reviewed reversible delta to restore the matching SQL state first, with
fenced writes, complete undo evidence and verification. Then switch both pointers atomically only
if the current generation still equals the one inspected. Restore the matching approved website
artifact when its application version differs. Preserve independent verified singles WTN evidence
for reconciliation rather than replacing it with a newer fetch timestamp.

`stage_catchup --rollback` can reverse the exact unchanged generation accepted by this cutover.
It refuses a newer saved generation or independently changed rows. It restores matching canonical
SQL before switching the paired pointers, and removes only its own accepted marker when returning
to the initial unaccepted baseline. Restoring the matching deployed website artifact remains a
separate rollout operation. If SQL compatibility, target files or undo evidence cannot be proved,
keep collection/publication paused and retain the current accepted data for diagnosis. Re-enabling
the old updater also requires reconciling its final data baseline; stale Git data must not overwrite
newly accepted history.
