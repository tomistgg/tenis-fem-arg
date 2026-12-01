# WTARG collector feasibility pilot

Executed on 2026-11-13. The result supports **shared Cloudflare storage/read APIs with the existing
Python collectors retained for ITF browser work and WTA PDF parsing**. A complete collector running
only in a free ordinary Worker has not passed this pilot.

This was an isolated development preview, not a production deployment. No D1 binding, database SQL,
production route, Cron Trigger, managed browser binding, plan upgrade or paid service was enabled.
All 48 source data files matched their Step 1 SHA-256 fingerprints through the probe and initial
semantic checks. A later workspace data update is recorded below. No website or collector
implementation was changed by the pilot, and nothing was pushed.

## Execution and evidence

`collector-pilot.mjs` exposes fixed probe URLs. Each authenticated invocation makes one upstream GET,
with a 20-second deadline, an 8 MB streamed body limit, no retry and no redirect following. The token
never reaches the provider. Successful raw bodies are diagnostics for offline parser checks; they
are not accepted website data. HTTP 200, valid JSON and domain completeness are separate facts.

The existing Wrangler 4.160.1 login was used with an ignored configuration named
`wtarg-collector-pilot`, not the production `tennis-wta-api` configuration:

```powershell
node <cached-wrangler>/bin/wrangler.js dev --remote `
  --config cloudflare/.local/pilot/wrangler.json `
  --ip 127.0.0.1 --port 8791 --inspector-port 9291 `
  --no-show-interactive-dev-session --log-level info
