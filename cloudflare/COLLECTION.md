# WTARG collection and Refresh

## Shared WTA collection

WTA Tracker, Haute Cadence and WTARG use the same Cloudflare Worker, maintained in [WTARG](worker/DEPLOY.md).
WTARG's Entry Lists and Rankings
pages read the saved shared WTA snapshots directly. The native WTARG collector also reuses the saved
WTA calendar and ranking when they cover the required window. Saved WTARG data remains available for
the historical rankings, ITF entry lists and WTA events outside the shared entry-list window.

Draws reads completed scores for the selected WTA main singles or ITF singles bracket directly
from Cloudflare's saved results. It applies a score only when both players match and the accepted
bracket is missing that result. An eligible ITF draw with Argentine participation appears in the
menu as soon as the scheduled Worker saves its drawsheet and menu entry together. The menu uses
small cached records that are written only when their contents or expiry change. The website
loads a newly published ITF bracket from the same saved drawsheet. New WTA brackets come from the
accepted WTARG release.

Match History loads the accepted archive and adds permanent Argentine singles results observed by the
shared Worker. WTA results use the existing shared collection, including verified late results from
title catch-up. ITF reuses saved drawsheets for an hour and continues polling a filled roster until
the final results are reported. The Worker saves changed tournament snapshots and retains them after
drawsheets expire. After the first load the browser requests only snapshots updated since its last read.
The accepted record wins when both sources contain a match, preserving reviewed dates and ranking
details. ITF drawsheets omit played-on dates, so new ITF matches retain the first observation's New York
date. The ITF collector remains available for drawsheets the Worker cannot obtain. The public reads make
no provider requests.

Apply the additive history update index in [shared-schema.sql](worker/shared-schema.sql) before rollout.
Enable `WTARG_WTA_HISTORY_MANAGED=true` on the Worker once the site uses the permanent update feed and
the recent WTA coverage check passes. The collector then skips the WTA match loader while still serving
its accepted archive. ITF history stays on the existing fallback until the Worker matches the accepted
archive across a full tournament week, including delayed finals and reviewed dates.

Points Breakdown and the Tour Planner ledger use the same verified results. When the source
publishes a draw size, the existing points tables use that size for the edition. Previously
saved sizes remain available. A late ITF observation retains its Match History date and uses
the tournament's scheduled end week for the points calculation.

Schedule combines the accepted four-week view with shared WTA entry lists and the saved ITF
singles rosters. A complete roster can remove an absent player or confirm a late entrant. Partial
lists preserve existing players. The Worker serves the compact roster records from the ITF draw
index and uses the existing collection schedule. ITF acceptance lists and WTA PDF draws still
come from the accepted release.

Calendar applies the verified WTA coverage to the combined saved table and preserves ITF and
manual events. The Worker compares accepted editions and retains three Madrid calendar days of
changes. New completed WTA ranking weeks and same-week corrections are stored in one compact
D1 snapshot per week. The website merges those dates into the historical ranking picker and keeps
using the existing Pages archive for older weeks.

| Data | Schedule and execution path |
| --- | --- |
| WTA singles rankings | Cloudflare starts Monday at 10:00 Madrid time and retries hourly until a complete ranking is accepted. Thursday at 20:00 is a single correction check. The native collector can use the accepted snapshot for WTARG history. |
| WTA results, draws and titles | The shared live feed keeps its five-minute cadence. Completed singles results from observed WTA editions go to a separate durable archive. WTARG history and draw projections that require the native parser keep their existing collector. |
| WTA entry lists and changes | Cloudflare refreshes every 30 minutes. The GitHub collector imports complete sections for saved entries and withdrawals. The Worker also collects current-week events on Mondays for WTARG. |
| WTA calendar and changes | Cloudflare refreshes at 10:00 and 20:00 Madrid time. The GitHub collector combines the saved Worker calendar with ITF and manual calendar data. |
| ITF match history and singles draws | The Cloudflare queue starts at :15 and :45 every Madrid hour when enabled. Each valid drawsheet stays fresh for one hour, including unchanged responses. The native collector reuses the same saved drawsheet for history and brackets. |
| ITF acceptance lists and withdrawals | Cloudflare Worker at 06:00, 08:00 and 10:00 Madrid time. The Worker emails new lists and Argentine withdrawals in three-minute batches. Public withdrawal history starts at the Wednesday cutoff. |
| ITF calendar and changes | Cloudflare Worker at 07:00, 09:00, 11:00, and 19:00 Madrid time. The Worker queues an email when it saves a complete calendar with additions, changes or cancellations. |
| ITF player details | The Worker pilot checks at 02:00 and 02:30 Madrid time. The native collector imports verified new details and fetches the remaining profiles at 02:00 with its existing retry rules. |
| Singles WTN profiles | Part of the two-hour full cycle. Entry-list jobs can reuse published singles WTN values without requesting player profiles. |
| WTA Ranking Strength | With `WTARG_RANKING_STRENGTH_ENABLED=true`, the Worker checks one completed singles draw at :07, :22, :37 and :52 using shared WTA results and accepted ranking weeks. With `WTARG_RANKING_STRENGTH_MANAGED=true` as well, GitHub imports the verified scores into the archive and skips its calculation. Keep the managed switch off when comparing the two calculations. |
| Main-draw WTN averages and draw sizes | The Worker scores recent saved singles rosters from D1. The collector can import those scores and verified draw sizes into the published archives. |
| BJK Cup match results | The native collector checks Argentina's current season once per Madrid day in April and November. Failed checks are retried on a later collector run. |
| Grand Slam, Olympic and United Cup history | Manual imports. |

The Worker uses the existing Free-plan D1 database. The shared archive stores one compact row per
tournament edition and skips writes when the saved results are identical. It stops adding archive
data before the existing 400 MB storage ceiling and preserves the 32 MiB recovery reserve. Historical
WTA backfill and a separate all-player ITF singles archive are outside this first shared collection path.

The WTN scoring job processes one recent saved singles roster per trigger. It uses saved
singles WTNs from D1 and can fill a first value from the tournament's saved ITF entry list.
It uses 30.00 for a missing WTN when all slots are known. It honors frozen metrics
for the same roster. A six-hour retry gate gives the native
profile collector time to add observations. With `WTARG_WTN_SCORES_MANAGED=true`, the collector
archives Worker scores for the saved site and preserves reviewed complete scores. The collector's
singles profile checks continue to supply observations.

## Collection behavior

The scheduled collector saves shared WTA and ITF updates. The full cycle retains the two-hour ITF
gate. The website checks for new saved releases while the page is visible and automatically loads
a compatible update while preserving the current view.

