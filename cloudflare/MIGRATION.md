# WTARG shared Cloudflare data migration

Status: Steps 1–5 are implemented locally, including the read API, website adapter, authenticated
collector and Refresh queue. The standalone ranking files are published and verified, with GitHub
publishing credentials configured. The additive WTARG schema and the complete historical
baseline are staged in D1. Production activation and scheduled uploads await catch-up and cutover
validation. The existing updater, Worker and website continue serving the current release.
The local storage follow-up adds unchanged-part reuse, mandatory cleanup and capacity checks before
new saves. Live collection and production rollout still require their own validation.
WTA rankings now use immutable static JSON and lossless recovery files, with daily current-week
checks and only week metadata in D1. See [RANKING_FILES.md](RANKING_FILES.md).
Remote staging completed all 1,213 historical batches on 2026-12-01. Read-only verification
confirmed 274,753 canonical rows, 234 supporting snapshots and all batch receipts. The final
load reserved 38,259 of the 80,000-write daily allowance. Fresh catch-up remains pending.
See [PRODUCTION_IMPORT.md](PRODUCTION_IMPORT.md).
See [COLLECTION.md](COLLECTION.md) for collection, recovery, budgets and the collector-enabled preview.
See [READ_API.md](READ_API.md) for the accepted-release contract, opt-in behavior and browser preview.
The independent website-code build and gated manual Pages workflow are prepared in
[WEBSITE.md](WEBSITE.md); they do not wait for daily historical import allowances to be tested locally.
The active checkpoint now has an explicit 46-file inventory; legacy 48-file checkpoints remain
readable, including the retired AO race documents. The immutable historical import is unchanged.
GitHub's collector secret and API address are configured. The matching Worker secret is staged
in an undeployed version, with the active deployment and collection gates unchanged. Fresh catch-up
planning, resumable administrative catch-up, first acceptance, exact rollback and their remaining
production requirements are described in [CUTOVER.md](CUTOVER.md). Those tools are implemented
locally; no live cutover operation has run.
The Step 3 import/restore/publication rehearsal results are described in
[IMPORT_REHEARSAL.md](IMPORT_REHEARSAL.md).
See [COLLECTOR_PILOT.md](COLLECTOR_PILOT.md) for the measured results and recommended collector split.
The feasibility pilot used an isolated remote development preview. The later hidden D1 import does
not deploy the production Worker/site or replace the current update workflow.

## Agreed decisions

- Active ITF match/draw updates stay on the current two-hour interval.
- Use a free-first design. Discuss costs before enabling a paid plan or service.
- Reuse the existing shared Cloudflare database and compatible WTA source caches. Keep the existing
  Haute Cadence and WTA Tracker tables and routes operational.
- Keep public hosting and collector execution separate from the choice of data storage. The pilot
  supports retaining the working ITF browser/PDF collectors; a full Cloudflare port needs further parity testing.
- Historical rankings, matches, frozen tournament metrics, canonical identities, and authored data
  survive the migration. An active-view retention rule must not delete those archives.

## Step boundaries

1. **Schema and import specification:** additive draft DDL, complete source mapping,
   repeatable inventory/storage assessment, import order, invariants, and quota estimates.
2. **Collector feasibility:** test actual Cloudflare requests and PDF/browser parity, measure provider
   calls and available runtime timings. [Pilot results](COLLECTOR_PILOT.md) support retaining the
   native PDF/browser collectors; actual billed Worker CPU/managed browser time remain unverified.
3. **Import rehearsal:** build the complete verified baseline and archive artifacts, reconcile all
   domains, and rehearse resumable publication/rollback without touching production. See the
   [local rehearsal and its measured limits](IMPORT_REHEARSAL.md).
4. **Read API and website adapter:** compare read-only API output with the existing static views,
   then migrate sections gradually with loading/error/stale states.
5. **Collection and refresh:** replace individual collectors only after parity; enable bounded jobs,
   progress, cooldowns, provider pacing and alerts.
6. **Publication after review:** publish the approved baseline/backend/client in dependency order;
   retire old data commits and scheduled generation only after validation.

## Files and local commands

