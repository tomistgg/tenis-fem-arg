# Shared data backend

The Worker source now includes shared collection and read/refresh routes using the existing
`ENTRY_LISTS_DB` binding and `shared-schema.sql`. The shared schema and reviewed baseline were imported
and the Worker deployed on 2026-11-12. Haute Cadence uses these saved feeds and shared refresh jobs.

## Routes

| Read | Refresh | Saved content |
| --- | --- | --- |
| `GET /data/players` | `POST /data/players/refresh` | Player directory, ranking date, names, career bests, and derived title statistics. |
| `GET /data/calendar` | `POST /data/calendar/refresh` | Merged calendar preserving ITF/custom rows while updating WTA events. |
| `GET /data/results` | `POST /data/results/refresh` | Completed singles matches from the rolling last 24 hours. |
| `GET /data/draws` | `POST /data/draws/refresh` | Active singles knockout brackets. |
| `GET /data/champions` | `POST /data/champions/refresh` | Saved singles champions and coverage metadata. |
| `GET /data/players/{id}/form` | `POST /data/players/{id}/form/refresh` | Ten form slots from singles history and current tournament matches. |

Every route returns `{snapshot, refreshing, next_refresh_at, progress, error}`. The snapshot contains
the corresponding existing Haute Cadence payload shape; `null` means no usable saved feed exists.
Reads do not start collection or write to D1. Refresh requires an empty POST from
`https://tomistgg.github.io`, so visitors cannot upload their own players or results.

An incomplete refresh returns 202 with progress; further POSTs advance the same job. Success returns
200 and starts a shared two-minute cooldown. Results, draws, and champions share one match job and
cooldown because one event response supplies all three. Calendar and rankings have separate global
jobs, while form jobs are scoped by WTA player ID.

Form refresh accepts only IDs already present in the saved WTA player profiles. Unknown IDs return
404 before collection or job creation. At most four form jobs can be active or queued at once;
another new job returns 429 with a 15-second retry delay. Visitors can still advance an existing
job when all slots are occupied. Admission and lease acquisition are one atomic database update.

## Collection and storage

Each shared step has at most four upstream-request opportunities, counting cache hits. Jobs and
pagination state survive between invocations. Leases coordinate visitors. Complete public feeds,
profiles, and title changes publish atomically; errors keep the previous good data with a short
retry delay. Raw source caches hold completed individual pages, not partial published feeds.

`shared-io.mjs` uses allowlisted WTA routes, fixed headers/host, bounded responses, and validated
envelopes. Raw calendar, match, history, and current-week ranking responses cache for two minutes,
so the next allowed manual refresh can fetch new match data. Historical ranking dates can cache
for 24 hours. The complete shared calendar source is kept for 36 hours, including the gap between Madrid refreshes.

Entry Lists reuses the shared calendar and singles ranking cache for its four-week window.
The Worker reads the Australian Open women's singles and qualifying PDFs from Tennis Australia on
each entry-list refresh. It checks both fields, including crossed-out names, special rankings, wild
cards, 104 main draw acceptances and 128 qualifiers. A crossed-out qualifier listed in the main draw
is a promotion. Saved player records supply IDs, singles WTNs and missing country codes. The Worker
keeps known withdrawal dates and positions and uses the PDF date for newly observed withdrawals.

The PDFs omit the alternate list. [`web/manual-tournaments.json`](../../web/manual-tournaments.json)
holds the saved alternates and both PDF links. Promoted players leave the alternate list.
Offline builds use the [singles](../../web/ao27-singles.json) and [qualifying](../../web/ao27-qualifying.json)
snapshots. Refresh both from the repository root with `node cloudflare/worker/refresh-ao-qualifying.mjs`
and rebuild the Worker. For local copies, pass the singles PDF followed by the qualifying PDF.
A downloaded PDF path can be supplied as the first argument.
Other tournaments use WTA player pages. If one page fails, the Worker keeps that edition's last saved
list and history and publishes the successful updates. If every upcoming page fails, the previous
snapshot stays active. Missing shared tables leave the existing entry-list routes operational during migration.
The Worker records changes for Grand Slam and PDF lists without sending WTA entry-list emails.

Calendar collection covers WTA's current and following seasons. Merging preserves ITF/custom records,
qualifying labels, and records outside the refreshed range, while cancelled or removed WTA editions
inside that range disappear. Preserved ITF rows are not presented as freshly collected WTA data.

Rankings preserve curated labels, aliases, and known career bests, without advancing previous ranks
twice in the same week. Newly discovered players can have unknown historical fields; current rank is
not invented as a career high. `wta_titles` remains authoritative for title counts and latest titles.
Finals upsert by edition, retain saved metadata, and correct changed winners without duplicating titles.

Match jobs also save a durable title-discovery checkpoint and a queue of unconfirmed ended editions
in the existing `wta_snapshots` table. After an outage, calendar discovery resumes from that checkpoint
instead of relying on the rolling results window or the imported title coverage date. The checkpoint,
queue, titles and public feeds publish in one transaction. A failed or incomplete update cannot skip
the gap. An older in-progress match job restarts with this tracking when the new Worker is installed.