GitHub Actions starts the native publication jobs, and the Cloudflare Worker coordinates request pacing
and publishes accepted releases. At :15 and :45 each Madrid hour, the collector asks the Worker for
a full run. If the two-hour interval ends within five minutes, the collector waits and retries.
Otherwise, while the interval is still open, it requests an ITF draw run. Both jobs share the
publication lease. A full run also covers draws and match history.
If an ITF-only run gets the same saved data for the current site version, it releases the lease
without publishing another copy.
The jobs share a concurrency queue with website publishing. GitHub can delay a scheduled start.
Deploy the Worker that accepts ITF-only claims before enabling the updated workflow on `main`.
Both scheduled and manual runs require `WTARG_CLOUDFLARE_ENABLED=true` on the default branch.

The production Worker config enables `WTARG_ITF_DRAW_SOURCE_ENABLED`. This flag controls the
direct Cloudflare fetches and the private read endpoint together. Set it to `false` and deploy
the Worker to return to the native drawsheet source. Cloudflare uses the same durable ITF pacing
gate as the native collector and tries a challenged drawsheet at most twice. The native collector
consumes the saved response and can make its normal fallback request after a failed Worker fetch.
The public Draws feed includes published qualifying and main singles brackets across the women's
ITF calendar. Live Rankings can also read results from the preceding 14 days for points that
publish after a tournament ends.
Keep the existing publication runs while checking that draw, match-date and retention behavior
matches the native baseline.

### Cloudflare previews for tournament data

The Worker uses the existing D1 binding for the live ITF calendar, ITF entry lists, and WTA draws.
The scheduled GitHub collector imports saved Worker calendars and WTA entry lists into the accepted
baseline. Deploy the Worker before cutting over the GitHub collector so the WTA snapshot includes
the current-week Monday lists and section completeness. Points Breakdown uses the saved calendars
for its verification window and retains the prior verified cutoff when coverage is unavailable.

| Worker variable | Cloudflare source and site behavior |
| --- | --- |
| `WTARG_ITF_CALENDAR_ENABLED=true` | Collect the official ITF calendar at **07:00, 09:00, 11:00, and 19:00 Madrid**. The Worker reads one page per invocation through Browser Run and publishes the calendar and three days of changes together. Eligible new tournaments can resolve their event IDs and enter the existing ITF draw queue. |
| `WTARG_ITF_ENTRIES_ENABLED=true` | Collect eligible ITF entries at **06:00, 08:00, and 10:00 Madrid**. Share the existing ITF pacing gate, stop at draw publication, and use the official dated withdrawals and existing Wednesday cutoff. |
| `WTARG_WTA_DRAW_SOURCE_ENABLED=true` | Check official WTA draw pages every **30 minutes** starting **four days before** the tournament. If the qualifying bracket is missing before the start, the Worker can use the WTA matches feed for a verified two-round singles draw with all opening pairs. The collector also checks the official PDFs within this window. |

The Worker warms up acceptance lists once when enabled. After it publishes a valid list and finishes
the initial queue, GitHub imports the saved Worker observations for the native entry lists, withdrawals,
and seeding. An unavailable or unchanged Worker observation keeps the existing native list.
An unexpected HTML response gets one Browser Run retry after the shared cooldown. Explicit HTTP 403
and 429 responses use the existing backoff.

### Live tennis alerts and website update emails

The Worker saves each live alert with the verified snapshot in the same D1 transaction. The first
complete calendar establishes the baseline. Later refreshes include only newly detected changes.
The next minute tick can send WTA and ITF calendar changes, new WTA entry lists and Argentine
withdrawals, published WTA draws, ITF singles draws with Argentine players and new Argentine
singles results. ITF entry lists, duplicate players, seed alerts and withdrawals use three-minute batches. The
publication email includes missing WTA rankings for the first eight main positions, or the first
16 when the main list has more than 24 slots. When the roster changes, the Worker alerts only for
players it has yet to report for that edition. It saves the ITF player IDs with the entry list so
position changes, withdrawals and returns cannot trigger a second alert.
The Worker checks the full ITF roster for Argentine players who leave the list, including
alternates before the Wednesday cutoff. It uses the official withdrawal date when available.
For a roster change alone, the email says the player is no longer listed. A move between
sections does not trigger a withdrawal. The collector matches these alerts by tournament,
player ID and the interval between imported Worker snapshots.
WTA withdrawals require complete sections and absence from the entire singles list.

WTA and ITF calendar emails flag new or renamed tournaments whose displayed name exceeds
15 characters after applying the calendar abbreviations and removing the category. The check
includes Grand Slam qualifying labels. The collector matches the calendar key, date and compact
name so a later rename can still trigger an alert.

The Billie Jean King Cup email groups new completed Argentine singles matches from the same
collection. The Worker checks both the saved ties and the accepted match archive before queuing
the email with the results. The collector matches the tournament, season and match ID.

For active ITF tournaments, the Worker emails draw refresh failures. HTTP 403, HTTP 429 and
HTML blocks must persist through the existing retry. Other failed requests qualify when the
Worker marks the draw for fallback. Unpublished draws and successful retries stay quiet.
The email describes the HTTP response and any explicit reason for each failed attempt. It includes
the latest available confirmation of the affected draw, including unchanged checks from the last
three hours. If only qualifying data was saved, the email describes that history. An HTML response
alone leaves the cause unknown. A publication message must appear in the response to identify that reason.
The Worker groups failures for the same tournament for three minutes and uses the existing
seven-day email receipt to avoid repeats. The collector keeps its retry state and diagnostics.
It omits only failures covered by a pending or sent alert for the same tournament, draw and
week within the drawsheet fallback window. Unconfirmed failures stay in the collector report.

WTA draw alerts use the next scheduled 30-minute poll as the retry. During the tournament,
the Worker checks for the main draw and any previously published, unfinished qualifying or
doubles draw. Two consecutive misses for the same draw trigger one email. The last good bracket
stays available. A successful refresh resets the retry count for that draw.

The Worker checks newly saved entry lists and WTA rankings for player countries without a site
flag. It groups affected players by country and checks recent email receipts across lists.
WTA and ITF draw emails flag completed results with no complete set, excluding retirements,
defaults and walkovers. The collector matches the tournament, draw, round, match, winner and score.

The Worker reports duplicate player IDs in the entry-list email once per tournament and player.
It keeps the main draw ahead of qualifying and qualifying ahead of alternates. The alert names
the player and shows the retained and removed sections. For WTA lists it checks complete main and
qualifying sections. The Worker respects prior collector alerts. If a duplicate first appears when
the collector merges saved sections, the Worker queues an entry-list email with the accepted release.
The collector includes those details in its report if Cloudflare cannot confirm the email.

For each new WTA singles ranking week, the Worker compares player IDs, ranks and points with the
previous week. It queues one confirmation and allows up to two hours for the matching Points
Breakdown audit. The collector supplies the audit, coverage warnings and commitment notices with
the release commit. The Worker queues the combined email in the publication transaction. Later
audits and notices without a matching ranking week get their own Points Breakdown email.

