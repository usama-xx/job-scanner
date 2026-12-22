# Operations runbook — job scanner

How to operate the scanner: its state, its cache, what breaks, and how to fix it. For what the scanner is and how to set it up, see [README.md](../README.md).

## State and cache behaviour

All scanner state lives in one SQLite file, `state.db`, at the repo root:

| Table | Contents |
|---|---|
| `seen` | Dedup ids (platform id + `cross:` title/company key) with a timestamp. A job is recorded here only after a confirmed Telegram send — except jobs skipped by the cold-start cap, which are recorded as intentionally suppressed. |
| `meta` | Key/value state: `paused` flag, Telegram update offset (`tg_update_offset`), last successful run per source (`last_successful_run:<source>`, epoch seconds — drives backfill; a legacy global key `last_successful_run` from pre-fix runs is read as a fallback), active preset (`active_preset`), and title exclusions (`exclusions`, a JSON list). The baseline is recorded only at the END of a successful run, after the send loop — a crash mid-send must not shrink the next window. |
| `pending` | Jobs held while the bot is paused; never marked seen until actually sent, and never pruned. |
| `tracked` | Jobs the user marked `applied` / `saved` by replying to a notification. |
| `job_snapshots` | Display fields (title, company, link, posted_date, source) of each job actually sent, keyed by dedup id — written at confirmed-send time, never at match time. This is what `/saved` lists from. Rows are never pruned or deleted; hiding old saves is a display rule in `core/bot_control.py`, not a delete. |

Dedup ids are SHA-256 hex. Rows written by older versions used MD5 ids (32 hex chars), so legacy rows never match new ids — an upgrade run with such rows is a **cold start for cap purposes** (the cap bounds the one-time re-notification burst to jobs posted in the last 24 hours). The same applies when the seen table is empty.

`state.db` persists between runs through the **GitHub Actions cache** (`actions/cache/restore` + `actions/cache/save` in `.github/workflows/job-scanner.yml`):

