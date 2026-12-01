# File-based WTA rankings

The standalone ranking host `wtarg-ranking-files` is configured in the existing Cloudflare account,
and its initial dataset is published and verified. GitHub variables `CLOUDFLARE_ACCOUNT_ID` and
`WTARG_RANKING_PAGES_PROJECT` and the secret `CLOUDFLARE_PAGES_API_TOKEN` are configured.
The full WTARG migration and scheduled uploads remain disabled. The existing updater, website and
Worker are unchanged; no Git changes were pushed. Hidden WTARG database staging has started
separately: 88 of 1,213 batches are loaded, with no acceptance/current pointers. See
[PRODUCTION_IMPORT.md](PRODUCTION_IMPORT.md). This setup requires no R2,
additional database or paid feature.

## Data layout

The WTA ranking history lives in an immutable static dataset:

- `history/<week>-<sha256>.json` preserves every weekly ranking, including null points and original
  source labels/formatting overrides.
- `public/rankings-<year>/<part>.json` and `public/rankings-latest/<part>.json` preserve the website's
  existing compact public projections.
- `source/<sha256>.bin` contains deterministic compressed recovery chunks for all four ranking CSVs.
  Restoration recreates the exact original bytes and verifies both compressed and raw checksums.
- `manifest.json` names the complete weekly, public and recovery inventories. Its SHA-256 is the
  dataset's `bundleId`.

Only official WTA ranking data enters this package. The publisher rejects undeclared files,
symlinks, executable Pages functions and files above the static-file size/count limits. Private
diagnostics, WTN data, authored configuration and player identity corrections stay in their protected
storage paths. Retired AO race documents remain recoverable from the original checkpoint and Git.

D1 keeps WTA week dates, publication state, row counts and checksums in `wtarg_ranking_weeks`.
It has no duplicate WTA per-player ranking rows. ITF ranking rows are unchanged. Stable logical
archive pointers have the form `ranking-assets:wta_singles:<week>:<sha256>`; the accepted source
context supplies the immutable dataset origin. Older accepted contexts retain their own origin.

## Checks and publication

The existing updater still runs every two hours. Once enabled, the Cloudflare collector sets
`WTARG_DAILY_RANKINGS=1` in its isolated subprocess: accepted current-week rankings are checked once
per Madrid day after noon,
including weekends. Pending publication still retries after the Monday 10:00 window; an early
Monday frozen result can receive its existing noon follow-up. Failed daily rechecks retain the
accepted rankings and record their attempt without triggering another check every two hours.
Historical incomplete CSV rows are not routinely repaired through API fetching in this mode.
The ordinary legacy collector retains its existing behavior.

