# Video Link Queue — implementation QA

## Implemented

- Separate `video_link_tasks` table, created by the existing idempotent SQLModel `create_all` startup path.
- API create/list/retry/delete endpoints with HTTPS TikTok video/short-link validation and account-login validation.
- Atomic bulk-create endpoint (up to 200 rows), duplicate-row rejection, all-account preflight, and no partial batch if one selected account is unavailable.
- Task list uses one joined query and caps the returned history at the newest 250 rows to avoid N+1 account reads and unbounded polling payloads.
- Dashboard accepts multiple video URLs and assigns each to an existing account and scheduled time.
- Scheduler claims due rows atomically and processes them even when the dashboard is closed.
- Scheduler opens/reuses the selected account's persistent browser profile, including the existing VPN-profile route.
- noVNC browser command supports TikTok canonical and short share links, adds known Favorites/Share/Copy-link selectors, ignores hidden duplicate controls, refuses to toggle Favorites when state is unknown, and detects an expired login redirect.
- TikTok short share links are resolved in a temporary tab and compared against the exact opened video's ID; stale clipboard values are rejected unless a copy confirmation appears.
- Browser command timeout budgets are aligned across the noVNC request and API client so navigation plus the full UI workflow is less likely to outlive the HTTP request.
- Scheduler alternates fairly between video save/copy tasks and uploads instead of permanently prioritizing one queue.
- Only verified copied URLs are stored and shown as successful. Missing controls, mismatches, and browser failures are reported as failed tasks.
- Stale running tasks are failed visibly and can be retried; retry checks Favorites before clicking so it should not intentionally remove an existing favorite.
- Account deletion is blocked while save/copy tasks are scheduled or running; completed task history is deleted with the account.

## Checks run

- `python -m compileall -q web/api web/scheduler web/novnc tests` — PASS.
- `pytest -q` — PASS: 215 passed, 5 skipped (missing optional `mcp` package and host Playwright Chromium).
- Frontend production build (`npm run build` inside the `webapp` Docker image, including `tsc -b`) — PASS.
- Live API smoke checks — PASS: `GET /api/video-link-tasks`, invalid-URL `422`, valid future task create/delete, and bulk missing-account `404` through `http://127.0.0.1:3000`.
- Docker images rebuilt and Compose services recreated: `api`, `scheduler`, `webapp`, `novnc`, `vpn-manager`, `vpn-worker-image`.
- Added regression coverage for atomic batch creation, duplicate-row rejection, account preflight, profile-page rejection, HTTPS-only input, scheduler execution, stale recovery, timeout policy, and copied-video-ID mismatch.

## Checks blocked / not run

- Live authenticated TikTok smoke test — PASS on 2026-12-25 for one account/video: `https://vm.tiktok.com/ZN8VoBL9p/` resolved to `https://www.tiktok.com/@mathis2483483/video/7721398573971164438`, was saved to Favorites, and the copied Share URL verified the same video ID (`7721398573971164438`). Two earlier failures were fixed first: the scheduler was missing `VPN_MANAGER_URL`/`AUTOTOK_VPN_MANAGER_TOKEN`, and TikTok's action rail needed the `favorite-icon` selector plus lazy-render retries.
- Remaining risk — TikTok may change selectors, localize labels, show login/region prompts, or alter clipboard/toast behavior. Failed tasks are surfaced rather than marked successful, but new UI variants may need selector updates.

## Operational notes

Rebuild/restart the existing Compose services (`api`, `scheduler`, `novnc`, and `webapp`) so each container receives the updated code. Existing database records are not rewritten; the new table is added on startup. A valid saved login session is required for each account, but the browser session is reused automatically across tasks.


## Online research considered

- Playwright recommends locator-based interactions and documents visibility, stability, enabled-state, and event-receiving checks before clicks. The implementation now filters for visible candidates and avoids positional fallback clicks: https://playwright.dev/python/docs/actionability and https://playwright.dev/python/docs/locators
- TikTok's published terms/community guidance warn against automated systems that scrape or manipulate platform behavior and against fake/coordinated engagement. This workflow is limited to the account owner's private Favorites organization and copying a link; it does not automate likes, follows, comments, reposts, or public engagement. TikTok policy can still change and account owners should confirm their intended use is permitted: https://www.tiktok.com/legal/page/us/terms-of-service/en and https://newsroom.tiktok.com/how-tiktok-counters-deceptive-behaviour