- Restore key `jobscanner-db-v1`, with restore-keys prefix `jobscanner-db-v1-` (picks the newest entry).
- Save key `jobscanner-db-v1-${{ github.run_number }}` — stable per run number, a new cache entry per run; old entries accumulate until evicted.
- **The cache is best-effort, not durable storage.** Entries expire after 7 days unused and can be evicted. If a restore misses, the run is a cold start (see [Cold start](#cold-start-reset)).
- **No concurrency issues now:** the workflow has a `concurrency` group `job-scanner` with `cancel-in-progress: false`, so overlapping runs cannot restore the same base and lose dedup rows — a slow run finishes instead of being killed by the next hour's run. The workflow also has `timeout-minutes: 15`.
- The save step runs `if: always()`, so state is saved even when the scan step fails — jobs already sent are usually not re-notified. This is best-effort, not a guarantee: `always()` does not run on cancellation, runner death, or timeout, and a job sent but not yet recorded (crash between send and `dedup.add`, or a failed/evicted cache save) can still notify twice.
- Startup validation: the run fails fast (exit 2) when `BOT_TOKEN`/`CHAT_ID` are missing, and fails loudly when `config.json` sets a removed key (`digest`, `quiet_hours`, `instant_alerts`).

Each run logs its state at startup, e.g. `[state] state.db exists=True seen_rows=123 pending_rows=0` (or `exists=False (cold start: no prior state)` on a miss) — the first thing to look at when a restore is suspected.

## Inspecting and resetting state.db

`state.db` is not in the repo — it lives in the Actions cache (and, for local runs, in your working directory). To inspect a local copy:

```bash
sqlite3 state.db "SELECT COUNT(*) FROM seen;"
sqlite3 state.db "SELECT key, value FROM meta;"
sqlite3 state.db "SELECT id, substr(job_json, 1, 120) FROM pending ORDER BY ts;"
sqlite3 state.db "SELECT kind, COUNT(*) FROM tracked GROUP BY kind;"
sqlite3 state.db "SELECT COUNT(*) FROM job_snapshots;"
sqlite3 state.db "SELECT value FROM meta WHERE key='exclusions';"
sqlite3 state.db "SELECT value FROM meta WHERE key='active_preset';"
```

To get the CI copy, download the cache entry (Actions tab → Caches) or reproduce the state locally with a dry run — a dry run never marks jobs seen, never moves the backfill baseline, and never creates `state.db`, so it is safe to run for inspection.

### Reset

- **Full reset (force a re-scan from scratch):** delete the `jobscanner-db-v1-*` cache entries (repo → **Actions → Caches → delete**), or delete `state.db` locally. The next run is a cold start.
- **Targeted reset:** delete seen rows for specific jobs, e.g. `sqlite3 state.db "DELETE FROM seen WHERE id LIKE 'abc12345%';"` (the 8-char `Ref:` from the notification is the id prefix). Leave `pending` alone unless you mean to drop held notifications.
- **Un-pause / clear tracking:** the pause flag is `meta.paused` (`1`/`0`); applied/saved rows are in `tracked` and can be deleted the same way. Prefer the bot commands (`/resume`) over editing the DB when the bot is reachable.

### Cold-start reset

After any full reset, the **cold-start cap** applies: only jobs posted in the last 24 hours are notified when the posted date is known (`cold_start_max_age_hours` in `config.json`, default 24). Jobs with an unknown posted date **are** notified. Jobs skipped by the cap are recorded as seen, so the cap does not just delay the burst by one run.

## Description enrichment (ranking only)

After matching and before the send loop, `core/descriptions.py` fetches the description page of title-matched jobs to adjust their ranking score — it never decides whether a job matches. Per-source behaviour (plain unauthenticated requests):

| Source | Behaviour | Why |
|---|---|---|
| Tanqeeb | Enrich | Detail pages return HTTP 200 quickly with several KB of page text. |
| LinkedIn | Title only | Job-view pages return HTTP 403; the guest search page is not blocked, the job-view page is. |
| Wuzzuf | Title only | Search and detail pages return HTTP 403 from datacenter egress. |
| Radarak | Never fetch | Links are onward links to arbitrary employer/ATS domains; fetching one would trust a third-party static file with an outbound fetch. |

Bounds (constants in `core/descriptions.py`): 5 s per job (`DESCRIPTION_TIMEOUT_S`), at most 10 jobs per run (`DESCRIPTION_MAX_JOBS`), 20 s total wall-clock budget (`DESCRIPTION_TOTAL_BUDGET_S`), no retries, 1 MB size cap (`DESCRIPTION_MAX_BYTES`), Tanqeeb hosts only (`DESCRIPTION_HOSTS`). A job is only started when the elapsed time plus one full per-job timeout still fits inside the budget, so the budget is bounded at ~20 s plus DNS/parse overhead — a trickle feed can stretch one fetch past its 5 s timeout, so the bound is not literally hard. A slow or failed fetch degrades to title-only ranking for that job — logged, counted, the run keeps going. Enrichment can never raise out of `enrich_job` / `enrich_matched` and never holds an alert: the alert goes out in the same run, enrichment only reorders the send list. Enrichment also runs in `--dry-run`. Known cost (bounded): enrichment runs BEFORE the cold-start cap, so on a cold start up to 10 fetches can be spent on jobs the cap then drops.

Scoring: +1 per description-only optional-phrase hit (a phrase already hit in the title does not count twice), capped at +4 (`DESCRIPTION_BONUS_CAP`). The run log reports `[enrich] descriptions: N enriched, M failed, …` when anything was enriched or failed. The description text is extracted generically (`<main>` / `<article>` / `<body>`, scripts and styles stripped; in the `<body>` fallback, header/footer/nav/aside chrome is stripped too, so boilerplate phrases do not leak into the skills line as false hits) — if enrichment consistently finds nothing on real detail pages, narrow the container selector in `extract_description_text` (see the module docstring).

## Presets and exclusions

Both are operated from Telegram (`/preset`, `/exclude` — see README) and stored in `state.db` meta, so they survive runs via the Actions cache like the rest of the state:

- **Presets** (`meta.active_preset`, default `all`): defined inside `profiles.json` under each profile's `presets` key as subsets of that profile's required phrases, validated at load — an unknown phrase in a preset fails loudly with `ValueError`, never silently serves a preset that drops a keyword. `all` is implicit in code (every required phrase), never listed in the file, so it cannot drift. The active preset changes the fetch keyword set for the next run; it does not re-filter jobs already seen. `/status` shows the active preset. A STALE stored preset (renamed/removed in profiles.json) does NOT kill the run: that run falls back to `all` keywords, logs loudly, and sends a Telegram alert naming the stale preset; `/status` warns while it is stored, and `/preset all` clears it. Only the unknown-name case falls back — a missing/corrupt profiles.json or a broken preset definition still fails loudly.
- **Exclusions** (`meta.exclusions`, a JSON list of patterns, max 100 chars each, max 50 patterns): applied at match time as word-boundary matches on the job **title** only — the same rule as the matcher reject list, never the company name. An excluded job is never sent and never marked seen, so clearing the exclusion lets it notify on a later run. A held (paused) job that becomes excluded stays pending instead of flushing. A pattern that normalises to empty (e.g. an Arabic-only word — titles match on Latin words only) is refused with a clear reply instead of stored. A corrupt `exclusions` meta row returns `[]` and logs, never aborts the run — so a corrupt row silently drops all exclusions for that run (stdout log only).

To inspect or clear them by hand, prefer the bot commands; the DB queries are in [Inspecting and resetting state.db](#inspecting-and-resetting-statedb) and the pause-flag note below applies the same way.

## Saved jobs and the 90-day hiding rule

Each confirmed send writes a snapshot (title, company, link, posted_date, source) into `job_snapshots`, keyed by dedup id. `/saved` with no reply lists the saved jobs newest first with a posting-age badge (`posted today` / `posted Nd ago` for 1–6 days / `posted YYYY-MM-DD (Nd ago)` for 7+ days / `posted date unknown`); date-only dates age from end of day (23:59:59 UTC), the same rule as the cold-start cap. `/saved` as a reply still marks the job saved, unchanged.

Expiry: saves posted more than **90 days** ago (`SAVED_EXPIRY_DAYS = 90` in `core/bot_control.py`) are **hidden** from the list, never deleted; the list always shows the hidden count, and `/saved all` shows the expired rows marked `(expired)`. Jobs with an unknown posted date are never hidden. Legacy tracked rows with no snapshot list as `details unavailable` — and never expire (they have no posted date to age by), so undated legacy rows can accumulate in the list indefinitely.

**Documented divergence:** `SAVED_EXPIRY_DAYS` is a named constant in `core/bot_control.py` and is **not** wired to `config.json`'s `dedup_ttl_days` (also 90). They happen to be equal today; changing `dedup_ttl_days` does not change the saved-jobs expiry. If the two ever need to move together, wire the constant to the config value — do not assume they are linked. Two knock-ons: snapshot rows are never pruned (by design — hiding is a display rule, and at ~5–20 sends/day the table grows ~10 KB/day, negligible for years); and if `dedup_ttl_days` is ever lowered below 90, `seen` rows prune earlier than saves hide, so a save listed by `/saved` can no longer be re-marked via its ref (`/applied` / `/saved` reply lookup fails for pruned jobs).

## Known limitations

- **Wuzzuf search and Tanqeeb are blocked from datacenter egress.** Plain requests to wuzzuf.net search and to Tanqeeb return HTTP 403 from GitHub Actions, so the `wuzzuf` and `tanqeeb` sources fail every run. Because the block is known and persistent, their Telegram failure alerts are silenced (`SILENCED_FAILURE_ALERT_SOURCES` in `main.py`) — the failures are still logged every run and the sources stay registered, so they resume on their own if the block ever lifts. The `wuzzuf-sitemap` source is the daily safety net that keeps Wuzzuf jobs flowing (slug titles only, ~24h lag, new jobs by URL-set diff). Neither Wuzzuf nor Tanqeeb has a usable RSS/API feed.
- **Tanqeeb pacing.** Tanqeeb requests are paced like LinkedIn's (1.5 s between keywords, sequential requests, capped volume: 3 pages per keyword, at most 10 description fetches per run). Its failure alert is silenced for the known 403 block above; the other sources keep fetching in the same run either way. Tanqeeb has no usable RSS/API feed either (its `/feed` is a disabled stub).
- **Candidate sources unproven.** Forasna, Wzayef, Wazaayf, 5Tawzeef and Wastetak are not proven to return real, hour-fresh jobs for the scanner's keywords (5Tawzeef shows day granularity only). None ships until a live keyword search is verified.
- **Login-walled sources.** Facebook job pages and Google Alerts need a login; neither is scraped.

## "No messages arrived" — decision tree

1. **Is the workflow running at all?** Actions tab → Job Scanner → run history. No recent runs → the schedule may be disabled; see [Checking the schedule](#checking-the-schedule).
2. **Did the latest run fail?** Open its log. Exit `2` = bad `config.json` or missing Telegram credentials. Exit `1` = all sources failed (or no sources configured). Exit `0` with `sources_ok=4/4` means the run itself was healthy — keep going down the tree.
3. **Did a source fail?** Look for `[FETCH ERROR] <source> keyword …` lines and the per-source summary (`[linkedin] fetched N jobs across K keywords, E keyword errors`, `[wuzzuf] fetched N jobs …`). A source that failed on every keyword — or returned zero jobs for every keyword — triggers an immediate Telegram alert ("source … failed on every keyword this run" / "returned no jobs for any keyword") and does not count toward `sources_ok`: zero jobs is treated as a broken source, not a quiet day. The two known-blocked sources (`wuzzuf`, `tanqeeb`) are the exception: their failures are logged but raise no alert. If an expected alert never arrived, Telegram itself may be down; the log and exit code carry the failure. See [Per-source failure modes](#per-source-failure-modes).
4. **Did the sources return jobs but the matcher reject them?** Fetched jobs that match nothing are not sent and not recorded — that is normal, not an error. Reproduce locally: `python main.py --dry-run` prints what would be sent. Check the rejected list in `profiles.json` against the titles you expected to see; a rejected phrase vetoes even when a required phrase also matches.
5. **Did Telegram sends fail?** Look for `[SEND ERROR]` lines. A failed send never marks the job seen, so it retries next run. If the log shows sends succeeded but nothing arrived, check the bot is still a member of the target chat and that the `CHAT_ID` secret matches that chat (a wrong chat id sends alerts into the void with no error).
6. **Is the bot paused?** Send `/status` in the alerts chat. If paused, matches are held as pending rows and flush on the next run after `/resume`. Pending rows are visible in the startup log line (`pending_rows=N`) and in the `pending` table.
7. **Is a preset or exclusion hiding the job?** `/status` shows the active preset and the exclusion count. A non-`all` preset narrows the fetch keywords (e.g. `sysadmin` drops help-desk phrases), and an exclusion vetoes matching titles — `/preset all` and `/exclude` (then `/exclude clear`) restore the full set. Excluded jobs are never marked seen, so they notify on a later run once the exclusion is cleared.
8. **Is `/saved` empty or missing jobs?** `/saved` lists only jobs that were actually sent **and** marked saved by replying to their alert. Jobs saved before snapshots existed list as `details unavailable`. Saves posted more than 90 days ago are hidden (the list says how many) — use `/saved all` to see them marked `(expired)`.
9. **Did enrichment fail?** Look for the `[enrich]` log line. Enrichment failing or skipping jobs never blocks an alert — those jobs simply rank on title only. A persistent `0 enriched` on Tanqeeb-heavy runs means the detail-page extraction is finding nothing; see [Description enrichment](#description-enrichment-ranking-only).

## Per-source failure modes

### LinkedIn — 429 (rate limit), transient

Real and expected on rapid repeats: a fast repeat request for a later page returned 429 with a JS-challenge page (see `tests/fixtures/linkedin_429.html`). Mitigations already in place: the shared fetcher (`core/fetch.py`) retries 3 attempts with exponential backoff (factor 1s) on 429/500/502/503/504 and honours `Retry-After`; pages are paced (`PAGE_DELAY`, 2.0s between pages) and keywords are paced too (1.5s between keywords in `main.py`); a failed later page keeps the jobs already collected instead of losing the keyword. A 429 on the first page raises `FetchError` for that keyword (it used to return `[]`, which counted a blocked source as healthy) — **the backfill window covers the gap**: the next run widens `f_TPR` to cover the time since LinkedIn's own last successful run (per-source baseline), and dedup suppresses repeats. No manual action needed unless 429s persist across many runs, which means LinkedIn is blocking the runner's egress — then the source needs a legitimate access path, not more retries.

Other LinkedIn failures: a changed page layout (selectors `div.base-search-card`, `h3.base-search-card__title`, etc. in `core/linkedin_jobs.py`) returns zero cards with no error — the `[linkedin] fetched 0 jobs` line plus a sudden drop to zero across all keywords is the signal. Fix the selectors against the live page (or the fixture `tests/fixtures/linkedin_it_support.html`) and add a regression test.

### Wuzzuf — 403 from datacenter egress

Wuzzuf serves real jobs and the card structure is verified from real HTML, but plain unauthenticated requests from datacenter egress (including GitHub Actions) return HTTP 403 (Cloudflare), so the `wuzzuf` search source currently fails every run: `[wuzzuf] fetched 0 jobs` alongside `[FETCH ERROR] wuzzuf …` 403s. Its failure alert is silenced (known block); the log lines are the signal. The fetcher never parses an error page as results (any non-200 raises `FetchError`), so a block looks like zero jobs + errors, never fake jobs. The `wuzzuf-sitemap` source covers Wuzzuf meanwhile (daily inventory, slug titles, ~24h lag — see [Known limitations](#known-limitations)). Wuzzuf pagination is not supported by plain scraping (page 1 only — further results load via JS infinite scroll), so `max_pages` has no effect there.

### Tanqeeb — intermittent stalls

Tanqeeb (`egypt.tanqeeb.com`) returns HTTP 200 with 20 cards/page and
`most_recent` ordering from a residential connection, but HTTP 403 from
GitHub Actions egress, so the `tanqeeb` source fails every scheduled
run; its failure alert is silenced (known block) and the log lines are
the signal. Occasional multi-minute stalls have also been seen; a stall
fails that run's Tanqeeb fetch and is treated as a failed source, never
as "no jobs". No manual action unless the failure mode changes. Tanqeeb
is an aggregator: its cards mix Wuzzuf / Naukrigulf / Bayt / LinkedIn
listings, so cross-source dedup (normalised title + company) matters
here more than anywhere. Requests are paced (1.5 s between keywords,
sequential, capped volume) — see [Known limitations](#known-limitations).

### Radarak — daily file, thin coverage

Radarak reads the public static file `radarak.online/data/jobs.json`
(~2.6 MB, regenerated daily) and filters client-side for
Egypt + keyword. Coverage for IT-support keywords is thin
(single-digit Egypt hits per keyword), but the hits are real
and their links go to the employer's original posting. The file is
downloaded once per run (module cache — the cache holds a failed
download too, so a down file is not re-downloaded once per keyword).
Its links point at employer career pages, so the notifier's host
allowlist has a documented per-source rule for `source="radarak"`:
a host in `ALLOWED_HOSTS` or on a known applicant-tracking-system
suffix (`RADARAK_HOST_SUFFIXES` in `core/notifier.py` — MyWorkday,
SmartRecruiters, Greenhouse, Lever, Workable, Ashby, Teamtailor,
JazzHR, Breezy, Recruitee). A Radarak link to an employer's OWN
domain (e.g. `careers.example.com`) is dropped instead of sent —
deliberate trade-off: the old rule accepted any https host, which
placed total trust in one third-party static file for link
destinations. If the file grows past the 4 MB explicit cap, the fetch
fails loudly — raise the cap in `core/radarak.py` (with a comment)
rather than removing it. A malformed `jobs.json` also fails loudly
(raises instead of returning zero jobs).

## Dependencies and lockfiles

Runtime and dev dependencies are pinned in `requirements.txt` / `requirements-dev.txt` (direct pins) and fully locked — including transitive deps, with hashes — in `requirements.lock` / `requirements-dev.lock`, generated by `pip-compile --generate-hashes --allow-unsafe` from `requirements.in` / `requirements-dev.in` (needs `pip install pip-tools`). CI installs from the lockfiles with `--require-hashes`, so a compromised release of a transitive dep cannot slip in on the next hourly run.

- **After a Dependabot bump** of `requirements*.txt`: regenerate the lockfiles with the commands in the `.in` file headers and commit them together. Dependabot does NOT regenerate the lockfiles itself, so a bump without regeneration is silently ineffective — the weekly audit workflow's lockfile-staleness check (a `pip-compile --dry-run` diff against the committed lockfiles) fails the run until they are regenerated.
- **Weekly audit:** `.github/workflows/security-audit.yml` runs `pip-audit --strict` on the lockfiles every Monday 09:00 UTC and FAILS on findings. The hourly workflow's audit step is warn-only on purpose (a new advisory must not silence job alerts) — the weekly run is the gate. A failed weekly run means: bump the dependency (Dependabot opens the PR), regenerate the lockfiles, and merge.

## Token handling and rotation

This repo is public and contains no credentials: the bot token and chat ID live only in GitHub Secrets (`BOT_TOKEN` / `CHAT_ID`), which the workflow passes to the script as environment variables. Never commit a real token or chat ID to any file — `.env.example` (placeholders only) is the only template, and `env.sh` / `.env` are gitignored so a local credentials file cannot be committed by accident.

If the token is ever exposed (committed, pasted, or shared), treat it as burned and rotate immediately, in order:

1. **Revoke the old token:** in Telegram, message [@BotFather](https://t.me/BotFather), send `/revoke`, pick the bot. The old token stops working immediately.
2. **Update the GitHub Secret:** repo → Settings → Secrets and variables → Actions → `BOT_TOKEN` → Update, with the new token from BotFather. `CHAT_ID` does not change.
3. **Remove the exposure:** delete the file or message that carried the token. A revoked token left in old history is harmless, but do not leave a live one anywhere.

## Checking the schedule

GitHub auto-disables scheduled workflows after **60 days of repository inactivity** (public repos). If the repo goes quiet for two months, the hourly schedule stops until re-enabled.

To check: repo → **Actions tab → Job Scanner** (left sidebar) → run history. Recent runs mean the schedule is live. No recent runs, or a banner saying the workflow is disabled, means it was auto-disabled.

To re-enable: open the workflow in the Actions tab and use the **Enable workflow** step. **The push alone does not re-enable a disabled schedule** — re-enabling is a manual Enable step in the Actions tab. (Pushing is repo activity, which keeps a *live* schedule alive, but it does not revive one GitHub already disabled.) After re-enabling, trigger one manual run (**Run workflow**) and confirm a run appears in the history and a `[run] done:` line is logged.

## Adding a new source

1. **Write the fetcher** as `core/<source>.py`, following the pattern of `core/linkedin_jobs.py` / `core/wuzzuf.py`: a `parse_jobs(html)` pure function plus `fetch_jobs(keyword, session=None, max_pages=3)` that returns a list of job dicts with keys `title`, `company`, `link`, `source`, `location` (string or `None`), `posted_date` (ISO date string or `None`). Use the shared HTTP helper in `core/fetch.py` (`get_session()` / `fetch_html()`) — it gives you retries, timeouts, and the size cap for free, and raises `FetchError` on any non-200 so an error page is never parsed as results. Do not depend on CSS class names that churn between deploys; prefer element and href patterns. Record the source contract (URL, filters, pagination limits, verification date) in the module docstring.
2. **Register it** in `core/sources.py`: add `(name, fetch_jobs)` to `SOURCES`. The host allowlist in `core/notifier.py` (`ALLOWED_HOSTS`) must also include the new source's link hosts, or its jobs will be dropped unsent (and stay un-seen, so they retry). Exception: a source whose links are onward links to employer career pages (like Radarak) needs a documented per-source rule instead — see `core/notifier.py`.
3. **Add a fixture and tests:** save a real (or realistic) search page under `tests/fixtures/<source>_*.html`, add parser tests in `tests/test_fetchers.py`, and run `python -m pytest tests/ -q`. Verify the new source against the live site before shipping it — record what was verified and when, in the module docstring.
4. **Check the matcher still fits:** new sources return titles that go through the same `profiles.json` filter; if the source's titles use different wording, tune `profiles.json`, not the matcher.