The collector checks new draw IDs against the accepted registry, reviewed links and saved singles
results. The Worker queues a private `WTARG player identities` email for possible matches, missing
aliases, incomplete alias checks and match identity issues. A completed draw check can report
missing aliases even when the release stays current. Automatic additions and links are recorded
in the collector report. The same email flags newly registered players whose public name contains an
uppercase word of two or more letters. It includes their country, provider IDs and suggested casing.
The run artifact `draw-player-review.html` lists all unlinked players.
The collector searches the WTA player directory for ITF players without a WTA ID starting
14 days after their first recorded singles match in qualifying or the main draw. It counts
both players and excludes byes, walkovers and unplayed matches. When ITF omits the match date,
the collector uses the first saved result or the end date of a completed archived tournament.
It preserves the earliest date across runs and waits for evidence of play before searching.
The collector prioritizes current draws and uses up to 48 requests per run. It repeats completed searches after
30 days or when a player's name or country changes. It links a single exact full-name and country match
when the ITF name identifies one player and the WTA ID is unclaimed. Partial names, missing countries,
multiple candidates and conflicting IDs stay in the private review page. A new unresolved candidate
triggers a review email even for a previously registered player.

The regular collector imports the saved snapshots. It checks pending and sent alerts through the
private `GET /wtarg/internal/v1/update-email` endpoint before writing the report. It omits matching
changes by tournament, draw type or match identity. For seed alerts it matches the tournament
and ITF player ID using the saved entry list and email receipts. For rankings it matches the week
and confirmation status.
The collector reports singles profiles it cannot identify, checks that return no valid WTN
and failed or blocked lookups. A pending score or a deferred lookup stays out of email.
The collector submits failures with the release or a completed unchanged draw check. The Worker queues a private
`WTARG singles WTN` email and reuses the latest receipt if the same report arrived within
24 hours. The collector keeps any unconfirmed alerts and other diagnostics in its report.

The regular collector prepares its usual report. The notification job queues its existing subject
and complete report body through the private `/wtarg/internal/v1/update-email` endpoint. The
Worker sends it on its next minute tick through Gmail. A retry of the same report artifact reuses
its queue ID. Failed deliveries stay queued for retry and the private `wtarg:update_email_sent`
rows retain delivery receipts for seven days.

To connect the Gmail account that sends the existing WTARG update, enable Gmail API and authorize a
Desktop OAuth client with `https://www.googleapis.com/auth/gmail.send` and offline access.
For ongoing delivery, use a client whose refresh token can outlast the external Testing project's
seven-day limit. Store the client ID, secret and refresh token as `WTARG_GMAIL_CLIENT_ID`,
`WTARG_GMAIL_CLIENT_SECRET` and `WTARG_GMAIL_REFRESH_TOKEN`. Store the addresses as
`WTARG_GMAIL_SENDER` and `WTARG_ALERT_RECIPIENT`. Set those values as Worker secrets.

The regular collector imports the Worker snapshots into the accepted site release. The manual
calendar import remains available.

When the Worker enables the WTA draw source, the native collector reuses its verified saved brackets
before requesting a PDF. Keep the PDF fallback until the live Worker matches qualifying and main
draw coverage at the start of a tournament week. The separate `WTARG_WTA_HISTORY_MANAGED` binding
allows the native runner to use the Worker for new tour matches while retaining the accepted historical
files and reviewed date corrections.

New Worker brackets record when each draw type first became available. The private collector report
records successful Cloudflare, PDF, and WTA matches reads in `run_status.wta_draw_sources` for the
same tournament edition. The `purpose` field identifies reads for the Draws page, WTA 125 qualifying
sizes, or singles WTN rosters. Use the Draws page observations to compare qualifying, main draw and
doubles timing over the next tournament opening days.

All three reuse the existing database and storage reserve. A blocked or incomplete provider response
keeps the previous accepted data. Use the existing [Worker dry run](worker/DEPLOY.md) before enabling a
flag. Verify provider reachability, pre-event WTA bracket parity, and actual production CPU and D1
usage within the Free limits before retiring the matching native collection. Direct Worker requests
to the official ITF calendar have returned block pages. Browser Run opens the public calendar and reads
its JSON API from that page.

### Cloudflare previews for Schedule, points, and national team history

Schedule and Tour Planner can combine the saved site baseline with the shared WTA calendar and
rankings, accepted ITF calendar and entries, and published singles rosters. Points Breakdown and
Tour Planner use draw sizes carried by verified live results and rosters. Firsts & Points can rebuild
its career and ranking-window tables in the browser from the accepted match archive, the live
additions, birth years and compact Argentine ranking observations. All of these reads use saved data.

Fed/BJK Cup keeps the reviewed series, captains, and debut order from the accepted baseline. In
April and November, `WTARG_BJKC_SOURCE_ENABLED=true` lets the Worker check Argentina's ties once per
Madrid day, one provider response per invocation. New debuts use the provider's venue-local match
date and start time. Players who debut in the same doubles match receive consecutive numbers in
surname order. Existing reviewed rows keep their numbers.

`WTARG_ITF_PROFILES_ENABLED=true` on the Worker enables the **02:00 and 02:30 Madrid** singles profile pilot.
With `ITF_BROWSER` configured, the Worker opens the public ITF player directory in Browser Run and
requests `GetHeadToHeadPlayerDetails` from that page. Without the binding it uses direct HTTP.
Both paths share the ITF pacing gate, verify the returned player ID and retain saved profiles on failure.
When no profile is due, the pilot can compare one saved singles profile against the official response.
The comparison is saved separately from the verified profiles imported by GitHub.
From December 18 through 28, 2026, all 11 direct Worker profile requests returned HTML with HTTP 200.
An isolated Browser Run check on December 28 returned JSON with the requested ID and all three comparison fields.

The collector uses the Worker's advertised BJK Cup setting to stop the native seasonal fetch. For
ITF profile details, set the GitHub repository variable `WTARG_ITF_PROFILES_ENABLED` to `true` after
that feed is verified in production.
The draw-size updater reuses accepted Worker ITF drawsheets with filled rosters and uses its existing
source for missing sheets, including later multi-week draws. It preserves the archive and counting rules.
The saved ITF schedule feed includes an `entrant_count` when all groups have verified, distinct players
or byes in every slot. Compare that count to the saved main and qualifying sizes for the same
`event_id`, `week_number` and draw type. The feed also keeps `draw_size` for the existing bracket display.
`WTARG_DRAW_SIZES_FROM_CLOUDFLARE=true` on GitHub imports verified sizes from the saved calendar
and Worker brackets into the archive. Missing or incomplete source brackets leave existing sizes
in place. This mode avoids the native updater's provider requests.

### ITF request audit

Start a measurement window by inserting a `wtarg:itf_request_audit_window` snapshot with the UTC start timestamp
as its scope and `started_at` in its JSON payload. Use the newest marker as the comparison cutoff. Existing
drawsheet records continue to support the one-hour cache and remain available for the baseline comparison.