## Additional runtime smoke check

- Local Chromium/Playwright DOM interaction smoke test for visible Favorites and Share controls — PASS. This used a synthetic local page only; it does not prove TikTok's live selectors, account authentication, clipboard permission behavior, or short-link redirect behavior.
- Attempted local HTTP clipboard smoke test was blocked by the execution environment's browser network policy (`ERR_BLOCKED_BY_ADMINISTRATOR`); clipboard read/write therefore remains unverified here.

## Deep-audit follow-up (2026-12-25)

### Additional fixes made

- Fixed the dashboard's initial `datetime-local` value. The prior code formatted a UTC ISO string as a local datetime value, which shifted the scheduled wall-clock time by the browser's timezone offset. It now formats local year/month/day/hour/minute fields, then converts the selected local time to UTC when submitting.
- Accounts without `has_valid_session` are disabled in the account picker, and account/queue API errors are displayed instead of appearing as empty lists.
- Video-task stale recovery now uses a 10-minute threshold. The prior five-minute cutoff could race the worst-case 50-second profile-start wait plus a 210-second browser command.
- Scheduler independently checks the browser response's copied URL for HTTPS, an exact TikTok host, no embedded credentials/nonstandard port, and agreement between canonical input/copied video IDs and the browser-verified ID.
- Browser action input now requires an HTTPS TikTok video or supported short-video URL. Final navigation hosts are compared against an exact allowlist (not a substring check that could accept a lookalike domain).
- Save and Copy link feedback now compares visible alerts against a pre-action snapshot so an old toast cannot be reused as confirmation. Multiple visible alerts are checked instead of trusting the first alert in the DOM.

### Additional checks

- `python -m compileall -q web/api web/scheduler web/novnc tests` — PASS.
- TypeScript `transpileModule` syntax checks for `VideoLinkQueue.tsx`, `App.tsx`, and `Sidebar.tsx` — PASS.
- Python AST parse for changed Python modules and tests — PASS.
- `pytest -q tests/test_video_link_tasks.py tests/test_scheduler.py` — BLOCKED at collection because `sqlmodel` is not installed. Attempted `pip install sqlmodel`; package index DNS/network was unavailable.
- Frontend production build/type-check — NOT RUN because `web/frontend/node_modules` is absent and package downloads are unavailable.
- Synthetic Playwright/Chromium DOM integration checks using a local mocked TikTok page — PASS for: unsaved video -> Favorites save -> Share -> Copy link; already-saved video left untouched; stale clipboard plus old toast rejected; copied URL resolving to a different video ID rejected. These checks exercise the actual browser action function against controlled DOM fixtures, not TikTok's production interface.
- A real TikTok browser smoke test — NOT RUN. The Chromium sandbox blocked navigation to `www.tiktok.com` (`ERR_BLOCKED_BY_ADMINISTRATOR`), and there is no authenticated account session in this environment.
- Docker Compose build/restart — NOT RUN (Docker CLI is not available in this environment).

### Online implementation references reviewed

- Playwright's [actionability checks](https://playwright.dev/python/docs/actionability) and [locator guidance](https://playwright.dev/python/docs/locators) support waiting for visible, stable, uniquely matched controls and avoiding forced clicks.
- TikTok's [Developer Terms](https://t.tiktok.com/legal/page/global/tik-tok-developer-terms-of-service/en) prohibit bypassing access restrictions and interfering with TikTok services. This implementation does not attempt to bypass login, bot checks, rate limits, or other platform protections. UI selectors may change, and TikTok may reject automated browser actions.

### Release status

Source-level fixes and syntax checks are complete, but this release is **not certified production-ready**. The Python tests, frontend build, Docker build, and live authenticated TikTok Favorites/Share flow still require execution in an environment with the project's dependencies, Docker, and a valid account session. Do not treat a queued task as saved until the dashboard reports success and displays the verified copied URL.