`schema.sql` defines 19 new `wtarg_*` tables. It does not modify or create the existing shared
`wta_*` or Tracker `entry_*` tables. It is a draft contract, not an instruction to run remote SQL.

`import-map.json` classifies every current `data/` input, including all CSV/JSON caches and authored
documents. It names destinations, transform modes, retention and rules that an eventual importer
must enforce. An added, removed or changed source must be reviewed rather than silently omitted.

From the repository root, use the project's locked environment:

```powershell
.venv\Scripts\python.exe -B -m cloudflare.assess_import
```

The assessment writes its report under ignored `cloudflare/.local/`. Input data remains read-only.
The report identifies its measured tables and omissions: a partial sizing exercise is not a verified
complete import. The default recent-ranking window is an **eight-week sizing scenario**, not a final
retention decision. Every deadline and historical feature must still have its required ranking dates.

Source fingerprints before and after assessment establish whether the measurement used stable inputs.
Use the report's source and schema hashes when comparing rehearsals. Local SQLite page counts are
capacity evidence; actual D1 billing and CPU limits need a later Cloudflare measurement.

## Shared and WTARG-owned storage

The shared backend source currently lives in `../wta-tracker/cloudflare/`. Do not copy its Worker or
shared schema into a second independently maintained backend.

| Existing table | WTARG relationship |
| --- | --- |
| `wta_players` | WTA provider/profile projection, linked by verified WTA source ID; not the complete canonical identity registry. |
| `wta_titles` | Authoritative WTA title records, retained independently of active events. |
| `wta_snapshots` | Namespaced source caches, protected configuration, derived feeds, manifest/version metadata and bounded run summaries. |
| `wta_refresh_state` | Existing supported WTA jobs only; do not insert ITF/WTARG job kinds into its current scheduler. |
| Tracker `entry_*` tables | Keep their four-week view and coordination untouched during WTARG migration. |

Use `wtarg_jobs` and `wtarg_source_state` for the broader collection model. Source state owns shared
provider pacing/backoff, so separate invocations cannot bypass the ITF request budget. Shared WTA
fetches should supply all consumers, with separate visibility rules and payload formats.

The new table groups are:

| Tables | Contract |
| --- | --- |
| `wtarg_players`, `wtarg_player_ids`, `wtarg_player_aliases` | Stable canonical identity, provider IDs and aliases; ambiguous aliases remain ambiguous. |
| `wtarg_ranking_weeks`, `wtarg_rankings` | WTA publication state/checksums and immutable weekly-file pointers; ITF ranking rows. No duplicate WTA per-player SQL rows. |
| `wtarg_tournaments`, `wtarg_tournament_sources` | Edition identity, provider mappings, source metadata and calculation-relevant draw sizes. |
| `wtarg_matches`, `wtarg_match_participants` | Permanent source-keyed results and ordered sides, including doubles and unresolved original labels. |
| `wtarg_entry_lists`, `wtarg_entries`, `wtarg_entry_changes` | List versions, publication/coverage state, MD/Q/ALT rows, baselines and change evidence. |
| `wtarg_draws` | Complete per-draw/version brackets, including week offsets for multiweek ITF events. |
| `wtarg_player_wtn`, `wtarg_draw_wtn` | Provider-keyed latest singles observations and roster-bound evidence. |
| `wtarg_tournament_metrics` | Ranking strength and WTN GM with roster hash, formula/coverage/completion state. |
| `wtarg_calendar_changes` | The existing three-day calendar-change view. |
| `wtarg_jobs`, `wtarg_source_state` | Resumable jobs and provider/endpoint collection coordination. |

## Import and identity rules

Use `canonical_data.py` as the semantic key authority. Its actual ITF match key includes tournament
identity and season as well as match ID; an older prose description saying match ID alone is obsolete.
Keep raw event keys and verified crosswalks when translating WTA URLs, ITF tournament keys and numeric
ITF event IDs. Reused IDs, renamed events and multiweek draw offsets require explicit reconciliation.

Source IDs do not imply that an entrant already belongs to the canonical registry. Current inputs
include valid unregistered ITF players and blank-ID placeholder entries such as Special Exempt slots.
Store their provider IDs, observed names and source row/slot keys with nullable canonical references.
Do not drop them, invent a canonical player or collapse distinct placeholders to satisfy a foreign key.

