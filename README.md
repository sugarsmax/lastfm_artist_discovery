# lastfm_artist_discovery

https://sugarsmax.github.io/lastfm_artist_discovery/

A GitHub Pages site that tracks artists discovered via Last.fm scrobbles. Updated nightly by GitHub Actions.

## Pages

**Discoveries** (`index.html`) — Artists heard in the last 7 days that are not in the all-time top 500. Stays in the catalog until they graduate into the top 500.

**Classical Spotter** (`classical.html`) — Filters the discovery catalog for tracks or albums where a classical composer's name appears, performed by someone else.

**Old Favorites** (`familiar.html`) — All non-graduated discovery artists, enriched with each artist's personal top 3 all-time tracks.

## Stack

- Python + `pylast` for data collection (`scripts/update_catalog.py`, `scripts/update_familiar.py`)
- Python + `tidalapi` for Tidal history backfill (`scripts/sync_tidal_scrobbles.py`)
- Static JSON files in `data/` as the data layer
- Vanilla JS frontend; no build step
- GitHub Actions for nightly runs and automatic Pages deployment

## Tidal → Last.fm backfill

Plays from Tidal (e.g. in-car) that are not scrobbled by the Tidal client are
backfilled nightly to Last.fm before the catalog scripts run.

### One-time setup

```bash
# 1. Install dependencies (tidalapi is now included)
pip install -r requirements.txt

# 2. Mint a Last.fm session key (needed for write access)
python scripts/sync_tidal_scrobbles.py --get-session-key
# Follow the prompt; paste the printed key into .env as LASTFM_SESSION_KEY
# and add it as a GitHub Actions secret.

# 3. Authenticate with Tidal (saves .tidal_session.json)
python scripts/spike_tidal_history.py
# Open the printed URL, log in, then set TIDAL_REFRESH_TOKEN in .env
# (copy from .tidal_session.json) and add it as a GitHub Actions secret.

# 4. Dry-run to verify the gap report
python scripts/sync_tidal_scrobbles.py --dry-run
```

### Running the backfill

```bash
# Dry-run (no writes, prints gap)
python scripts/sync_tidal_scrobbles.py --dry-run

# Live run against the API
python scripts/sync_tidal_scrobbles.py --username sugarsmax

# Skip cached state from a previous interrupted run
python scripts/sync_tidal_scrobbles.py --username sugarsmax --no-cache

# Cap scrobbles submitted per run
python scripts/sync_tidal_scrobbles.py --max-scrobbles 50
```

### Credentials

Copy `env.example` to `.env` and fill in all values.
See `docs/tidal_history_spike.md` for Tidal endpoint investigation notes.

### GitHub Actions secrets required

| Secret | Purpose |
|---|---|
| `LASTFM_API_KEY` | Last.fm read access (existing) |
| `LASTFM_API_SECRET` | Last.fm read access (existing) |
| `LASTFM_SESSION_KEY` | Last.fm write access (scrobbling) |
| `TIDAL_REFRESH_TOKEN` | Tidal OAuth refresh token |
