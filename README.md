# Tenis Fem Arg

Data ingestion and static-site generation for Argentine women's tennis. The
repository refreshes WTA/ITF data, validates the canonical data tables, builds
`app.html`, and prepares the GitHub Pages artifact.

## Supported environment

- Python 3.11 only (`.python-version` pins CI and compatible version managers to
  Python 3.11.15).
- Windows, macOS, or Linux for validation and static-site builds.
- Google Chrome is required for the live scraping/update workflow.

The Python package versions and their distribution hashes are committed in
`requirements.lock`. Always install that file; do not install dependencies from
an unpinned `pip install <package>` command.

## Bootstrap

Create the environment with Python 3.11.15. On Windows PowerShell:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python --version
python -m pip install --require-hashes -r requirements.lock
python -m pip check
python -m pip install --no-deps --no-build-isolation --editable .
python -m pre_commit install
```

On macOS or Linux:

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python --version
python -m pip install --require-hashes -r requirements.lock
python -m pip check
python -m pip install --no-deps --no-build-isolation --editable .
python -m pre_commit install
```

`python --version` must report Python 3.11.x; CI uses exactly 3.11.15. The
editable install uses only the already locked build tools and does not resolve
or download additional dependencies.

## Reproducible checks

Run the same checks used by CI:

```text
python -m ruff check .
python -m mypy
python -m pytest
python -m pre_commit run --all-files
python -m pip_audit --require-hashes -r requirements.lock
python data_quality.py validate --data-dir data
python build_deploy_site.py --output .site
python data_quality.py validate --data-dir data --site-root .site --deploy-root .site
```

Ruff currently enforces high-confidence correctness rules across the legacy
codebase. Mypy starts with the canonical-data and time-handling boundary; both
scopes can be tightened incrementally without hiding existing failures.

## Run the project

The proposed shared Cloudflare migration is being prepared locally. Its additive schema, complete
source mapping, import rules, and free-first capacity assessment are in
[`cloudflare/MIGRATION.md`](cloudflare/MIGRATION.md). The measured WTA/ITF collector feasibility
results are in [`cloudflare/COLLECTOR_PILOT.md`](cloudflare/COLLECTOR_PILOT.md). Run the read-only assessment with
`python -B -m cloudflare.assess_import` from the locked environment. This preparation does not change
the existing collectors, two-hour workflow, website, or production database.
The complete local import, source restore and offline website parity rehearsal is documented in
[`cloudflare/IMPORT_REHEARSAL.md`](cloudflare/IMPORT_REHEARSAL.md).
The local read API, versioned website adapter and browser preview are described in
[`cloudflare/READ_API.md`](cloudflare/READ_API.md). API loading remains opt-in; no live release is changed.
The external collector, durable recovery and disabled Refresh workflow are described in
[`cloudflare/COLLECTION.md`](cloudflare/COLLECTION.md).

Build the deployable static site from the committed data:

```text
python build_deploy_site.py --output .site
```

The browser application is maintained as normal frontend source under `web/`:

- `web/templates/` contains the application and launcher HTML.
- `web/css/` contains the application stylesheet.
- `web/js/` contains shared code, routing, data loading, and tab modules.

Site generation renders the small HTML placeholders and writes changing data to
`assets/js/generated-data.js`. The CSS and application logic are copied as
separate static assets, so they can be cached and reviewed independently of the
data refresh. `build_deploy_site.py` merges those generated assets with the
fonts, icons, and vendored libraries before atomically replacing `.site`.

Historical WTA ranking CSVs are indexed lazily by week. Python keeps a small
byte-offset index and an eight-week row cache instead of materializing the full
2.1-million-row archive as dictionaries. Site generation emits
`.site/data/wta_rankings_latest_bundle.js` for the initial rankings view and one
`wta_rankings_<year>_bundle.js` file per historical year; the browser fetches a
year only when the user selects one of its weeks. Match history is emitted only
as `.site/data/history_data_bundle.js`, which is the format consumed by the
browser.

Generated pages and browser bundles are deliberately not tracked by Git. A
normal `git pull` still downloads the canonical ranking CSVs, match-history
CSVs, player-alias JSON, and current tournament caches. Run the build command
above to reproduce all deploy files locally from that pulled data; no network
access is required for the build.

Website visits are sent by `assets/anonymous-analytics.js` to the spreadsheet-bound
receiver in `google_apps_script_visit_tracker.gs`, which aggregates them in
`Anonymous Page Views`. Both files must allow the same pages and filter keys.
After changing the receiver, copy the complete `.gs` file into the existing
Apps Script project and deploy a new version of its web app, retaining the
existing endpoint URL. Publishing the website alone does not update the receiver.

