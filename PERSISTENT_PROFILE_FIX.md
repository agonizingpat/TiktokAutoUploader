# Persistent browser profiles without TikTok login

This update separates a persistent Chromium profile from TikTok authentication.

- Accounts now has **Create persistent browser profile**. Enter a profile name to create a durable profile before logging in.
- The profile can be opened while it has no TikTok cookies or sessionid.
- Closing the browser keeps its Chromium profile directory and browser data. Only the explicit delete-data path removes it.
- TikTok cookies are synchronized to AutoTok as they appear. A profile without `sessionid` remains marked as not logged in; when `sessionid` is later established, the account becomes session-ready.
- Existing account sessions and cookie-based publishing are unchanged. The existing browser-login flow remains available.

The upgrade script creates source and runtime backups before applying files and does not overwrite `data/` or `.env`.

## Validation

Python compilation passed for the changed API, noVNC and test modules. Targeted pytest collection was attempted but could not run in this build environment because its Python environment lacks project dependencies (`sqlmodel` and `requests_auth_aws_sigv4`). The added/updated tests cover logged-out profile creation, browser startup, and cookie synchronization. The frontend build was not run because `node_modules` is not present; the Docker upgrade rebuilds the frontend image on the server.
