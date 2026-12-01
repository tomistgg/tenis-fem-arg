# WTARG local import rehearsal

Step 3 builds a complete offline baseline from a stable source snapshot. It does not contact
providers, connect to Cloudflare, change the live sites, or publish a Git release.
The source-table import covers the 48 CSV/JSON inputs; images and static flags remain in the
existing static-asset workflow.

The first two migration steps are described in [MIGRATION.md](MIGRATION.md) and
[COLLECTOR_PILOT.md](COLLECTOR_PILOT.md). This rehearsal keeps the existing collector outputs as
the recovery baseline; it does not replace the browser/PDF collectors.

## Run and resume

From the repository root, using the locked environment:

```powershell
.venv\Scripts\python.exe -B -m cloudflare.rehearse_import --verify-views
```

The command freezes current `data/`, builds the archives/database, restores every source input,
compares source contents/order, renders both input trees offline and exercises publication/rollback
inside the local database. All artifacts stay below ignored `cloudflare/.local/`.

For an explicit frozen snapshot or a deliberate interruption:

```powershell
.venv\Scripts\python.exe -B -m cloudflare.rehearse_import `
  --snapshot <cloudflare/.local/step3-sources/source-hash> --stop-after-batches 2

.venv\Scripts\python.exe -B -m cloudflare.rehearse_import `
  --snapshot <the-same-snapshot> --verify-views
```

The interruption exits before publication. Run again with the same snapshot/code/policy to resume.
The default command freezes the current workspace, so use the explicit snapshot when resuming
after a later Git/data update. Existing snapshot manifests record the source revision, timestamp,
file hashes and byte counts. They reject changed bytes under an existing content identity.

`--recent-weeks 8` is the default **rehearsal working-set scenario**, not an approved production
deletion policy. Required active MD/Q deadline dates and ranking publication dates are added to
that working set. All historical weeks remain in archives; the rehearsal deletes no source history.

## Artifacts

Each import has a content identity derived from source hashes, schema/import code hashes and the
working-set policy. Changing a source or transform creates a different rehearsal directory.

| Artifact | Purpose |
| --- | --- |
| `step3-sources/<source-hash>/data/` | Exact original recovery copy, with all CSV/JSON bytes and authored data. |
| `step3-sources/<source-hash>/manifest.json` | Source revision, frozen instant, hashes and byte counts. |
| `step3-imports/<import-id>/baseline.sqlite` | Nineteen WTARG tables plus the existing shared/Tracker schemas and local sentinel records. |
| `import-manifest.json` | Contract hashes, source pointer, working-set policy and normalization counts. |
| `rankings/<week>-<sha256>.json` | Immutable, complete weekly ranking archives. |
| `ranking-index.json` | Archive hashes, sizes, counts, source partitions and working/publication week selection. |
| `restored-data/` | Inputs reconstructed from imported snapshots, normalized match rows/order indexes and ranking archives. |
| `reconciliation.json` | Table counts, source comparisons, warnings, actual local storage and verification results. |
| `views.json`, `view-renders/` | Offline website comparison, generated-file hashes and isolated render logs. |
| `cloudflare/.local/step3-latest.json` | Pointer to the most recent reconciled baseline. |

These are local artifacts, not files to commit or a remote SQL upload. The shared schema is read
from the existing `../wta-tracker/cloudflare/` source rather than copied into a second backend.

## Data integrity rules

- Canonical players/source IDs/aliases and source-keyed match history use the existing canonical
  key implementation. Unknown entrants and WTN IDs retain nullable canonical references. Ambiguous
  aliases never merge people.
- Ranking archives retain every row, observed identity label and unknown point value. Sparse
  `raw_overrides` retain any original numeric spelling needed to restore the CSV fields exactly.
  Recent/deadline weeks and all saved ITF ranking weeks are queryable in SQLite; historical global
  weeks remain addressable through immutable archive pointers.
- Match payloads retain every source CSV field. Separate order indexes restore original row order,
  including stable ties and manual corrections; primary-key order is not a replacement for source order.
- Non-core inputs, including authored configuration, are also preserved in bounded, namespaced
  shared snapshots. Raw chunks preserve exact bytes, compact formats, semicolon-delimited national
  team CSV and unknown fields. Normalized rows support subsequent APIs; compatibility snapshots
  provide a lossless transition/recovery path, not a claim that future SQL projections are verified.
- Main/qualifying/alternate entries and repeated blank-ID placeholders remain distinct. Missing
  historical list coverage stays unproven; import does not turn it into permission to infer withdrawals.
- Latest singles WTN dates, negative checks, nested observations, first-consumption markers and
  previous-week rosters remain separate evidence. Only legacy profile observations can use the
  documented date-only `retrieved_at` fallback. Doubles do not create WTN work.
- Complete GM values keep their original hash/coverage; pending values stay pending. A retained
  historical GM is not described as independently recomputed when its original full roster is absent.
- Edition evidence without an unambiguous provider/season crosswalk receives an explicit legacy
  identity with its original metadata. It is preserved and reported instead of joined by a guessed name.
  Those crosswalk warnings remain work for normalized API queries in Step 4.
- Import jobs carry no old process leases. Pending GM work is waiting and cannot run until a later
  scheduler explicitly supports it.

## Atomic batches and publication

Each batch has at most 250 records and normally at most 1 MB of serialized data. A single larger
record remains subject to the shared 1.9 MB JSON guard. Inserts use bound parameters; there are no
giant generated SQL literals. A batch's data rows and completion/hash marker commit together.

Completed batches with identical content are skipped. Different content under an existing batch
identity is rejected. Duplicate primary keys, invalid payloads, changed source contracts, missing
source mappings and foreign-key violations fail the rehearsal. An interrupted baseline remains
unpublished and can resume without dropping/reinserting successful batches.

