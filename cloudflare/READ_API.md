# WTARG read API and website adapter

Step 4 prepares the existing WTARG website to read an accepted Cloudflare release. Everything in
this step is local and unpublished. The current website, production database, collectors and
two-hour ITF workflow remain in place.

## What the website reads

The shared Worker source remains in `../wta-tracker/cloudflare/`. Its additional read-only routes are:

| Route | Purpose |
| --- | --- |
| `GET /wtarg/v1/manifest` | Select the current accepted release. |
| `GET /wtarg/v1/releases/<release-id>/manifest` | Read an already accepted, pinned release. |
| `GET /wtarg/v1/releases/<release-id>/resources/<resource>/parts/<index>` | Read one verified public projection part. |

The allowed resources are `bootstrap`, `identities`, `history`, `rankings-latest` and
`rankings-<year>`. These are the same public projections used by the existing website. Raw imports,
authored configuration documents, job diagnostics and provider credentials have no public routes.
Reads do not write to D1 or fetch WTA/ITF. Mutating methods are rejected.

Each release has a code-contract version, source fingerprint, frozen-source timestamp and resource
hashes/byte counts. Stored accepted markers identify the exact manifest bytes. D1 stores bounded
bootstrap chunks in the existing `wta_snapshots` table; larger identities/history/ranking projections
are immutable static assets. No new table is needed for this compatibility adapter.

The release-scoped projection is deliberate: several normalized tables do not yet have an import
generation column. Reading them directly while staging another update could mix old and new data.
Those tables remain the reconciled import foundation; this step does not claim to verify future
normalized query projections or implement ingestion.

## Startup and failure behavior

The browser downloads and verifies the bootstrap and identities before initializing application
scripts. It stages every generated HTML fragment and replaces the data and fragments together.
Schedule, Entry Lists, calendar, races, teams, menus and JavaScript therefore use the same release.
Match history and annual rankings load lazily from that pinned release. No remote script is evaluated.

If initial download, integrity, code-version or markup validation fails, the complete bundled static
snapshot is used. After a remote release is active, a missing lazy resource reports an error and
does not mix in a different static version. Reloading retries the current manifest.

A small accessible status line reports loading, successful loading and failures. Its timestamp is
the source snapshot time, **not a claim that every provider was checked at that instant**. Snapshots
older than two hours receive an age notice; per-source collection freshness belongs to Step 5.

API loading is opt-in. Ordinary builds make no WTARG API requests:

```powershell
.venv\Scripts\python.exe -B build_deploy_site.py --output .site
```

The explicit build option is `--wtarg-api <HTTPS-origin>`, or `/` for a same-origin proxy. The
`WTARG_READ_API` environment variable is equivalent. Do not opt the live website in before the
accepted data and asset binding have been deployed. The Worker separately allows the WTARG HTTPS
origins `wtarg.com` and `www.wtarg.com` for these read routes; existing site refresh restrictions
remain unchanged.

## Prepare and open the local website

From `tenis-fem-arg`, using the existing environment:

```powershell
.venv\Scripts\python.exe -B -m cloudflare.prepare_read_release
```

This reads the latest verified Step 3 baseline, checks its frozen sources and import contracts,
compares restored sources, and renders both source trees offline with a fixed clock. The generated
files must match before it packages the public read resources. Ranking resources retain the existing
compact codec and JSON object order; no provider request or JavaScript evaluation is used to prepare them.

The ignored `cloudflare/.local/step4-latest.json` records the release and complete preview-site paths.
The release directory contains `preview-plan.json`, `manifest.json`, static `assets/`, and a
`verification.json` report. The preview plan's accepted markers are for isolated local use only.
The original Step 3 database is not modified.

The 2026-11-14 rehearsal produced 48 public resources: 22 D1 snapshot rows totaling 5,637,418
payload bytes and 220 static parts totaling 54,712,729 bytes. All 75 generated files
(89,875,697 bytes per render tree) matched between original and restored data. Both renders made
zero network attempts and left their source files unchanged. These are local sizes, not measured
Cloudflare billing, CPU or total production database usage.

From `wta-tracker`, read that pointer and start the preview:

```powershell
$preview = Get-Content '../tenis-fem-arg/cloudflare/.local/step4-latest.json' -Raw | ConvertFrom-Json
node cloudflare/preview-wtarg.mjs --release $preview.output --site $preview.site --port 8766
```

Open **http://127.0.0.1:8766/**. Keep the terminal running; press Ctrl+C to stop it.
The preview uses the real bundled shared Worker, isolated in-memory Miniflare D1, and the prepared
static assets. It binds only to loopback and rejects outbound provider requests. It has no Cron,
remote database binding, production secrets or deployment command. Its runtime compatibility date
is the installed emulator's supported `2026-07-30`; the production date is unchanged.

## Validation

The final local Chrome check opened all 13 data sections, read 13,428 identities and 42,346 match
records, loaded the latest ranking week and all 45 published 2026 ranking weeks, and retained the
accepted release after reload. Blocking the manifest request restored the complete bundled snapshot.
Desktop/mobile status placement and viewport width passed, with no uncaught JavaScript errors.
External HTTPS requests were blocked during browser checks, so external flag images were not tested.

The backend regression suite passes all 136 tests, including existing Haute Cadence/Tracker routes.
All 96 focused Python/browser checks, 36 subtests and 14 Node client integrity cases pass, as does Ruff. The ignored
`cloudflare/.local/step4-browser.json` records the full-data browser result; each release's
`verification.json` records the offline render/source comparisons.

## Remaining work

[Step 5](COLLECTION.md) adds authenticated collection, durable progress, pacing/cooldowns,
failure reporting and the agreed two-hour active ITF interval. Use its collector-enabled preview
to check the Refresh control; the Step 4 command above deliberately keeps collection disabled.
The existing browser/PDF collector remains necessary according to Step 2.

Before publication, measure actual account quota/storage and Worker CPU, validate the native static
asset binding, and refresh/reconcile the source baseline if data has changed. Deploying the shared
Worker must preserve Haute Cadence and WTA Tracker routes. Publishing the asset/data release and
switching the current pointer require their own validated sequence and rollback. Upload and verify
all immutable assets/parts before atomically accepting the manifest and switching its pointer.
Asset requests must remain behind the Worker acceptance gate; keep earlier accepted assets available
for pinned clients and rollback. None of those
production operations is performed by the local preview command.