The Tour Planner is available at `planner/`. It compares existing
singles entries and future events before their estimated entry deadlines, with
field coverage, surface records, round-by-round point scenarios, and joint
schedule calculations. Published lists restrict options to the player's recorded
entries. Deadline estimates and reconstructed point totals are labelled; the
planner does not publish unvalidated acceptance or match-winning probabilities.
It builds from the existing caches without additional network requests.

Validate canonical player, ranking, match, and tournament data:

```text
python data_quality.py validate --data-dir data --report .run_state/data-quality.json
```

The blocking gate validates critical JSON with committed JSON Schemas and
Pydantic models, validates ranking and match CSVs with Pandera, enforces
canonical unique keys and referential integrity, and checks freshness and
minimum row counts. `data_quality_policy.json` contains the reviewed limits.
`data/tournament_snapshot.json` uses a versioned compact contract: its
`schemaVersion` and ordered `fields` describe positional rows, while readers
expand those rows into normalized typed records with trimmed text and date-only
values.
When comparing a refresh with the previous dataset, pass
`--baseline-dir <snapshot>/data`; the gate then also blocks excessive row drops
or row-count changes. Raising a limit requires a reviewed policy change rather
than an ad hoc workflow exception.

Run the complete live refresh:

```text
python main.py
```

Normal runs show phase summaries and warnings. Add `--verbose` to include
per-tournament, cache, and retry diagnostics:

```text
python main.py --verbose
```

Open ITF Entry Lists are checked on the first refresh of each day and again on
the first refresh at or after 12:00 in `Europe/Madrid`, every day. The midday
check runs even when the morning list changed. If the day's first refresh is
after noon, it satisfies both checks. Failed fetches keep the saved list and
count as an attempt for that polling window. Required withdrawal checks and
explicit forced refreshes can also fetch an open list.

Each live refresh also archives main-draw singles WTN geometric means in
`data/main_draw_wtn_gm.json`, covering WTA and ITF tournaments regardless of
Argentine participation or Draws-page visibility. On publication, every named
player's singles WTN comes from a recent ITF entry list or player profile, without a per-run player
limit. A saved WTN up to five days old is reused across tournaments.
The archive keeps the GM and tournament/coverage metadata;
individual WTNs remain in the operational profile and active draw caches.
A completed roster's GM is frozen unless its participants change. Unnamed
qualifier slots or unavailable WTNs leave `status: "pending"` and
`wtn_gm: null`; a partial average is never presented as the full draw GM.
Pending tournaments are retried even after they leave the current calendar.
Successful WTN observations are retained for that tournament in the operational
cache. Retries fetch missing players and observations over five days old;
filled qualifier slots or replacement players use a fresh saved WTN
or receive a new lookup. Pending GMs use the latest fresh WTNs;
completed historical GMs remain frozen.

`data/itf_wtn_cache.json` keeps one latest WTN per player, with its source and
observation date. That value is propagated to every cached entry list and active
draw where the player appears, including older lists. ITF list WTNs are consumed
only on the first fetch of a list and dated to its publication; rereading an old
list cannot renew or overwrite a newer WTN. `data/itf_wtn_entry_lists_seen.json`
retains those first-fetch markers. Direct profile lookups provide current WTNs.
The permanent tournament GM archive remains frozen independently of displayed
player WTNs.

Every run collects entry lists and all available main draws before refreshing
WTNs. One combined queue covers current main and qualifying entry players, active singles main and
qualifying draws, and pending GM draws, including tournaments without ARG
players and players whose entry lists have already been removed. Missing WTNs
and observations more than five days old trigger a profile lookup only for
players recorded in the previous week's singles draws. Players who did not
play singles that week keep their saved WTN without an expiry alert; their
observation date is not renewed. Finished singles rosters remain in the next
week's refresh queue even without an upcoming entry list. A WTN is reusable
through day five and becomes due on day six when participation makes the
player eligible. A fresh
entry-list WTN also satisfies a pending GM. Each player
is refreshed once per run, then their value is propagated everywhere before
pending GMs are calculated. ALTs receive entry-list WTNs without profile lookups
until they appear in a singles qualifying or main draw. Doubles draws
never trigger WTN lookups. If a refresh fails or is blocked, the stale singles
draw value is shown as unavailable and retried on the next run; the last saved
observation and archived tournament GM are retained.
Unavailable active singles WTNs also appear in the scheduled email alert with
the player, tournament, draw and reason. Unidentified ITF profiles are reported
by name; known profiles include their link. These details are retained even
when the email must be generated from run status after a rejected update.
The email consolidates entry-list, qualifying-draw and main-draw WTN failures.
WTN availability failures mark the run degraded while leaving incomplete GMs
pending. Logs summarize the refresh queue, successes, unavailable profiles,
and complete/pending GMs.

Verified profile values are checkpointed after every successful lookup. If
another part of the run is rejected or fails, only these validated profile
observations are merged into the production WTN cache; entry lists, draws,
historical GMs and website files keep their previously accepted versions.
GitHub Actions saves recovered profile updates on the data-state branch so
the next execution can reuse them even when website publication was blocked.