Canonical player aliases allow cross-player ambiguity. A known source ID is authoritative; a name
match is usable only under the existing unambiguous resolution rules. Keep country/DOB evidence and
presentation names separately from identity labels. Do not infer an exact birthday from a birth year.

WTA ranking records retain observed name, country, DOB, numeric rank and **nullable** points.
The existing canonical helper interprets a blank point value as zero; the migration must preserve
the raw blank as null and prove presentation/calculation parity instead of silently changing history.
Historical weeks import as historical/imported state, not as invented `confirmed_changed` publications.
Retain the actual current `confirmed_changed` / `confirmed_frozen` status and Monday 10:00 Madrid rule.
Name-only ITF ranking rows keep their rank label and unresolved source-row identity.

Match records retain every original CSV field in addition to indexed keys. Side records can preserve
an unresolved team label; only verified player IDs/names may be expanded into individual doubles
participants. Source-key uniqueness prevents duplicate imports while preserving distinct matches.
Manual rows retain protected provenance and must not be overwritten by automatic upserts.

## Operational and WTN semantics

- Expand the existing compact entry/calendar/draw formats using their versioned codecs before
  normalizing. Positional rows must not be interpreted with guessed field orders.
- WTARG list visibility, MAIN/QUAL/ALT fields, priorities and deadlines differ from Tracker. Reuse
  provider responses without substituting Tracker's narrower view or withdrawal comparison rules.
- Only a verified complete list can establish an absence. Preserve qualifying-draw closure rules
  and ITF provider-dated withdrawal classifications. A missing/blocked list is not a mass withdrawal.
- Preserve date-only historical withdrawal evidence as date-only; do not manufacture detection times.
- Preserve morning/noon Madrid polling attempts and first-seen publication markers, including failed
  attempts that consume an existing polling window. Durable first-consumption markers live in
  `wtarg_source_state` independently of list versions; entry headers copy them. A content revision
  or reread of an old list cannot renew an old WTN observation.
- WTN data and lookup eligibility are singles-only. Doubles records never create profile work.
- `observed_on` is the value's observation date. Modern `retrieved_at` values describe fetch instants,
  but legacy profile records can contain only a date there and omit `observed_on`. For a verified
  legacy **profile** observation, use that existing date as the normalized observation date, preserve
  its original field/precision in the payload, and do not invent a midnight timestamp. Entry-list
  observations must use publication evidence, never a fetch-date fallback. Failed checks retain the
  last valid value without renewing its observation or validity.
- Reuse WTN through day five; previous-week singles participation controls when stale profiles
  become eligible. Preserve previous-week rosters beyond active draw retirement.
- Pending/provisional GM values retain status and coverage; missing qualifiers remain pending.
  Freeze a complete GM only against the corresponding roster hash. Pending editions remain queued
  even after leaving the displayed calendar.
- Keep verified profile observations separately recoverable if another logical update is rejected.

Retain success/degraded/partial/failed outcomes and alert details, including each affected player's
profile link and failure reason. The existing GitHub email integration and Google Apps Script visit
analytics stay in place at this step; no new email or analytics service is introduced.

## Configuration, derived data and source caches

Point schedules/history, captains, national-team order, manual calendar additions, Grand Slam settings
and Olympic mappings remain Git-authored inputs. AO27 race documents are retired from the active
inventory; their exact historical bytes remain in Git and the immutable legacy checkpoint. The
collector restores old checkpoints before retiring those files only from its isolated working copy.
Publish reviewed configuration
as nonexpiring, versioned `wta_snapshots` documents with a `wtarg:` namespace. Public Refresh accepts
no configuration payload. Automatic collectors have no authority to replace authored corrections.

Planner scenarios stored in browser/URL state do not need a server-side user-plan table. Planner,
Milestones, points, GS cutoffs, Schedule and presentation bundles are projections of accepted inputs.
Invalidate/rebuild them by input versions, rather than fetching the providers again for each feature.