```

The config contains only the existing account ID, pilot name, `main: ../../collector-pilot.mjs`,
compatibility date `2026-11-04`, development ports, disabled observability and disabled public
production/preview URLs. It contains no resource bindings, routes or schedules. A random, temporary
`PILOT_TOKEN` of at least 24 characters is supplied in the adjacent ignored `.dev.vars` file.
Never reuse the production Wrangler configuration for this pilot.

While that isolated remote preview is running, these commands capture the fixed samples:

```powershell
.venv\Scripts\python.exe -B -m cloudflare.run_collector_pilot --group wta
.venv\Scripts\python.exe -B -m cloudflare.run_collector_pilot --group itf
.venv\Scripts\python.exe -B -m cloudflare.run_collector_pilot --group wta-pagination
```

The ITF group spaces invocations by at least 15 seconds. These are dated diagnostic targets, not a
new scheduler. Do not rerun them automatically or turn this probe into the public Refresh endpoint.
Stop Wrangler when finished; do not deploy this diagnostic Worker.

Local, ignored evidence under `.local/pilot/`:

| File | Evidence |
| --- | --- |
| `remote-wta.json` | Eight WTA requests executed on Cloudflare, reported colo `MAD`. |
| `remote-itf.json` | Seven canonical ITF requests and one legacy-host redirect check. |
| `remote-wta-pagination.json` | Four additional ranking-page checks. |
| `remote/<probe>.json` | Exact successful response bodies, status, size, SHA-256 and timing; no failed HTML is accepted as data. |
| `semantic-checks.json` | Offline parsing of captured Cloudflare PDFs, ITF acceptance/QS and WTA entry lists; source fingerprint verification. |
| `source-drift.json` | Final source-hash differences after a later committed-data workspace update; no files restored or rewritten. |
| `wta-direct/report.json` | Eight one-shot direct WTA GETs and initial local PDF parsing. |
| `wta-direct/offline-parity.json` | Repeated PDF parse timings and current-cache/API comparisons. |
| `itf-direct/report.json` | Seven original-host GETs returning 301. |
| `itf-direct/browser-report.json` | One ordinary installed headless Chrome session and roster comparison. |
| `itf-direct/browser_main_singles.json` | Successful browser-fetched main singles draw. |

The remote command/config and Wrangler session establish execution provenance. `/health` alone
cannot prove that code ran remotely or that a different server has no database access.
Initial sandbox socket failures were environment restrictions, not provider rejections. The actual
network probes then ran with the normal tool network escalation. Direct WTA probes made eight GETs;
direct ITF probes made seven GETs plus one redirect-inspection HEAD. The Cloudflare probes made
twenty upstream GETs in total. Browser network traffic is counted separately below.

## WTA result

All eight Cloudflare WTA samples returned HTTP 200 with the expected transport format:

| Sample | Observed result | Worker wall time |
| --- | --- | ---: |
| Calendar, Nov 9–22 | Three events, total three in page metadata | 267 ms |
| Rankings, Nov 9, requested page size 2,000 | Only 100 players; not a complete ranking week | 293 ms |
| Sopo 1181/2026 completed matches | 40 matches: 30 main singles, four qualifying singles, six doubles | 209 ms |
| Victoria Bosio 318480, 2026 history | 61 rows; full historical/pagination coverage not established | 423 ms |
| Colina 2076 player-list HTML | Existing parser accepted 27 rows: 21 MAIN, six QUAL | 438 ms |
| Sopo MDS PDF | 378,647 bytes; 32 players, 30 results | 952 ms |
| Sopo QS PDF | 368,942 bytes; eight players, four results | 823 ms |
| Sopo MDD PDF | 368,506 bytes; eight teams, six results | 729 ms |

All three Cloudflare PDF byte sequences exactly match their direct downloads. Parsing those bytes
with the existing `draws.parse_draw_pdf` preserved every tested roster. The cached MDS results had
advanced from 28 to 30 and MDD from four to six. The sample does not test byes, unresolved qualifiers,
large multi-page brackets or every WTA category.

The WTA entry-list parser ran offline against the captured HTML, cached entries and the existing
latest ranking week. It observed all 27 IDs, marked MAIN/QUAL complete under its existing rules and
needed no extra profile resolution. This does not establish entry-deadline ranking parity. On a cold
cache, `wta.scrape_tournament_players` can make additional player-profile/history requests; a list
URL is not necessarily the whole request cost. Budget those cache misses too.

Direct player-history evidence used a different Argentine player, 322638. That demonstrates direct
reachability, not same-input history parity with the Cloudflare 318480 request.

### Ranking pagination must remain explicit

The endpoint returned the same first 100 rows for requested page sizes 100 and 2,000. Page one also
returned the same 100 next-player IDs for either requested size, with no overlap with page zero.
Page 15 returned 56 players; page 16 returned an empty list. This is consistent with the saved
1,556-player week and observed 100-row pages, but intermediate pages were not all fetched/reconciled.

Do not optimize the migration budget on the assumption that a 1,000/2,000-row request supplies that
many players. A complete 100-row-page collection of this week needs sixteen data pages, and the
existing Python loop also requests the terminal empty page. Verify IDs, ranking date, duplicate pages
and complete-week coverage before publication. The existing shared collector's explicit 100-row
pagination is compatible with these samples; a proposed larger-page shortcut is not verified.

### PDF and shared-feed parity

The native `fitz`/PyMuPDF parser in `draws.py` is not directly executable in an ordinary JavaScript
Worker. No replacement PDF engine or full Python-to-Worker port was installed or validated.
Twenty warmed local parses per PDF measured amortized Python process CPU:

| PDF | Local CPU/parse | Median local wall time |
| --- | ---: | ---: |
| MDS | 14.844 ms | 14.401 ms |
| QS | 2.344 ms | 2.439 ms |
| MDD | 3.125 ms | 3.640 ms |

These are local machine measurements, **not Cloudflare CPU measurements**. They cannot establish
whether a future Worker PDF implementation fits the free CPU allowance.

The existing API fallback builds completed main singles only. It does not replace qualifying,
doubles or pre-event PDF draws. The captured API/PDF main draw also differed in `LL`/`Ll` entry
label casing and `M. L. Carle`/`M. Carle` winner abbreviation. It is not an exact parser replacement.

Likewise, Haute Cadence's shared bracket projection contains singles QF/SF/F rather than WTARG's
full bracket; its compact calendar projection omits draw-size fields. Reuse verified raw source
responses and compatible ranking records. Preserve WTARG's transforms, full draw fields, historical
dates and independently protected manual data.

## ITF result

The old `www.itftennis.com` host returned 301 redirects. The verified canonical destination is
`www.world.tennis`, consistent with the provider's
[official World Tennis transition announcement](https://www.world.tennis/en/about-us/organisation/about-tour-zone/).
The pilot explicitly selected that host; it did not follow arbitrary redirect destinations.
Future collectors/URL validation must recognize the canonical provider while preserving existing
ITF player/tournament identities, historical links and source keys.

Canonical requests from Cloudflare produced mixed results:

| Sample | Cloudflare result | Worker wall time |
| --- | --- | ---: |
| Calendar, Nov 9–22 | HTTP 200, HTML instead of JSON, rejected | 78 ms |
| Sao Carlos event filters | Valid JSON, tournament ID 1100205596, two filters | 430 ms |
| Sao Paulo upcoming acceptance | Valid JSON; existing parser accepted 74 rows: 20 MAIN, 27 QUAL, 27 ALT | 362 ms |
| Sao Carlos main singles draw | HTTP 200, HTML instead of JSON, rejected | 247 ms |
| Sao Carlos qualifying singles draw | Valid JSON; 24 players, 16 results, bracket size 32 | 2,178 ms |
| Victoria Bosio singles WTN profile | HTTP 200, short challenge/block HTML, rejected | 571 ms |
| Bosio player-details API | HTTP 200, HTML instead of JSON, rejected | 86 ms |

The four failed canonical responses had identical 212-byte HTML bodies by SHA-256. They are not
empty calendars, unpublished draws, missing WTNs or negative profile observations. A future refresh
must retain last-good data and report a partial/degraded result in those cases. Valid acceptance
JSON still requires publication/section coverage checks before it can establish withdrawals.

One normal installed headless Chrome session, using standard Selenium and an existing matching
driver, followed the official redirect and loaded the calendar landing and main singles draw.
There was no new browser installation, special challenge bypass or production session import.
The main draw parsed as 32 players and 28 results; its roster matches the saved 32-player roster
by position, name, country and ITF ID. The saved draw had 24 results. The live qualifying sample
also advanced from the earlier saved 15 results to 16; its 24 players occupy a size-32 bracket.

Measured browser launch was 0.756 seconds, calendar navigation 3.659 seconds and draw navigation
2.377 seconds. Total session time was 18.303 seconds including the pacing wait and cleanup. It
observed 168 network request events including scripts, assets and analytics; those are not 168
application API jobs. Local Python CPU was 0.062 seconds and excludes Chrome CPU.

This supports retaining the existing browser fallback. It does not prove that ordinary Worker
requests are reliable for all ITF endpoints or that Cloudflare's managed browser has equivalent
reachability. Standalone ITF rankings have no existing collector in this repository: retain the
31 cached weeks and identify a future source separately. Acceptance-list ITF rank labels are a
different input from a verified historical ranking feed.

## Two-hour cadence, request budget and free limits

The approved cadence remains twelve potential ITF update runs per day. Do not fetch every data
domain every two hours just because the job starts then. Preserve existing publication windows,
source reuse, five-day singles WTN reuse and completed-draw rules.

A useful provider-call model is:

```text
12 × (due calendar pages + unique due draw/classification/week requests)
+ due acceptance attempts + uncached event-ID resolutions
+ actual profile HTTP attempts + retries/redirects/browser warmups
```

Current source inventory has thirteen current-week ITF events, 32 upcoming events and only three
ARG-visible ITF draws. WTN GM collection concerns all published main singles draws and older pending
metrics, so the three visible draws are not the whole collection scope.

- Fetching M/Q once for all thirteen current events would be 26 requests/run, or 312/day, before
  calendar, acceptance, profiles and retries. Completed/Q/no-ARG/cache rules may reduce that;
  pending GMs or multiweek draws may increase it. This is a sizing example, not measured daily usage.
- The 32 upcoming acceptance lists use the existing morning/noon publication windows: roughly
  64 due attempts/day, not 32 lists on every two-hour run. Unpublished/failed attempts still consume
  their polling windows. New event-ID mappings are resolved once and reused.
- Preserve 10-second-plus-jitter API pacing, 13-second draw pacing, provider backoff and shared
  cache keys `(numeric tournament ID, classification, week offset)` across site/history/GM work.
- The 40-profile cap counts players, not HTTP requests. Alternative URLs, browser fallback and
  failed attempts can multiply calls. Keep negative-check reuse, the five-day observation rule,
  two-second profile spacing and the existing initial/every-eight-profile quiet period. WTN work
  remains singles-only; alternate-list or doubles membership alone never starts a profile lookup.
- Budget WTA list/profile misses and complete ranking pagination separately. Import/history jobs
  must not refetch years of provider history during ordinary Refresh.

The [ordinary Worker free limits](https://developers.cloudflare.com/workers/platform/limits/)
include 10 ms CPU per invocation, 128 MB memory and 50 subrequests. Network wait is not CPU, but a
long browser/parsing pipeline does not become a free Worker job merely by awaiting its requests.
Use bounded resumable jobs with shared leases/pacing, not one invocation holding a two-hour task.

[Browser Run free limits](https://developers.cloudflare.com/browser-run/limits/) include ten browser
minutes/day. At twelve runs/day, that is only 50 seconds/run if no browser time is used elsewhere.
The 18-second local session tested one draw, not a full batch. A continuously open browser doing
26 requests with 13-second start spacing would spend at least 325 seconds/run on spacing alone.
Do not equate local Selenium timing with managed browser billing or assume the complete workload
fits the free allowance. No managed browser binding or paid browser plan was enabled in this pilot.

For D1, unchanged input hashes should avoid rewriting all players/ranks/entries on each run.
Publish only verified changes, retain publication/WTN evidence, and reconcile billed writes with
the other two sites before enabling a schedule. The Step 1 import reserve is not an ongoing-load
measurement. There was no D1 traffic or production quota/load measurement in this pilot.

## Decision and remaining limits

Proceed to the import rehearsal with the existing collector output as the recovery baseline.
The recommended collection split is:

1. Cloudflare owns the shared D1 data, source caches, read API, accepted publication versions and
   progress/cooldown/coordination state.
2. Compatible WTA API/HTML collection can reuse the existing bounded shared Worker collector.
3. Keep the existing Python/PyMuPDF and ITF browser-capable job, initially on its current GitHub
   runner, and later send authenticated, validated updates to Cloudflare instead of committing
   generated data. No new compute service is required by that proposal; actual runner/account
   quotas still need verification before changing the workflow.
4. A public refresh may report queued/running/partial/stale work. It must not report an ITF update
   as finished just because it downloaded the old D1 snapshot. Immediate external-job dispatch
   and its private credentials remain a later implementation decision.

This split is a feasibility recommendation, not an implemented replacement collector. Step 3 can
rehearse storage without retiring the working collection path. A full Cloudflare-only/browser/PDF
port would be a separate measured option, with costs discussed before enabling anything paid.

Verification passed: **33 focused Python tests** (pilot boundaries and existing parser fixtures),
**six Worker tests**, JavaScript syntax check and Ruff on all new Python files. Raw payload checks
verified PDF hashes/parser parity and stable sources during collection. No full application suite
or website/browser UI regression test was needed because the live applications were not changed.

Actual billed Worker CPU and Cloudflare-managed browser time were not collected. The existing OAuth
grant lacks `workers_tail:read` and `browser:write`; no broader grant was requested. Wall time and
local process CPU are explicitly labeled throughout. A single region/time/sample does not prove
long-term provider availability, full history, every ranking page, every draw edge case or safe
production throughput. Those remain rollout checks, not promises from this pilot.

At final verification, seventeen source files differed from the Step 1 hashes, while `git diff -- data`
was empty and the workspace HEAD was `1a59411` (`Refresh validated data`). Their modification times
showed a later workspace update after the network probes. This was not a pilot import: no pilot
command writes source data or updates Git. The newer files were preserved. The retained probe,
parser-comparison and capacity figures describe their original snapshot, not the newer data release.
`source-drift.json` records both sets of hashes. Before Step 3, rerun the inventory/assessment against
a stable current snapshot and retain its source revision; do not silently reuse the old import sizing
or reconciliation counts as a verified baseline.