The Worker retains attempts for 35 days in the hourly `wtarg:itf_drawsheet_attempts` buckets and the active
draw queue's `job_json.attempts`. These include drawsheet fetches, event filters, calendar pages, acceptance
lists and player details when the corresponding job runs. GitHub records native HTTP and Chrome requests to ITF
hosts, including singles WTN and Points Breakdown, and uploads batches to `wtarg:itf_native_request_attempts`
in the private database after the collection step. Those records also expire after 35 days.

Browser Run observes ITF requests from page navigation through the end of the script. It records each request's
start time, including page loads, API calls, assets, redirect hops and failures before a response. Both browser
collectors label cached responses `cache_hits`. Exclude those rows when counting outbound traffic. A request
still awaiting a response when observation ends is marked `incomplete`. A browser session that ends before it
returns its records can leave a gap.

Use this query to export the current window as individual JSON records.

```sql
WITH cutoff AS (
    SELECT max(scope) AS started_at FROM wta_snapshots WHERE kind = 'wtarg:itf_request_audit_window'
), attempts AS (
    SELECT a.value AS request FROM wta_snapshots s, cutoff c, json_each(s.payload_json) a
    WHERE s.kind IN ('wtarg:itf_drawsheet_attempts', 'wtarg:itf_native_request_attempts')
      AND s.fetched_at >= c.started_at
    UNION ALL
    SELECT a.value FROM wta_refresh_state r, json_each(r.job_json, '$.attempts') a
    WHERE r.kind = 'itf_drawsheet_source' AND r.scope = 'global'
)
SELECT request FROM attempts, cutoff
WHERE json_extract(request, '$.timestamp') >= started_at
ORDER BY json_extract(request, '$.timestamp');
```

Use `reason` to distinguish explicit rate limits, browser challenges, access-denied responses, and unexpected HTML.
HTTP 429 and explicit rate-limit messages provide rate-limit evidence. Unexpected HTML leaves the cause unknown.
Alerts for calendar, entry-list and player-detail requests include the endpoint, source, timestamp, HTTP status and
observed reason. A failed Worker profile check records whether it was a lookup or a comparison with a saved profile.
The Worker records the response media type, a validated Cloudflare Ray ID and a recognized page category when
available. It keeps only the category derived from the page title.
Report timeouts, redirects and incomplete observations separately. An interrupted or failed upload can leave a
gap. The audit retains classifications and allowed request metadata. It discards response body samples.

The Worker refreshes WTA Order of Play every two hours from the official schedule API and uses the
tournament page as a fallback. For ITF, it uses an available two-minute tick to check the least recently
checked women's tournament with an official schedule link and event ID. Each ITF edition becomes due
again after two hours. Browser Run requests share the ITF pacing gate and are audited with `purpose`
set to `order_of_play`.

Each ITF edition keeps its last published schedule at `/wtarg/v1/order-of-play/<tournament-key>`.
The app also reads `/wtarg/v1/order-of-play` and can use the bundled schedules.

### Collector failure diagnostics

For a failed normalized batch, search the private Worker logs for `WTARG canonical batch failed` and the
collector job ID. The entry includes the database error, batch number, affected tables and a read-only
check of the lease, journal totals and starting rows after the failure.

The private D1 `wtarg:collector_diagnostic` snapshot uses the collector job ID as its scope. It includes the
GitHub run ID, the failed phase and up to 8 KiB from the end of the collector log when native collection fails.
The cleanup job expires these diagnostics after seven days.

### ITF drawsheet request log

The Worker records each outbound drawsheet attempt, including retries, for 35 days. Each record
has the request start time in UTC, tournament ID, draw, week, HTTP status when available, and
outcome. Valid responses, HTML blocks, HTTP 403 and 429, and other outcomes remain distinct.
The same record tracks whether the drawsheet was saved or the draw became eligible for native
fallback. The log covers the Worker's requests.

The draw queue checkpoints request details while its slot is active. The Worker appends those
details to hourly D1 buckets together when the queue drains or the next slot starts. The existing
expiry cleanup removes old buckets. Daily records retain their queue totals and earlier aggregate
counts. The `draws_unchanged` counter indicates a successful check that reused the saved payload.

Run this read-only query to list every recorded request for a Madrid date. Set the two scope
bounds to the start of that date and the next date. The time gap is measured between consecutive
recorded requests in the selected window.

```sql
WITH requests AS (
    SELECT json_extract(a.value, '$.timestamp') AS timestamp_utc,
        json_extract(a.value, '$.event_id') AS event_id,
        json_extract(a.value, '$.draw') AS draw,
        json_extract(a.value, '$.week') AS edition_week,
        json_extract(a.value, '$.outcome') AS outcome,
        json_extract(a.value, '$.http_status') AS http_status,
        coalesce(json_extract(a.value, '$.counts.retries'), 0) AS retry,
        coalesce(json_extract(a.value, '$.counts.draws_saved'), 0) AS saved
    FROM wta_snapshots s CROSS JOIN json_each(s.payload_json) a
    WHERE s.kind = 'wtarg:itf_drawsheet_attempts' AND s.scope >= '2026-12-08' AND s.scope < '2026-12-09'
      AND json_extract(a.value, '$.draw') IS NOT NULL
)
SELECT *, round(86400 * (julianday(timestamp_utc) -
    julianday(lag(timestamp_utc) OVER (ORDER BY timestamp_utc))), 3) AS seconds_since_previous
FROM requests ORDER BY timestamp_utc;
```

### Daily ITF drawsheet report

Run this read-only query on the shared D1 database for the December 7–13, 2026 rollout week.
It combines the earlier daily counters with the new request records, including on the deployment
date. Each row represents one Madrid day. A day with no counter or request record is labeled
`no data`.