Raw source caches and diagnostics have bounded retention and must fit the shared row guard.
Split large caches by event/page/draw. In particular, the complete withdrawal file and alias directory
cannot be inserted as one D1 JSON row. Never store provider error HTML as a successful source cache.

## Import sequence and publication

1. Freeze/fingerprint all inputs and the schema. Retain original files as the recovery baseline.
2. Create only the additive draft tables in a temporary local database; enable and check foreign keys.
3. Load canonical identities, provider IDs and aliases without new name-based merges.
4. Load the edition catalog and source crosswalks. Report unresolved event mappings explicitly.
5. Load source-keyed match history/side records and ranking-week metadata; generate archival ranking
   artifacts and load only the agreed D1 working set in the free-first scenario.
6. Import protected configuration, metrics, source-only WTN observations and required roster evidence.
7. Reconcile active list/draw versions, baselines, first-publication markers and operational metadata.
   Source caches can be rebuilt; completed/pending metric evidence and publication markers cannot.
8. Reconcile counts, unique keys, checksums, source-row fields, foreign keys and every legacy view.
9. Publish a manifest naming only accepted versions, in the same logical transaction as the final
   completeness/status checks. Unfinished staging versions are never public.

This is not one transaction containing millions of rows. A later importer must use resumable,
content-addressed batches with an explicit import ID and recorded progress. Repeating a completed
batch must not duplicate rows or change manual provenance. It must refuse different data under the
same source hash and keep unfinished imports unpublished. Do not carry old Python leases into D1.

Current list/draw tables support versions so incomplete replacement data can coexist with the last
accepted version. Historical rows do not need a full copy for each refresh. Small manifests and
derived/source documents use the existing shared snapshot table; their namespace and revision must
be explicit. Snapshot schema and source provenance need validation at the actual ingestion boundary.

Rollback must keep WTARG's source checkpoint, canonical SQL, public release and website code
compatible. A pointer switch alone cannot undo changed canonical rows. The normal collector rollback
repairs an uncommitted job; the separate `stage_catchup --rollback` tool reverses only the exact
unchanged generation accepted by this migration, with matching canonical data and pointer guards. See
[CUTOVER.md](CUTOVER.md). Restoring the entire shared D1 database would also rewind Haute Cadence
and Tracker, so it is not the default WTARG rollback.

## Capacity and free-first import budget

The assessment must distinguish:

- raw input bytes from actual SQLite pages/indexes;
- measured populated tables from still-unpopulated operational data;
- the recent-ranking sizing scenario from the optional full-ranking scenario;
- SQL rows inserted from a planning estimate of billed writes, including indexes;
- import writes from ongoing activity already consumed by the other two sites.

Current planning limits, verified on 2026-11-13, are 500 MB per D1 Free database, 5 million rows read
and 100,000 rows written daily across the account, and a 2,000,000-byte row/string limit. The shared
backend deliberately uses a lower 1,900,000-byte payload guard. Indexes count toward storage and can
add billed writes. A local estimate is not a Cloudflare billing measurement.

Use an initial **60,000 estimated import writes/day** planning budget, leaving 40,000 of the free
allowance for ongoing activity. This is a reserve assumption, not a verified account usage limit;
measure actual activity and reduce/pause imports if the remaining budget is smaller. Deletes and
cleanup also consume writes. Remote staging requires explicit `--initialize`/`--apply` commands;
no tool automatically upgrades a plan, schedules continuation or enables the migrated site.

The current free-first layout is immutable historical/current ranking JSON served from a dedicated
Cloudflare Pages dataset, with WTA week metadata in D1. Store the original CSV columns,
including missing values, in each archive contract. Week indexes point to content-hashed files;
archive generations and manifest references must change coherently. Replaced archive versions stay
available until old clients/rollback no longer reference them. Later movement of a live week into
the archive requires a validated archive release before its D1 rows can be pruned.

Full-D1 history would require a different measured storage design or a separately approved paid plan:
the current draft exceeds the free database size. Staging its import across days cannot solve that
storage limit. Source rows must not be lost merely to fit a free quota. R2, managed browser services
and other paid features are not enabled here.

### Local assessment results, 2026-11-13