Each update tries at most two queued past finals in addition to the normal current events. Unavailable
finals move to the back of the queue, allowing current results and draws to publish while they wait.
Only compact tournament metadata stays queued; old full draw responses are not retained. Confirmed
old editions leave the queue. Recently completed editions still get the normal correction rereads.
On first use, discovery covers missing titles in the current season. Unknown gaps before that season
still need an explicit historical backfill; the imported baseline remains available.

Completed walkovers advance the appropriate player into unresolved parent bracket slots. They do
not count as played matches in recent results or player form.

## Background updates and expiry

The existing one-minute trigger advances one bounded shared job step and then the existing Entry Lists
step. Due shared feeds and resumable jobs share the same queue, ordered by their eligibility or last
stage time. Long-running form or match jobs yield between stages, so they cannot hold overdue
rankings, results, or calendars behind them. No new scheduler table or schema migration is needed.
The WTA calendar and its changes refresh at 10:00 and 20:00 Madrid time. Entry lists and their
changes are due every 30 minutes. WTA results, draws and titles keep the five-minute cadence.
Completed WTA singles are saved separately by tournament edition; Grand Slam history follows its
dedicated manual path. The collector skips unchanged archive rows and keeps space for WTARG recovery.
Results and draws use the shared match job's last successful refresh time. Their stored payloads
and confirmed champions only update when their contents change. The shared WTA source calendar
also supplies WTARG's calendar comparison and draw scheduling, with the old calendar copy serving
as a fallback until the next successful refresh.

Singles rankings are due on Monday at 10:00 Madrid time, with hourly attempts until a complete week
is accepted, followed by a single Thursday 20:00 correction check. WTARG reads the same complete
latest ranking and active entry-list snapshots. Form caches are collected on request, not by
scanning every player. Hourly timers use saved-data age, not exact clock hours. Manual Refresh keeps
its independent two-minute cooldown.

Reads filter expired result matches and inactive draws. Scheduled cleanup trims old feeds, expires
source/form caches and abandoned jobs, and retains career/title statistics and curated names.
Active brackets remain available through tournament end dates if a later request fails.
Entry cleanup skips the state rewrite when its snapshot, job and expired-lease fields already match;
expired ranking/history rows are still removed through the existing guarded cleanup.

## Local preview

`npm run check` needs only this checkout. WTARG tests and previews use the canonical
[`cloudflare/schema.sql`](../schema.sql). `tests/fixtures/wtarg-source-files.json` records the sorted
source filenames from `tenis-fem-arg/cloudflare/import-map.json` for synthetic test manifests.

The tracked preview launchers use a temporary local D1 database; restarting the backend resets its
preview data. They need no Cloudflare login or production write access. Public WTA source requests
and the initial saved entry-list copy use GET through the deployed relay. Refresh writes stay local.

If the baseline plan is not already present, prepare it from the sibling checkouts:

```powershell
cd ../haute_cadence
python -B -m cloudflare.prepare_import
cd ../tenis-fem-arg/cloudflare/worker
npm.cmd ci
node prepare-shared-import.mjs ../../../haute_cadence/cloudflare/.local/import-bundle.json .wrangler/shared-import
```

Start these in separate terminals, leaving the backend running:

```powershell
# From tenis-fem-arg/cloudflare/worker: shared local backend at 8787
npm.cmd run preview:backend
# From wta-tracker: WTA Tracker at 8766
npm.cmd run preview:site
# From haute_cadence: Haute Cadence at 8765
python -B serve_site.py --port 8765
```

Open <http://127.0.0.1:8766/> and <http://127.0.0.1:8765/>. The launchers listen only on the local
machine and serve the public website assets, not repository files or credentials. Haute Cadence's
photo preview still reads the existing photo relay. Stop old launchers before starting replacements.

## Validation and publication

```powershell
npm.cmd run build:worker
npm.cmd test
```

These commands build and test locally. Tests cover pagination, concurrent visitors, rollback, expiry,
title corrections, route security, shared caches, and existing entry-list/photo behavior. A separate
temporary-D1 rehearsal imports the full step 2 baseline and uses mocked ranking responses to verify
the real directory, names, career bests, and title statistics survive a complete bounded update.
A read-only source check also completed calendar, results, ranking, and player-form jobs against real
WTA responses through the existing relay. All resulting snapshots and job writes stayed in a temporary
local D1 database. Its report is `.wrangler/shared-public-source-check.json`.

The production import was verified against all 2,179 profiles, 1,800 titles, 870 calendar rows, and
the full name index. Entry-list tables were preserved. Worker version
`9f96cd79-e5e7-4727-8b6b-2ee653f980df` serves the shared routes and existing entry-list/photo endpoints.
Live calendar, results, and player-form refreshes completed and saved successfully; the photo index
still contains 126 photos. Future deployments must apply schema changes before dependent clients.