After table/field/source reconciliation, two fresh, separate processes render the frozen and restored
inputs with fixed clocks and isolated runtime paths. Network attempts are denied, including swallowed
attempts. Every generated file is compared by SHA-256, including the main app, feature data, history,
identity and historical ranking bundles.

Only a passing render comparison permits the local publication exercise. It switches the WTARG
manifest to the accepted baseline, rolls back to the previous pointer, repeats, and leaves the prior
pointer restored. It checks shared/Tracker sentinels throughout. This is a **baseline publication
rehearsal**, not a design for undoing arbitrary future in-place player/history edits or restoring the
entire shared production database. No other application's publication is rewound.

The report distinguishes inserted/skipped batches and counts index writes using the Step 1 planning
model. Local SQLite bytes are measured; D1 billing, current shared-database size, remote import batch
performance and production quota usage remain unmeasured. Paid services are not enabled.

## Limits and next step

Source/legacy-output parity verifies preservation of this frozen baseline. It does not verify a new
read API, browser interaction, provider completeness, every ambiguous historical event join or
future collector output. Step 4 must compare those API projections section by section before the
website changes. Step 6 still requires publication review.

## Measured baseline, 2026-11-14

Status: the final local rehearsal passed. The current artifact pointer is
[`cloudflare/.local/step3-latest.json`](.local/step3-latest.json); its `output` directory contains
the verified `reconciliation.json`, `views.json` and the interruption/resume evidence in `resume-run.json`.
The final import identity is `36fdd714a8d07858ab236087d585e21c0afbd9a2bb86fda688f2ed9ceb8b7a28`.

The rehearsal uses source revision `b88c8bf17b4d6e0ae1a95a6e3ac1dc938e46eb3f`, including the later
authored race changes. The frozen source identity is
`19d4d45a88836d2b713f7d8dd7f4f51b32394b1b30f3609c4d2bc25107822323`:
48 files / 157,038,204 bytes. It is a point-in-time baseline, not a promise that the workspace or
provider results will stop changing while a later import is reviewed.

The measured local database is **143,962,112 bytes**, containing **287,755 imported data records**
in total: records in all nineteen WTARG tables plus 522 compatibility/order/index snapshots in
the shared table. Additional batch-journal markers are counted separately. Existing shared/Tracker records
in this isolated test are sentinels, not a production database download.

| Domain | Reconciled count |
| --- | ---: |
| Canonical players / provider IDs / aliases | 13,428 / 21,122 / 15,088 |
| Tournament evidence editions / source crosswalk rows | 12,148 / 8,230 |
| Permanent matches / participant rows | 42,346 / 85,042 |
| Entry lists / entries | 36 / 7,029 |
| Withdrawals / last-seen baselines | 9,456 / 46,505 |
| Latest WTN rows / retained nested observations | 3,367 / 3,510 |
| Draw versions / roster-bound WTN evidence rows | 44 / 1,195 |
| Ranking-strength metrics / frozen complete GM / pending GM | 402 / 111 / 12 |
| ITF ranking weeks / rows | 31 / 1,569 |
| Calendar changes / waiting jobs | 8 / 12 |

All **2,381,371 WTA ranking rows** remain in **2,277 immutable weekly archives**, totaling
131,861,255 bytes. The SQL working set contains 12,429 WTA rows across eight weeks plus the 1,569
saved ITF rows. Required active MD/Q dates (2026-10-19, 10-26, 11-02 and 11-09) are covered; historical
features retain all weeks through the archive. All 639,719 historical missing point values stay null.

Restoring through the database/order indexes/archives reproduces all 48 source inputs with equal
fields, content and order. Thirty-nine also match byte-for-byte; the other nine CSVs differ only in
serialization, with every parsed field and row order checked. The recovery snapshot retains the
original bytes for all 48. All 74 generated website files match by SHA-256, including 44 yearly
ranking bundles and the latest bundle, with no source changes or network attempts during rendering.

The actual interruption/resume run skipped two completed batches and inserted the remaining
1,185. The subsequent no-op run skipped all 1,187 batches and inserted none. Local publication,
rollback and reactivation were exercised and the original publication pointer was restored;
the baseline remains unpublished. Foreign-key, SQLite integrity, per-row field and shared-record
checks passed.

Important retained uncertainties:

- 2,434 edition crosswalks remain explicit legacy identities, predominantly old draw-size metadata
  without provider IDs. They are not silently name-merged. Normalized joins must resolve/handle them
  explicitly in Step 4.
- 4,286 entry rows and 2,049 WTN IDs lack canonical registry matches; their observed source IDs,
  labels, values and payloads are preserved.
- All 36 imported entry lists lack saved proof of complete provider coverage. Their normalized
  completeness flag remains false, so absence cannot establish a withdrawal.
- Historical GM values/hash/coverage are preserved, while missing original rosters prevent
  independent recomputation of every old metric. Twelve pending metrics remain waiting.

The planning model including data, import journals and index entries is **734,222 writes**, or
**13 daily allowances at the provisional 60,000-write import reserve**. This is not measured D1
billing or a promised import duration. The rest of the live account's workload and storage must be
measured before a remote import; this rehearsal authorizes no paid service.

Verification: 95 focused Python tests and 36 subtests pass, covering the new import/snapshot modules
and existing canonical/parser contracts. Ruff passes on all changed Python files. The snapshot
content identity is checked before import, and changed source/code during rendering prevents local
publication. The generated-site comparison verifies baseline preservation; the future API and actual
browser interactions remain Step 4 work.