The report at `.local/assessment.json` covers **48 source files / 155,870,059 input bytes**.
Their before/after SHA-256 fingerprints match. The schema/map hashes are recorded in the report.
The assessment populated eight of the nineteen tables with canonical identities, source-keyed match
history, tournament editions referenced by those matches, and the selected WTA ranking weeks.

| Scenario | Measured SQLite bytes, including indexes | Data rows | Modeled writes including indexes | Import allowances at 60,000/day |
| --- | ---: | ---: | ---: | ---: |
| Eight recent ranking weeks plus identity/match core | 76,677,120 | 195,140 | 482,268 | 9+ |
| All ranking history plus the same core | 663,613,440 | 2,566,351 | 9,960,305 | 167+ |

These are import-sizing scenarios, not a remote import schedule or measured billing. The index-write
model deliberately counts every row against each secondary/unique index, including partial indexes;
actual usage must be measured. The eleven empty tables, shared snapshots, retries, DDL, publication
work and ongoing usage by the existing sites are not included in those write totals.

The remaining 36 inputs occupy 11,652,807 source bytes. A provisional allowance of three times those
bytes plus 16 MiB gives **51,735,637 additional bytes** for normalization, configuration, caches and
staging. Adding that unverified allowance gives 128,412,757 bytes for the recent scenario and
715,349,077 for full history, **before the existing shared database**. This multiplier is a planning
assumption, not proof that all remaining normalized rows fit.

The full-history scenario already exceeds the free per-database size before these additions. Keep
historical global rankings in immutable static archives for the free-first design. The modeled
archive contains **2,277 weekly files / 131,861,248 bytes**, with the largest file only 91,900 bytes.
That is below the current asset count/individual-size limits for one generation; an actual release
must also account for other assets and retained rollback generations. This earlier assessment only computes
the archive sizes/checksums; it does not generate or upload the release files.

Data integrity findings to reconcile during the complete import rehearsal:

- All **2,381,371 ranking rows** remain accounted for, including **639,719 missing point values**
  preserved as null. There are 13,428 canonical players and 20 ambiguous name keys.
- All **42,344 matches** fit their source keys; 175 are recognized doubles. The 85,038 participant
  rows include 3,145 unresolved participants whose original labels/IDs remain stored.
- Of 3,229 current entry rows, 2,073 do not resolve to a canonical player and 42 have no provider ID.
  Preserve source-only players and distinct placeholder slots instead of dropping or guessing them.
- Of 3,367 WTN records, 2,049 ITF IDs are outside the canonical registry. Retain these records, the
  3,510 roster observations and the three explicit negative observations independently of resolution.
- Withdrawal inputs contain 9,145 changes and 42,423 last-seen baseline rows across 175 editions.
  ITF rankings contain 1,569 rows across 31 weeks. These counts are inventoried, not yet imported.

The focused schema/assessment checks and existing canonical-data checks pass: 26 tests. Ruff passes
for all four new Python files. No production D1 compatibility, collector CPU, browser/PDF collection
or live account quota usage has been measured in this step.

Official references:

- [D1 pricing and row-write accounting](https://developers.cloudflare.com/d1/platform/pricing/)
- [D1 size, row and query limits](https://developers.cloudflare.com/d1/platform/limits/)
- [Static Assets billing](https://developers.cloudflare.com/workers/static-assets/billing-and-limitations/)
- [Worker CPU/request limits](https://developers.cloudflare.com/workers/platform/limits/)
- [Managed browser pricing](https://developers.cloudflare.com/browser-run/pricing/)

## Decisions deferred until measurement/pilot

- Exact recent/deadline ranking coverage and archive release strategy.
- Actual free-quota import reserve and batch size, based on measured existing usage.
- Source pacing and WTN profile budget; the present 40-profile cap is evidence to discuss, not an
  instruction to make 40 requests per visitor or per Worker stage.
- Collector execution for ITF sessions and complete WTA PDF draws.
- Whether old withdrawal observations need a permanent searchable archive beyond the recovery copy.
- Exact cutoff buffers for active entries/raw caches while pending WTN/metrics still require evidence.

These decisions do not change the approved two-hour active ITF interval or authorize costs/publication.
