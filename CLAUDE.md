# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This Project Does

A GitHub Pages static site that tracks newly discovered Last.fm artists. The Python script (`scripts/update_catalog.py`) runs nightly via GitHub Actions, fetches the user's recent scrobbles, filters out any artist already in the all-time top 1000, and writes results to `data/discovery_catalog.json`. The frontend (`index.html` + `js/app.js`) reads that JSON file and renders a searchable, sortable card grid.

An artist "graduates" when they eventually appear in the top 1000 — that status persists in the catalog.

## Running the Scripts

```bash
# Dry-run (sample data, no API calls, no file writes)
python scripts/update_catalog.py --dry-run

# Live run against the API
python scripts/update_catalog.py --username sugarsmax

# Skip cached state from a previous interrupted run
python scripts/update_catalog.py --username sugarsmax --no-cache
```

Key flags: `--days` (lookback window, default 7), `--top-limit` (top artist threshold, default 1000).

### Tidal backfill script

```bash
# Dry-run (shows gap, no writes)
python scripts/sync_tidal_scrobbles.py --dry-run

# Live run (requires LASTFM_SESSION_KEY and TIDAL_REFRESH_TOKEN in .env)
python scripts/sync_tidal_scrobbles.py --username sugarsmax

# Skip cached state
python scripts/sync_tidal_scrobbles.py --username sugarsmax --no-cache

# Cap scrobbles submitted
python scripts/sync_tidal_scrobbles.py --max-scrobbles 50

# Mint Last.fm session key (run once)
python scripts/sync_tidal_scrobbles.py --get-session-key
```

### Tidal history spike (run once to authenticate and validate)

```bash
python scripts/spike_tidal_history.py
# Opens a browser URL for Tidal OAuth; saves tokens to .tidal_session.json
```

## Local Development

Install dependencies into the shared venv or a local one:
```bash
pip install -r requirements.txt
```

Credentials go in a `.env` file at the project root (gitignored).
Copy `env.example` to `.env` and fill in:

```
LASTFM_API_KEY=...
LASTFM_API_SECRET=...

# Required for sync_tidal_scrobbles.py (write access):
LASTFM_SESSION_KEY=...     # mint with: python scripts/sync_tidal_scrobbles.py --get-session-key
TIDAL_REFRESH_TOKEN=...    # from: python scripts/spike_tidal_history.py
```

To preview the frontend locally, serve from the project root (a plain `file://` open won't work due to the `fetch()` call):
```bash
python -m http.server 8000
```

## Architecture

| Layer | Files | Role |
|---|---|---|
| Data pipeline | `scripts/update_catalog.py` | Fetches API data, updates catalog JSON |
| Tidal backfill | `scripts/sync_tidal_scrobbles.py` | Fetches Tidal history, scrobbles gaps to Last.fm |
| Tidal spike | `scripts/spike_tidal_history.py` | One-time Tidal OAuth + endpoint investigation tool |
| Catalog | `data/discovery_catalog.json` | Single source of truth; committed to git |
| Resume state | `data/state.json` | Temporary cache for interrupted runs; gitignored |
| Backfill state | `data/scrobble_sync_state.json` | Tracks submitted scrobbles; gitignored |
| Tidal session | `.tidal_session.json` | Tidal OAuth tokens; gitignored — never commit |
| Frontend | `index.html`, `js/app.js`, `css/style.css` | Static site; reads catalog JSON via `fetch()` |
| CI | `.github/workflows/update_catalog.yml` | Runs scripts daily at 02:00 UTC, commits changed JSON |

### Catalog JSON Shape

```json
{
  "metadata": { "last_updated": "...", "username": "...", "total_discoveries": N, "total_graduated": N },
  "catalog": {
    "artist key (lowercase)": {
      "artist": "Display Name",
      "first_discovered": "YYYY-MM-DD HH:MM",
      "last_listened": "YYYY-MM-DD HH:MM",
      "track": "Track Title",
      "artist_url": "https://www.last.fm/user/.../library/music/...",
      "track_url": "https://www.last.fm/music/.../_/...",
      "graduated": false
    }
  }
}
```

## Secrets (GitHub Actions)

Add these under **Settings → Secrets and variables → Actions**:

| Secret | Purpose |
|---|---|
| `LASTFM_API_KEY` | Last.fm read access |
| `LASTFM_API_SECRET` | Last.fm read access |
| `LASTFM_SESSION_KEY` | Last.fm write access (scrobbling) — mint locally first |
| `TIDAL_REFRESH_TOKEN` | Tidal OAuth refresh token — from spike script OAuth flow |