```sql
WITH RECURSIVE days(day) AS (
    VALUES('2026-12-07') UNION ALL SELECT date(day, '+1 day') FROM days WHERE day < '2026-12-13'
), metrics AS (
    SELECT d.day, c.key, c.value
    FROM days d JOIN wta_snapshots s ON s.kind = 'wtarg:itf_drawsheet_daily' AND s.scope = d.day
    CROSS JOIN json_each(s.payload_json) c
    UNION ALL
    SELECT d.day, c.key, c.value
    FROM days d JOIN wta_snapshots s ON s.kind = 'wtarg:itf_drawsheet_attempts'
        AND s.scope >= d.day AND s.scope < date(d.day, '+1 day')
    CROSS JOIN json_each(s.payload_json) a CROSS JOIN json_each(a.value, '$.counts') c
), totals AS (
    SELECT day, json_group_object(key, total) AS payload_json
    FROM (SELECT day, key, sum(value) AS total FROM metrics GROUP BY day, key)
    GROUP BY day
), daily AS (
    SELECT d.day, CASE WHEN totals.day IS NULL THEN 'no data' ELSE 'recorded' END AS status,
        json_extract(payload_json, '$.slots_started') AS slots_started,
        json_extract(payload_json, '$.draws_queued') AS draws_queued,
        json_extract(payload_json, '$.draws_checked') AS draws_checked,
        coalesce(json_extract(payload_json, '$.requests'), 0) AS requests,
        coalesce(json_extract(payload_json, '$.valid_draws'), 0) AS valid_draws,
        coalesce(json_extract(payload_json, '$.draws_saved'), 0) AS draws_saved,
        coalesce(json_extract(payload_json, '$.http_403'), 0) AS http_403,
        coalesce(json_extract(payload_json, '$.http_429'), 0) AS http_429,
        coalesce(json_extract(payload_json, '$.html_blocks'), 0) AS html_blocks,
        coalesce(json_extract(payload_json, '$.retries'), 0) AS retries,
        coalesce(json_extract(payload_json, '$.recovered_after_block'), 0) AS recovered_after_block,
        coalesce(json_extract(payload_json, '$.blocked_after_retry'), 0) AS blocked_after_retry,
        coalesce(json_extract(payload_json, '$.fallback_eligible'), 0) AS fallback_eligible,
        coalesce(json_extract(payload_json, '$.unpublished_draws'), 0) AS unpublished_draws,
        coalesce(json_extract(payload_json, '$.invalid_payloads'), 0) AS invalid_payloads,
        coalesce(json_extract(payload_json, '$.redirects'), 0) AS redirects,
        coalesce(json_extract(payload_json, '$.timeouts'), 0) AS timeouts,
        coalesce(json_extract(payload_json, '$.network_errors'), 0) AS network_errors,
        coalesce(json_extract(payload_json, '$.other_http_errors'), 0) AS other_http_errors,
        coalesce(json_extract(payload_json, '$.storage_errors'), 0) AS storage_errors
    FROM days d LEFT JOIN totals ON totals.day = d.day
)
SELECT *, round(100.0 * (http_403 + http_429 + html_blocks) / nullif(requests, 0), 1) AS blocked_percent
FROM daily ORDER BY day;
```

For a limited manual repair, pass up to three active tournament keys in the collector's
`repair_itf_entries` input. Use `website` to apply the reviewed match-date corrections and build
the current website from the saved data. These runs leave the match-history catch-up boundary in
place and use the same release validation and write reserve as the full collector.
The `website` mode works from saved data and can publish during the provider cooldown. It keeps
the current provider schedule and rejects provider pacing requests.

This workflow updates data, not website code. The separate manual website-code workflow is
prepared in `.github/workflows/cloudflare-website.yml`; see [WEBSITE.md](WEBSITE.md). It remains
gated off and requires a matching accepted code/data generation before publishing. Complete its
rollout before switching away from the legacy Pages job. GitHub runner availability determines
when queued work actually starts.

The prepared WTA ranking layout uses a separate immutable file dataset. Once enabled, the Cloudflare
collector checks an accepted current week daily after Madrid noon, with the existing Monday
publication retry and frozen-week
follow-up rules. Historical weeks are not routinely fetched again. Only changed ranking content
creates another static-file deployment; other two-hour collections reuse its verified URL. See
[RANKING_FILES.md](RANKING_FILES.md) for the file contract, completed hosting setup and remaining rollout checks.

The collector stays outside an ordinary Worker because the Step 2 feasibility pilot did not prove
complete ITF browser collection or native WTA PDF parsing there. Existing local WTA collection is
retained too; this step does not claim that every native Python request already reuses the shared
JavaScript WTA source cache. Provider changes require their own parity evidence.

## Durable inputs and accepted releases

Each run claims a private lease before requesting providers. It restores the complete accepted
source checkpoint into a new isolated directory and verifies every compressed/raw hash and size.
The active inventory has 45 files and declares `inventoryVersion: 3`. Version 2 has 46 files,
including the retired ITF rankings cache. Version 1 has 48 files, including the two retired AO race
files. After restoring a legacy checkpoint, the runner drops retired files from its isolated working
copy, applies reviewed authored inputs, and runs the transactional collector there.
Repository `data/`, local authored edits and the deployed site are not its working directory.

Retiring the authored AO files requires the exact reviewed `WTARG_AUTHORED_REVISION`. Deploy the
Worker with version 3 support before enabling a runner that publishes version 3. Use
[`retire-itf-rankings.sql`](worker/retire-itf-rankings.sql) after version 3 is accepted and while no
collector owns the publication lease. This removes only the retired series' normalized rows and week
metadata. Older recovery checkpoints and the immutable initial import retain their original bytes.

Source files use deterministic gzip and bounded, content-addressed chunks. The four WTA ranking CSVs
use binary static files outside D1; other sources retain bounded base64 D1 chunks. Unchanged files
reuse their existing bytes. The checkpoint preserves exact CSV/JSON bytes, including historical
rankings, missing point values, canonical identities, draw/entry state and frozen metric evidence.
This is recovery storage, not just the public frontend feed.

New accepted checkpoints also carry `matchHistorySince`, the earliest collection-start boundary
still requiring reconciliation. Production sealing seeds it from the independently verified legacy
producer job's start. The runner permits catch-up through the previous Madrid week. When a draw job
finds a previous-week boundary, or a full job finds one after the ITF window narrows, it runs the two
match loaders in a dedicated transaction. The ITF loader keeps the required week in scope and the
WTA loader reads the accepted calendar. The other full-cycle work resumes after the recovered
checkpoint is accepted. Use `catch_up_match_history` on a manual run to retry only this transaction.

The private collector JSON includes `itf_history_reconciliation` after full runs and match-history
recovery. It compares recent Argentine ITF singles results by tournament, draw type and draw week.
It lists archive-only and Cloudflare-only match IDs, dates and scores that differ, and unfinished
draws within the Worker's retained draw-status window. Older draw statuses can be unknown.

Dispatch **Collect Cloudflare Data** with `catch_up_itf_gaps` to recover archived gaps in ended
singles draws. For a finished draw with results missing from the archive, the collector imports
those matches and their recorded dates from Cloudflare's saved data. For an unfinished draw, it
checks the selected draw for new results. Publication checks that every accepted match date and
score survives. The catch-up preserves the match-history coverage boundary so the regular collector
can continue. Review the report through a full tournament week with qualifying and late finishes
before retiring routine collection.

A successful full or catch-up transaction advances the boundary to its start. The collector also advances
it when the only warnings concern missing singles WTN coverage. Other degraded runs keep the
previous boundary. Historical checkpoints without this metadata remain restorable, but
cannot start Cloudflare collection until a reviewed boundary is supplied by production sealing.

This is a necessary stale-gap check, not proof that every match is complete. It does not backfill
old events, recover observations that were never made, or certify late results from long events.
If a freeze exceeds the native windows, perform a separately verified bounded historical recovery
before enabling collection; changing a capture timestamp cannot substitute for that recovery.

Only changed normalized rows are sent to the 19 `wtarg_*` tables. WTA player ranking rows are not
duplicated in SQL: week metadata, publication status and checksums reference the complete immutable
weekly files. Mechanical normalization
timestamps do not cause a complete reimport. Fixed table/column allowlists, exact before-images,
foreign keys, consecutive batch IDs and immutable batch hashes protect those updates. Runtime
coordination records cannot be overwritten through this path.