Every run prepares a deterministic ranking package. If its `bundleId` matches the previous accepted
dataset, the publisher verifies its existing manifest and reuses it. Changed ranking content is
uploaded to the dedicated Direct Upload Pages project. Its unique hash deployment URL is saved;
the changing branch alias is never used. Cloudflare documents these URLs as
[atomic and retained across later deployments](https://developers.cloudflare.com/pages/configuration/preview-deployments/).

Only after the uploaded manifest verifies can the collector submit its D1 storage preflight,
normalized changes and accepted-release commit. The Worker verifies the bundle against the source
and public descriptors, then checks every WTA week against its SQL metadata before acceptance.
Missing/corrupt files, failed deployment, changed Git revision or lost lease keep the previous
accepted release active. Superseded Pages deployments must remain available while accepted/pinned
source or read generations reference them; this implementation does not delete deployments.

## Prepare and review locally

```powershell
.venv\Scripts\python.exe -B -m cloudflare.prepare_collector_preview
```

This writes only ignored `cloudflare/.local/` output and performs no deployment or provider request.
The full import/restore/render comparison must pass before it packages the data. Its latest paths
are in `cloudflare/.local/step5-latest.json`; `ranking-assets.json` in that release points to the
local static package. The preview uses a clearly local-only simulated Pages origin and intercepts
all ranking-file fetches through Miniflare. It does not contact that origin on the Internet.

From `wta-tracker`, start the complete website:

```powershell
$preview = Get-Content '../tenis-fem-arg/cloudflare/.local/step5-latest.json' -Raw | ConvertFrom-Json
node cloudflare/preview-wtarg.mjs --release $preview.output --site $preview.site --collector-seed $preview.output --port 8766
```

Open `http://127.0.0.1:8766/`; stop the terminal with Ctrl+C after review. Provider requests are
disabled. The fake origin in a local seed must never be imported as a production reference.

## Completed ranking-host setup and remaining rollout

The dedicated **Direct Upload** project `wtarg-ranking-files` exists without Git integration.
Its static files are public, and the repository's account/project variables and Pages publishing
secret are configured. The token was registered at `2026-11-14T20:26:32Z` using GitHub's encrypted
secret storage; the temporary encrypted local token and one-off credential helpers were removed.
Token setup follows the official
[Direct Upload CI instructions](https://developers.cloudflare.com/pages/how-to/use-direct-upload-with-continuous-integration/).

Keep the complete WTARG migration disabled until these remaining checks are complete:

1. Prepare the production source/read baseline using the verified real deployment reference.
   Preserve the local preview's fake reference separately. Import only the new file-first baseline,
   keeping the existing daily import/write allowance. The package and first hidden D1 slice are
   complete; daily continuation is not scheduled. See [PRODUCTION_IMPORT.md](PRODUCTION_IMPORT.md).
2. Verify the prepared collector credentials, API configuration and separate website-code publishing
   path described in [COLLECTION.md](COLLECTION.md). The Worker secret is currently staged only in
   an undeployed version. The shared Worker's configured ranking project must
   match `wtarg-ranking-files`, which is already its implementation default.
3. Finish the shared Worker/site deployment, rollback and live-provider checks. Then enable
   `WTARG_CLOUDFLARE_ENABLED` after review. It remains disabled by this work.

Changed ranking inputs at the final freeze have a separate bootstrap path:
`cloudflare-cutover-rankings.yml` (`Publish Reviewed Cutover Rankings`) is manual-only and uses the
existing Cloudflare Pages token stored in GitHub while collection remains disabled. It reconstructs the exact
reviewed Git/data-state sources, checks the expected source and ranking-bundle hashes before
publishing, and hands off only the public reference/full-verification metadata. It does not need an
accepted D1 checkpoint, fetch providers or enable collection. The workflow is prepared locally and
has not been dispatched. See [CUTOVER.md](CUTOVER.md) for the sealing and acceptance order.

The existing Wrangler OAuth login has Worker/D1 permissions but lacks Pages permissions. The
Pages-only token was used for the initial upload and is configured for future GitHub uploads. Its
Pages Edit permission is scoped to the account; it is not restricted to this one project. Keep it out of chat,
tracked files and deployment reports. Future replacements should go directly to GitHub's encrypted
secret storage, with any encrypted temporary local handoff removed after verification.

The prepared workflow uses Node 24 and pinned Wrangler 4.160.1. Its collector step enables
`WTARG_RANKING_PUBLISH_ENABLED=1` only inside that already gated workflow. Local Python imports and
preview preparation never enable publishing, even if Wrangler is logged in. Pages credentials are
removed from the native provider subprocess; collector credentials are removed from the publisher.

Cloudflare Pages Free currently supports 20,000 files per deployment, 25 MiB per file and unlimited
active preview deployments. These limits are checked during packaging; see the
[official Pages limits](https://developers.cloudflare.com/pages/platform/limits/). Account-wide usage,
live collector publication time and Worker CPU still require the migration rollout checks.

## Live ranking-host verification, 2026-11-14

The canonical dataset is available at the
[verified immutable deployment](https://e34e4950.wtarg-ranking-files.pages.dev/manifest.json), with bundle
`a79ff17bc76f8180117b5dfe9d514f10e0231c0128a49cf2fd3c7faff4d0d848`.
The report dated `2026-11-14T20:28:13Z` verifies every public file's complete size and SHA-256:
**2,670 files / 213,412,579 bytes** in 111.547 seconds. They contain 2,277 weeks, 2,381,371 ranking
rows, 45 public resources and the four exact CSV recovery sources.

Real publication caught a logging-level issue: Wrangler prints its deployment URL at `log` level,
so the publisher now uses `WRANGLER_LOG=log` instead of `info`. A second real publisher run succeeded
at [another immutable deployment](https://ab52012f.wtarg-ranking-files.pages.dev/manifest.json) of the
same bundle. The canonical reference remains the initial deployment verified file by file.
All 19 focused ranking-publisher tests and Ruff pass.

Non-secret evidence is retained under ignored `cloudflare/.local/`: `ranking-production-reference.json`,
`ranking-deployment-verification.json`, `ranking-hosting-setup.json`, `ranking-github-setup.json` and
`ranking-publisher-tested-reference.json`. Hosting and publishing credentials are configured;
scheduled uploads and the full migration remain disabled.

## Local verification, 2026-11-14

The prepared dataset contains all 2,381,371 WTA ranking records in 2,277 weekly archives, plus the
existing public year/latest projections and exact four-file CSV recovery. Its 2,670 static files
total 213,412,579 bytes; every file is below the individual static-file limit. No WTA ranking player
rows are present in the new SQL baseline. The 1,569 ITF ranking rows are unchanged.

All 76 generated website files matched between original and restored sources. The complete Python
suite passed 763 tests and 64 subtests; the shared backend passed 193 tests, including an actual
Workerd full-size source recovery request. That test caught and fixed an unsupported redirect
option which Node-only mocks had accepted.

The final unchanged-source collector replay used the real local Worker/API, verified cached
normalization models and the already compared offline render. It restored all 48 source files,
reused the verified local ranking-file fixture without executing a publisher, committed the accepted
release, verified all 48 public resources after cleanup, and retained the two-hour gate. An earlier
replay was interrupted across a four-hour local clock gap; its lease expired and no release was
accepted. The successful replay's report is
`cloudflare/.local/ranking-files-replay/verification.json`.

The new isolated D1 baseline occupies 125,788,160 bytes, versus the earlier 191,795,200-byte design
(about 66 MB less). The unchanged update reached 125,870,080 bytes, with zero normalized operations.
These are local measurements, not production storage, billed row usage or live provider validation.

The final browser check also caught an API-fragment dropdown bug: moving individual option nodes
could change the selected year. Selection is now captured before activation and restored after
activation or rollback, covered by four added client regressions and a real Chrome DOM check.
The final UI was rebuilt offline from the verified frozen snapshot with zero source changes or
network attempts. Chrome opens the latest 2026 week with 1,556 rendered rows and an older 1983 week
with 99 rendered rows, retaining the accepted release and historical selection after reload.
All thirteen sections pass with no runtime/integrity errors. The final browser result is
`cloudflare/.local/ranking-files-browser-report.json`; the final complete Python rerun still passes
763 tests and 64 subtests, and all 22 read-client cases pass.
