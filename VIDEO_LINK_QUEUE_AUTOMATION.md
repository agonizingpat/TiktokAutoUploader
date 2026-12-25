# Video save + Share link automation

The Video link queue accepts one TikTok video URL per row, an existing logged-in AutoTok account, and a run time. The scheduler processes due rows in the background using that account's persistent browser profile.

For each task, the browser worker:

1. Opens the submitted URL and confirms it resolves to a canonical TikTok `/@creator/video/<id>` page.
2. Locates a visible Favorites control. It reads the current state from explicit accessibility state/labels before clicking; if the state cannot be determined, it fails without clicking, because an unknown toggle could unsave an existing Favorite.
3. If not already saved, clicks Favorites and requires a post-click saved state or an explicit success toast. Already-saved videos are left untouched.
4. Opens the video's Share panel and clicks a visible **Copy link** action (including TikTok's `share-copy` test attribute when present).
5. Reads the browser clipboard, rejects stale unchanged clipboard contents unless TikTok shows a copy confirmation, and checks that the copied link is a trusted TikTok URL.
6. If TikTok copied a short `/t/` or `vm.tiktok.com` link, opens that exact copied URL in a temporary tab and verifies that it resolves to the same numeric video ID. Only then is the link stored as verified.

## Requirements and limitations

- The selected account must already have a valid TikTok login session in AutoTok.
- The persistent browser profile is opened automatically; you do not need to sign in to each account for every batch. Expired sessions still require re-authentication.
- A batch is accepted as one transaction: if any selected account is missing or not logged in, none of that batch is inserted. Batches are limited to 200 rows per request.
- TikTok may change its web interface, localize button labels, block automation, or present login/age/region prompts. The task then fails visibly instead of guessing at another button. Unknown Favorites state is deliberately treated as a failure to avoid accidentally removing an existing save.
- The browser is the existing AutoTok account browser. Keep it running for background jobs; AutoTok can start it when needed.
- This stores the Share > Copy link result. It does not send the video to another person or download the video file.

## Task states

`scheduled` → `running` → `succeeded` or `failed`. A failed task can be retried from the dashboard. Retries check Favorites first; if its state is unknown, the task fails safely without toggling the control.

## Verification

Python compilation, the pytest suite, and the frontend production build passed in the integrated deployment. A live authenticated smoke test also passed on 2026-12-25: a `vm.tiktok.com` short link was saved to Favorites and the verified copied URL resolved to the same video ID. Broader batch/selector coverage should still be watched because TikTok can change its interface.