`data/main_draw_wtn_errors.json` records players whose profiles could not provide
a valid current WTN, including unresolved ITF IDs and blocked requests. The
existing scheduled-update email report includes these names, profile links
when available, and failure reasons. Local runs write the alert data; the
existing GitHub Actions email step sends it to `RECEIVE_ALERT`.

Logs are written to stderr so machine-readable command output can remain on
stdout. `WTARG_VERBOSE=1` provides the same verbose logging for maintenance
scripts that are run directly.

`main.py` automatically restarts with `.venv` when the default `python`
command points at an unsupported or incomplete interpreter. Confirm the
automatic selection without starting a refresh:

```text
python main.py --check-environment
```

The live refresh is transactional. It copies the current dataset into a unique
`.run_staging/<run-id>/` directory, routes the preflight subprocesses and site
builder to that copy, runs the complete blocking quality gate, validates the
generated `.site` deploy artifact, and only then promotes the dataset and deploy
directory. Directly running one of the loader scripts uses the same staging
mechanism.

The final machine-readable status is written atomically to
`.run_state/latest.json` and is one of:

- `success`: validation and promotion completed without source gaps.
- `degraded`: a documented stale-cache fallback was used, but the staged
  dataset passed validation and was promoted.
- `partial`: a required source result is missing and promotion is blocked.
- `failed`: execution, validation, timeout, or promotion failed; production is
  unchanged or rolled back.

While a refresh is active its status is `running`. Human-facing reports keep
these stable machine values in the technical details, but present them as
“Update completed successfully,” “Update completed with warnings,” or
“Website not updated,” followed by what went wrong, what information was
affected, and what happens next. Repeated source errors are grouped instead of
being printed one by one.

`success` and `degraded` mean that a checked website package is ready for
publishing; they do not by themselves prove that the public website changed.
The workflow sends its final notification after the separate GitHub Pages job,
so the report can accurately say whether the new version is live, publishing
failed, or the previous version remains online. `partial` and `failed` runs are
never sent to Pages.

The live refresh uses external websites, requires Chrome and network access,
and modifies canonical data and `.site` only after promotion. External
source responses and the current browser release mean the retrieved data itself
is not deterministic even though the Python environment is locked.

## Change dependencies

Edit the exact direct dependency versions in `pyproject.toml`, then regenerate
the universal Python 3.11 lock from the existing development environment:

```text
python -m uv pip compile pyproject.toml --extra dev --python-version 3.11.15 --universal --generate-hashes --output-file requirements.lock
python -m pip install --require-hashes -r requirements.lock
python -m pip check
python -m pip_audit --require-hashes -r requirements.lock
```

Commit `pyproject.toml` and `requirements.lock` together. Review dependency
changes and the audit result before merging.

## Automation

- `Quality` runs for pushes and pull requests. It compares data with the PR base
  commit, runs the blocking gate, Ruff, mypy, pytest, pre-commit, and
  `pip-audit`.
- `Refresh and Deploy` is the only publishing workflow. On pushes to `main`, on
  its two-hour schedule, or when manually started, it checks out the triggering
  source revision and never rebases it. It restores the last validated snapshot
  from the dedicated `data-state` branch, overlays data files changed by a
  source push, runs the complete blocking gate (data validation, Ruff, mypy,
  pytest, pre-commit, and `pip-audit`), then runs extract, transform, refreshed
  data validation, one `.site` build, exact-artifact validation, artifact upload,
  data publication, and Pages deployment in that order. This keeps the validated
  snapshot as refresh state without discarding pushed match, entry-list, or
  tracker data, and prevents a revision from deploying while its quality checks
  fail.
- The uploaded Pages artifact is the same immutable `.site` directory validated
  by the refresh transaction; Pages does not rebuild it. A successful run saves
  only canonical `data/` to `data-state` and mirrors that validated source-data
  tree in a new commit on `main`, so a normal `git pull` receives ranking and
  history updates without committing their redundant browser-bundle copies.

The workflow uses GitHub's short-lived `GITHUB_TOKEN`: `contents: write` is
limited to the refresh job for updating `data-state` and `main`, while the deploy
job gets only `pages: write` and `id-token: write`. Pushes made with that token do
not recursively start another workflow run. No PAT or ImageKit secrets are
needed.

Parser tests use saved WTA, ITF, BJKC, and PDF-text fixtures and never call the
network. Browser tests skip locally when Chrome or `chromedriver` is absent; CI
sets `WTARG_REQUIRE_BROWSER_TESTS=1`, which turns missing browser tooling into a
hard failure.

All workflows use the same lock file and Python version, cache downloads using
the lock-file digest, pin third-party actions to full commit SHAs, and have
job-level timeouts. HTTP source calls use bounded retry/backoff policies with
jitter and explicit connect/read timeouts.
