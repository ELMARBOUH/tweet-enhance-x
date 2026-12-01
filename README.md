# Bookmark Atlas

A small Flask app for viewing, searching, tagging, and exporting your saved X/Twitter bookmarks.

## What it does

- Fetches bookmarks from X using your logged-in account cookies
- Stores bookmarks in a local SQLite database
- Lets you search the current cache or the full local library
- Supports favorites, tags, CSV export, and TXT export
- Shows tweet media previews and embedded tweets in the browser

## Setup

1. Create a virtual environment and install dependencies:

```bash
pip install -r requirements.txt
```

2. Copy `.env.example` to `.env`.

3. Fill in your own X account values in `.env`:
   - `X_AUTH_TOKEN`
   - `X_CT0`
   - `X_TWID`
   - `X_CSRF_TOKEN`
   - `X_OWNER_USERNAME` (optional)

4. Run the app:

```bash
python app.py
```

5. Open `http://127.0.0.1:5000`

## Notes

- `.env` is now the preferred local configuration file and is gitignored.
- `control.json` is intentionally gitignored so your live cookies stay local.
- `control.json` is still supported as a fallback if you prefer it.
- You can point to a different control file with `BOOKMARK_ATLAS_CONTROL_FILE`.
- You can disable control-file loading entirely with `BOOKMARK_ATLAS_DISABLE_CONTROL_FILE=1`.
- `bookmark_atlas.db` is also gitignored because it contains your personal bookmark data.
- X may change its internal GraphQL query ID or request format, which can break bookmark fetching until the scraper is updated.
- Set `DATABASE_URL` to use Postgres instead of SQLite (needed for persistence on Vercel).
- Set `APP_PASSWORD` to require a login. Always do this when the app is reachable from the internet.

## Vercel

1. Push the repo to GitHub and import it in Vercel (Flask is auto-detected from `app.py`).
2. Add a Postgres database (Neon via the Vercel Marketplace is the easiest) and set `DATABASE_URL`.
   Without it, data lives in `/tmp` and is lost on cold starts.
3. Set these environment variables:
   - `APP_PASSWORD` (required: the app returns 503 on Vercel without it) and `SECRET_KEY` (any long random string)
   - `X_AUTH_TOKEN`, `X_CT0`, `X_TWID`, `X_CSRF_TOKEN`, `X_OWNER_USERNAME` (optional)
4. Deploy, log in, and click **Refresh Bookmarks**.

Refresh on Vercel is time-limited (`REFRESH_TIME_BUDGET`, default 45s). The first import of a large
library may stop early; click Refresh again and it resumes where it left off. After the first
import, refreshes are incremental (only new bookmarks are fetched). Force a full re-scan, which
also detects removed bookmarks, with `POST /api/bookmarks/refresh?mode=full`.

If refresh times out, raise the function Max Duration in Vercel Project Settings.

## Tests

```bash
pip install -r requirements-dev.txt
pytest
TEST_DATABASE_URL=postgresql://... pytest   # run the same tests against Postgres
```
