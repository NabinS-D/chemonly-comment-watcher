# ChemistryOnly Comment Watcher

Sweeps the ChemistryOnly Facebook Page every 30 minutes (GitHub Actions) and:

1. Health-checks the Page token
2. Finds reels/posts from the last 7 days without a Page first-comment, and posts one
3. Finds user comments (last 7 days) without a Page reply, and replies
4. Writes all text via Gemini (`gemini-2.5-flash`, free tier) in the ChemistryOnly voice

## Safety

- Live Graph API dedupe: a post is never double-commented (checked every run)
- Locked/hidden commenters are skipped silently
- Max 3 first-comments + 8 replies per sweep
- Stops on token/permission/rate-limit errors
- `DRY_RUN=1` (default) reports without posting anything

## Secrets (GitHub repo → Settings → Secrets and variables → Actions)

| Secret | Value |
|---|---|
| `FB_PAGE_TOKEN` | ChemistryOnly Page access token |
| `FB_PAGE_ID` | `1546725888520078` |
| `GEMINI_API_KEY` | Google AI Studio API key |

## Variables

| Variable | Purpose |
|---|---|
| `DRY_RUN` | `1` = report only (set while testing), `0` = post for real |

## Manual run

Actions tab → "ChemistryOnly sweep" → Run workflow → choose dry_run input.

## Token expiry

The current Page token expires after ~60 days (minted 2026-12). When sweeps start
failing with `TOKEN/PERMISSION ERROR`, mint a new extended token and update the
`FB_PAGE_TOKEN` secret.