Verified provider IDs preserve SQL player keys when an ITF player receives their first WTA ID.
The checkpoint carries the reviewed key map into subsequent rebuilds. Conflicting mappings fail
instead of merging players by similar names or leaving historical references behind.

Every batch saves an undo journal in the same transaction as its mutations. An interrupted or
rejected update must undo those batches in reverse order before another provider collection starts.
Recovery refuses independently changed rows instead of deleting them. Permanent history and frozen
metrics are not pruned to fit a current view. Pending GM work survives retirement; completed GM work
becomes a completed audit record.

Native Static Assets are read-only during a Worker request. Ranking resources therefore use an
immutable Cloudflare Pages deployment, verified before the release is accepted. Other changed public
resources use D1 chunks. Unchanged static and D1 resources reference their original accepted parts; references
stay direct across later generations instead of copying the same resource at every refresh.
The browser keeps its existing version-pinned URLs and verifies hashes regardless of backing store.
Weekly ranking metadata uses stable `ranking-assets:wta_singles:<date>:<sha256>` references resolved
within the accepted immutable dataset. Its origin never replaces the original CSV bytes or labels.

Website scripts/styles use a code-version URL; bundled data uses its own baseline-version URL.
Both eager and lazy static scripts carry integrity hashes. This prevents a browser cache from
combining an old loader or ranking bundle with a newer generated page. An accepted update uses
one guarded reload, preserving the current section and URL filters.

Publication checks the complete staged chunk inventory and normalized journal. It atomically
switches both the source checkpoint and public read-release pointers and completes the job.
Only finished, promotable `success` or `degraded` native transactions can publish. Degraded accepted
updates show a generic limited-source notice; `partial`/`failed` transactions keep the previous
accepted data. A receipt makes a retried commit safe after a lost response.

## Leases, pacing and budgets

The runner renews its three-minute lease every thirty seconds. It stops its owned child process
group if the heartbeat fails or the bounded run times out. Lease tokens and base checkpoint
identity fence late writers. GET requests never start collection or write job state.

Opt-in pacing coordinates provider requests across Python subprocesses through D1. Native quiet
periods and backoff remain in place. HTTP redirects/retries and browser fallbacks are paced;
blocked responses persist backoff so a new process cannot reset the protection. Private pacing
failures stop the opted-in collector rather than falling back to an uncoordinated request.

The collector reserves up to 80,000 modeled writes per UTC day. Cloudflare counts actual D1 writes
across the account. Before writing normalized rows, the collector checks that the full publication
fits its remaining reserve, including new source chunks, public parts and commit overhead. The
local delta planner also checks its own allowance. The undo journal has a 20 MiB ceiling, and
storage, body and response limits apply before acceptance.

The Worker checks the lease, journal totals and every row in one guard statement per batch.
The reserve allows ten writes per changed row and eight per batch, including rollback.
New entry lists use provider IDs for row identity when available. Existing positional keys
stay valid until their rows naturally retire. Routine collectors retain the last-seen entry
baselines in the lossless source checkpoint and publish confirmed withdrawals to D1.
The private run report includes planned changes by table.
Failed Actions runs also show the failing phase and a safe reason in the step log, including
the Cloudflare operation and HTTP status for rejected requests. Detailed provider issues stay
in the existing report artifact.

After deploying a Worker that advertises static history support, set the GitHub Actions
repository variable `WTARG_STATIC_HISTORY_ENABLED` to `true` to include public match history in
the existing immutable Pages bundle. The collector verifies newly uploaded history parts before
accepting the release. A history change can trigger a Pages deployment, so review deployment
volume during rollout. Runners keep using the D1 publication path when this setting is off.

Cleanup is bounded and restricted to this collector's snapshot namespaces. It preserves current
and previous accepted generations, static backing proofs, active staging, pending undo and verified
WTN observations. Historical tennis records, frozen metrics and the other two websites' data are
outside that cleanup. Account storage, actual billed writes and Worker CPU still need measurement
before enabling production. See [the official D1 limits](https://developers.cloudflare.com/d1/platform/limits/).

## Storage safeguards

The collector completes a guarded cleanup sweep before claiming work and again after claiming,
before restoring sources or fetching providers. It also cleans after accepted saves, failures and
completed rollback. A sweep has a 200-request bound; an unfinished or unverifiable sweep stops new
collection. Failed uploads cannot silently accumulate while successful saves are awaited.

The private read-only `/storage` endpoint measures the whole shared database using D1's documented
[`meta.size_after`](https://developers.cloudflare.com/d1/worker-api/return-object/). The default
WTARG ceiling is **400,000,000 bytes**, with a separate **32 MiB recovery reserve**. An explicitly
reviewed `WTARG_STORAGE_LIMIT_BYTES` can lower that ceiling or raise it only as far as 450,000,000.
These are local safeguards, not an account-wide quota reservation or automatic plan upgrade.

After the native collector finishes, `/preflight` checks the exact new manifests and a bounded
normalization budget before any normalized rows change. It counts only missing source chunks and
new public parts, includes conservative page/index/metadata growth, and reserves recovery space.
Growing uploads and normalized batches check current size again. Unknown size, changed plans or
insufficient room fail closed and retain the accepted release. No historical tennis rows, frozen
metrics, verified WTN observations or other websites' data are deleted to make an update fit.

Cleanup uses one guarded deletion statement for each bounded group. Normalized batches contain at
most eight rows, leaving room for validation and undo queries under the Free per-request query
limit. Referenced D1 parts remain available individually; retaining one resource does not retain
all unrelated parts from its original release.

The physical database size can remain high after deletion if SQLite keeps reusable pages. The
guard does not assume those pages are immediately released. It can therefore require a storage
review even after cleanup. Other applications' later writes and actual Cloudflare page growth still
need monitoring before production is enabled.

## Singles WTN and alerts

The collector verifies a rolling 55-week WTA and ITF singles archive. Its public ledger and compressed
recovery copy follow the accepted release in the existing immutable ranking-file bundle. The website
ships an accepted copy and reads the latest accepted archive when Points Breakdown opens.

Special Ranking checks use a separate three-calendar-year singles history ending on the last verified
match date. The seed covers 21 December 2023 through 21 December 2026. The collector uses the seed
to extend older two-year snapshots and replaces overlapping editions with the latest verified results.
As matches age out, it retains each player's most recent earlier event to date a break crossing the
cutoff. The collector saves this history as `entry-special-history.bin` and publishes the estimated
windows as `entry-special-rankings.json`. Both files follow the ranking bundle's checksum checks.

The estimate follows sections VIII.A.3 and VIII.C of the WTA Rulebook. It uses the last event's end,
the first published ranking after its points were processed and the week containing the first return
match. An absence must reach 26 weeks. For a medical absence or compulsory military service, the
52-week usage period starts at the earlier of the return and week 104. The expiry week is inclusive.
The history can show a second absence of at least 13 weeks. Only an ITF acceptance position can
corroborate an estimate that depends on a possible medical freeze. The 156-week limit still applies.
Official entry lists take priority. Singles results alone cannot establish the reason for an absence,
the WTA's approval of a freeze, prize money withdrawals or remaining uses.

For WTA lists the Worker checks for a gap of more than ten places or an unranked player below ranked
entries. It can infer an SR from a dated window or an official Australian Open SR for an earlier
event using the same season and ranking date.
An ordinary deadline rank at least as good as the estimated SR takes precedence for inferred entries.
The Worker orders each section by entry rank, with ordinary rankings first on a tie. The official
Australian Open PDFs supply their own order. When only the SR marker is available, the entry column
shows `SR`.

For ITF singles lists the Worker checks the published order when serving the saved roster. A blank
rank or a deadline rank worse than the next direct acceptance can display a number such as `218 (SR)`.
The estimate must fit the surrounding ranks in the same section. The first position only needs a
ranked successor. A blank rank at the end of a section can follow a ranked player.
The Worker uses the tournament week and a verified singles history at most 14 days old. Published
ranks and explicit entry types take priority. The estimated entry rank has its own tooltip and the
seeding calculation uses the ordinary ranking.

The Points Breakdown email compares all WTA singles totals at the publication cutoff and includes
newly effective deductions and zeros. Provider gaps leave the last verified cutoff in place and
trigger a coverage alert. Collection retries those results before reporting an audit as complete.

Every Monday at 13:00 Madrid time, the collector checks the accepted audit for that day's ranking.
If the comparison is missing and the ranking is available, it uses the same once-daily retry as
the manual Points Breakdown job. An accepted comparison or an earlier retry skips the run before
the collector requests a publication lease. GitHub may delay the scheduled start.

New verified WTA entry lists are checked against deadline rankings and the estimated direct-acceptance
cutoff. The email marks potential penalties for review. Scoring uses completed draw results and the
first effective ranking cutoff. A new zero must uniquely explain the change in the official ranking gap.
WTA 500 screening also accounts for the season commitment.
Grand Slam screening uses the latest verified Tennis Australia singles and qualifying lists.
For Australian Open qualifying it uses the latest verified Worker PDF field or the
[offline qualifying snapshot](../web/ao27-qualifying.json).
The main-draw record supplies the start date, ranking week (`entryRankDate`) and last direct acceptance.
The collector checks both rosters using the same edition key and its `#qual` counterpart. The published WTA
entry feed is optional for this check. Wild cards, special rankings and qualifying entries cannot raise
the cutoff. An absent player within that range needs review for acceptance and eligibility before a zero
can be considered.

A current singles draw qualifies a player for a first WTN. The collector checks saved
ITF entries first, then queues a singles profile lookup if the value is still missing.
Later refreshes require a WTN older than five days and a singles draw in the previous week.
For a published next-week singles draw, the collector checks this week's singles rosters
as soon as the draw is available.
The collector checks up to 40 players per run. Doubles draws never enqueue profile lookups.
Verified profile observations and negative checks are independently recoverable when the broader
run fails. Their original observation/check dates survive; recovery does not manufacture freshness.
Positive evidence and later negative checks merge independently so replaying an older cached value
cannot erase a newer verified value.

Independent observations use private, bounded pages. Failed uploads remain in a durable local
pending file, written before upload. The GitHub workflow saves only its outcome summary, email
report and pending checkpoint in a seven-day artifact. Before collecting, it restores the latest
same-branch prior artifact using the existing GitHub token with read-only Actions permission.
Reruns use `run_attempt` as well as `run_id`; a failed recovery cannot mask an earlier recoverable
checkpoint. Recovery validates bounded ZIP members and signed redirects without forwarding the
GitHub token to storage hosts. It stops before providers if recovery is uncertain or more than
1,000 artifact metadata records would need scanning.

The Cloudflare Worker delivers meaningful-change emails and failure or degraded alerts, including
affected singles-player profile links and reasons. Public status receives generic summaries. The
local rehearsal keeps reports in its local artifacts.

## Reviewed authored corrections

The active configuration/manual files remain Git-authored. Replacing their saved content requires
`WTARG_AUTHORED_REVISION` to match the explicitly approved Git revision. Normal collection cannot
approve its own authored changes.

The identity registry contains both authored corrections and automatic discoveries. Commit a reviewed
patch under `cloudflare/identity-patches/` alongside registry changes. Use `updates` for full records
with the exact previous name and hash and `additions` for new records. Version 1 pins the accepted
source and registry hashes. Version 2 pins the accepted registry and the proposed Git registry hashes,
so updates to other checkpoint files can continue while the patch awaits approval. Version 3 groups
up to ten bounded batches under the same pins and publishes them together after validation. Each batch
can affect up to 256 records, including up to 100 existing records. Scheduled collection uses the
previously approved registry until the dedicated patch run accepts the proposed Git revision.

A version 2 or 3 update can include `mergeFrom` with the exact previous name and hash of a provider
duplicate. A WTA-only duplicate requires the same birth date and country as the surviving WTA record
and preserves its primary WTA ID. The surviving record retains every provider ID and previous name.
Publication moves the duplicate's IDs and updates normalized references while retaining previous
database records used by historical data.
For a reviewed ITF duplicate with a different country, include its exact `previousCountry` in
`mergeFrom`. The WTA record keeps its country and primary ID. If an incorrect WTA link also
supplied the donor's display name and birth date, `transferWtaFrom` can include the exact
`restoreItfName` to restore the donor's ITF name and clear the transferred birth date.
Use the `wtarg_player_id_coverage` view for WTA and ITF ID counts. It excludes historical merge records
whose exact provider ID now resolves to a different player, and still shows active players with missing
IDs. Collection rejects a normalized WTA or ITF player key with neither lookup link before publication.

After approving the exact `main` revision with `WTARG_AUTHORED_REVISION`, manually dispatch **Collect
Cloudflare Data** with `identity_patch` set to the plan's file name without `.json`. The workflow
binds the committed plan to its checked-out revision and publishes it using the saved checkpoint.
Leave the other collector inputs empty. The patch run keeps the accepted match-history coverage and
leaves provider collection to the regular schedule.

## Local rehearsal

Prepare a complete isolated baseline and source seed with the locked environment:

```powershell
.venv\Scripts\python.exe -B -m cloudflare.prepare_collector_preview
```

This freezes current inputs, reimports and reconciles all domains, renders original/restored data
offline, and prepares a public read plan, `collector-seed.json` and streamed `normalized.ndjson`.
It writes only ignored `cloudflare/.local/` output. The latest paths are in
`cloudflare/.local/step5-latest.json`.

From `wta-tracker`:

```powershell
$preview = Get-Content '../tenis-fem-arg/cloudflare/.local/step5-latest.json' -Raw | ConvertFrom-Json
node cloudflare/worker/preview-wtarg.mjs --release $preview.output --site $preview.site --collector-seed $preview.output --port 8766
```

Open `http://127.0.0.1:8766/` and choose a section. The local Worker has isolated D1, a temporary
collector credential and blocked outbound provider requests. Refresh can queue work; the preview
does not silently run a real browser collection. Stop the terminal with Ctrl+C. Omitting
`--collector-seed` keeps the preview's collection controls disabled.

## Local validation

The full Python suite passes 729 tests and 64 subtests; the shared Worker regression suite passes
163 tests, including the existing Haute Cadence and Tracker routes. Ruff passes for changed Python
files. The local SDK-to-Worker rehearsal changed one ITF entry rank and produced exactly one
normalized operation. The exact updated player/section/position/rank appeared in the accepted public
bootstrap and in an independently restored source checkpoint. All 48 source files restored with
verified hashes; repository data remained unchanged. An immediate second claim respected the
two-hour gate. The native render made zero provider requests.

The final offline comparison matched all 76 generated files (89,910,739 bytes per tree) between
original and restored data. Real Chrome then opened all thirteen sections against the complete
local Worker seed: 13,428 identities, 36 tournaments, 42,346 history rows and all 45 published
2026 ranking weeks. Refresh queued work, disabled the control and retained its shared two-minute
deadline after reload; a second POST returned 429 without extending that deadline. Desktop/mobile
status placement passed. Blocking the manifest restored the complete bundled snapshot with no
runtime errors. A separate same-URL tampered identity bundle was rejected by Chrome's integrity
check, with a visible failure and no mixed application activation. External HTTPS was blocked, so
external flag images were not part of that check. The ignored local report is
`cloudflare/.local/step5-browser-report.json`.

The storage follow-up passes 120 focused Python tests and 181 shared-backend tests, including
failed-stage cleanup, pointer/lease races, missing size metadata, near-capacity refusal, immutable
retries, declared normalization-budget enforcement and Free per-request query counts. A separate
full-baseline HTTP rehearsal reused all 48 public resources without copying their parts, exercised
one unchanged normalized row through the real journal protocol, and grew the isolated database from
191,795,200 to 191,873,024 bytes (77,824 bytes). All 48 public resource hashes and all 48 restored
source files verified after cleanup; repository data stayed unchanged. Real Chrome loaded all
thirteen sections through the reused D1 backing and retained the new release after reload, with no
runtime/integrity errors. Results are in `cloudflare/.local/storage-http-report.json` and
`cloudflare/.local/storage-browser-report.json`.

The subsequent file-first ranking verification passes 763 Python tests, 64 subtests and 193 shared
backend tests. Its local baseline has zero WTA player-ranking SQL rows and restores the four ranking
CSVs through immutable static recovery files. D1 falls from about 192 MB to 126 MB. All ranking
records, all 76 generated website files and all 48 source-file hashes remain accounted for; see
[RANKING_FILES.md](RANKING_FILES.md) for the updated measurements and separate live verification of
the published ranking files. The full migration remains disabled.

These checks use local SQLite/Miniflare and an offline fixture in place of provider collection.
They do not establish live ITF/WTA parity for a new execution environment or measured production
D1 CPU, storage, row billing or GitHub scheduling behavior.

## Before Step 6

The production package and its interrupted/resumed local rehearsal are described in
[PRODUCTION_IMPORT.md](PRODUCTION_IMPORT.md). Its 1,213 batches model twelve daily import allowances;
202 batches / 50,138 canonical rows are now staged remotely, with 59,700 writes reserved for UTC day
2026-11-15. The latest daily budget stopped further work; rerun the importer
after the server's UTC date changes. Fresh catch-up before acceptance remains separate rollout work.

GitHub now has `WTARG_API_URL` and `WTARG_COLLECTOR_TOKEN`. The same secret is staged on undeployed
Worker version `747a09bf-7b48-4a6f-a93b-f20883b861dd`; active Worker traffic is unchanged. The
temporary encrypted local handoff was removed. Before promoting reviewed Worker code, verify that
its version includes the matching secret. Neither collection gate has been enabled.

Complete the hidden baseline import before acceptance. The website-code path is prepared in
[WEBSITE.md](WEBSITE.md). Fresh catch-up, guarded first acceptance and post-commit recovery remain
rollout prerequisites; see [CUTOVER.md](CUTOVER.md). A normal collector claim cannot create the first
accepted checkpoint. Measure shared account usage and reserve
enough space for staged data and rollback before selecting the write budget. Only then enable both
the Worker flag and the repository gate. This preparation creates no paid resource, publishes no
Worker/site, enables no workflow and leaves the legacy production data path running.

The private resumable catch-up, first-acceptance and exact migration-rollback commands are now
implemented for local rehearsal. Their 40,000-write cutover allowance shares a 60,000-write planning
pool with initial-import and collector reservations. Persistent maintenance blocks regular collector
mutations and cleanup while a partial migration owns the database. Remote mutations require a
separate clean reviewed production package and independently verified final legacy provenance;
today's dirty-workspace package cannot activate production. The routine collector's single-run
write limit is unchanged; measure ordinary and large update costs before enabling that schedule.

The following original capacity figures describe the earlier SQL-working-set/D1-CSV design, before
the file-first ranking change. They remain a comparison, not the current baseline. The four ranking
CSV recovery files and their approximately 63 MB of D1 payload are now external static files.

The original capacity check prompted the safeguards above; it is not a promise that every possible
update fits D1 Free. Its nineteen normalized tables and indexes occupied 117,915,648 bytes. One source
checkpoint uses 67,926,635 JSON/base64 payload bytes and all public resource parts use about
60,331,161 bytes. Current, previous and staged copies with no chunk reuse, plus the 20 MiB undo
reserve, total about 523.66 million bytes **before snapshot rows/indexes, database page overhead or
the other websites**. Retaining the full Step 3 compatibility database raises this to about
549.64 million bytes. This does not provide safe headroom under the 500 MB free limit.
Three generations described the earlier unguarded sizing scenario. Failed staging or delayed
cleanup could retain more; the new cleanup gate and capacity checks stop new updates in that case.
The original local measurements are in
`cloudflare/.local/step5-capacity-estimate.json`.

Ordinary updates reuse unchanged source chunks and static archives, so that conservative peak is
not a measured normal run. Before rollout, measure actual shared usage and establish a bounded
staging/storage plan that fits the free allowance. If that requires a different storage service or
paid capacity, discuss it before enabling anything.

A read-only `wrangler d1 info` check on 2026-11-14 reported **4,886,528 bytes** in the existing shared
production database, with **11,054 rows written** and 59,336 rows read over its trailing 24 hours.
This is one database's observed activity, not all-account calendar-day quota usage or a future
capacity guarantee. The measurement report is saved locally in
`cloudflare/.local/storage-production-readonly.json`. No remote SQL, deployment or data update was
performed by that check.
