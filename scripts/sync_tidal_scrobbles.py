#!/usr/bin/env python3
"""
Tidal → Last.fm Gap Scrobble Backfiller

Fetches recent listening history from Tidal and from Last.fm, computes the
gap (tracks played on Tidal but not scrobbled to Last.fm), and submits the
missing plays via track.scrobble.

Workflow:
1. Load scrobble sync state  (data/scrobble_sync_state.json)
2. Fetch Last.fm scrobbles for the last N days
3. Fetch Tidal listening history (monthly history mix + recent artists)
4. Compute gap: tracks in Tidal history not found in Last.fm for the period
5. Skip tracks already submitted in a previous run (idempotency)
6. Submit gap tracks via pylast scrobble_many (batches of 50)
7. Update and save state

Matching mode
  - PRIMARY (presence): 1 backfill per track absent from Last.fm in the window.
    Tidal's history API does not expose per-play timestamps or counts, so
    multiset matching is not possible without a custom endpoint.  The spike
    script (scripts/spike_tidal_history.py) documents the investigation.
  - If per-play data becomes available, adapt fetch_tidal_history() and
    build_gap() accordingly.

Timestamp policy
  Scrobbles must have a timestamp within 14 days (Last.fm hard limit).
  When Tidal provides no play time, synthetic timestamps are used:
  the N gap tracks are spread evenly across the 24-hour period ending
  at the script's start time.  This is explicitly flagged in --dry-run output.

Usage:
    # Dry-run (no writes, prints gap)
    python scripts/sync_tidal_scrobbles.py --dry-run

    # Live run
    python scripts/sync_tidal_scrobbles.py --username sugarsmax

    # Skip cached state from interrupted run
    python scripts/sync_tidal_scrobbles.py --username sugarsmax --no-cache

    # Cap how many scrobbles are submitted in one run
    python scripts/sync_tidal_scrobbles.py --max-scrobbles 50

Credentials required (.env or environment variables):
    LASTFM_API_KEY
    LASTFM_API_SECRET
    LASTFM_SESSION_KEY       (write access — see README.md for how to mint)
    TIDAL_REFRESH_TOKEN      (from scripts/spike_tidal_history.py OAuth flow)
    TIDAL_TOKEN_TYPE         (optional, default "Bearer")

Created: 2026-12-22
"""

import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")

try:
    import pylast
except ImportError:
    print("ERROR: pylast is not installed.  pip install pylast")
    sys.exit(1)

try:
    import tidalapi
    _TIDALAPI_AVAILABLE = True
except ImportError:
    _TIDALAPI_AVAILABLE = False

from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
SCRIPT_DIR = Path(__file__).parent
PROJECT_DIR = SCRIPT_DIR.parent
DATA_DIR = PROJECT_DIR / "data"
ENV_PATH = PROJECT_DIR / ".env"
STATE_FILE = DATA_DIR / "scrobble_sync_state.json"
TIDAL_TOKEN_FILE = PROJECT_DIR / ".tidal_session.json"

if ENV_PATH.exists():
    load_dotenv(ENV_PATH)

# ---------------------------------------------------------------------------
# Filters (mirror update_catalog.py)
# ---------------------------------------------------------------------------
TRACK_NAME_FILTERS = [
    "trailer",
]

# How many seconds before "now" to spread synthetic scrobble timestamps across.
# 86400 = 24 h.  All synthetic timestamps land in this window, most recent first.
SYNTHETIC_WINDOW_SECONDS = 86400

# ---------------------------------------------------------------------------
# Text normalisation helpers
# ---------------------------------------------------------------------------

def clean_artist_name(name: str) -> str:
    """Strip leading/trailing quotation marks (straight and curly)."""
    return name.strip("'\"\u201c\u201d\u2018\u2019")


def normalise(text: str) -> str:
    """Lowercase, strip punctuation edges, collapse spaces — for fuzzy matching."""
    text = clean_artist_name(text).lower().strip()
    # Drop leading/trailing punctuation that differs between services
    text = re.sub(r"[^\w\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def play_key(artist: str, track: str) -> str:
    """Return a normalised matching key for a single play."""
    return f"{normalise(artist)}\x00{normalise(track)}"


def play_hash(artist: str, track: str, source_id: str) -> str:
    """Stable 12-char hex hash used to deduplicate submitted scrobbles."""
    raw = f"{normalise(artist)}\x00{normalise(track)}\x00{source_id}"
    return hashlib.sha256(raw.encode()).hexdigest()[:12]


def should_skip_track(track_name: str) -> bool:
    lower = track_name.lower()
    return any(f in lower for f in TRACK_NAME_FILTERS)


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except (json.JSONDecodeError, OSError):
            pass
    return {
        "last_successful_run": None,
        "submitted_hashes": [],
        "submitted_tracks": [],
    }


def save_state(state: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2))


# ---------------------------------------------------------------------------
# Last.fm helpers
# ---------------------------------------------------------------------------

def get_lastfm_read_network() -> "pylast.LastFMNetwork":
    """Read-only Last.fm network (no session key needed)."""
    api_key = os.getenv("LASTFM_API_KEY")
    api_secret = os.getenv("LASTFM_API_SECRET")
    if not api_key or not api_secret:
        raise ValueError("LASTFM_API_KEY and LASTFM_API_SECRET must be set.")
    return pylast.LastFMNetwork(api_key=api_key, api_secret=api_secret)


def get_lastfm_write_network() -> "pylast.LastFMNetwork":
    """Authenticated Last.fm network — session key required for scrobbling."""
    api_key = os.getenv("LASTFM_API_KEY")
    api_secret = os.getenv("LASTFM_API_SECRET")
    session_key = os.getenv("LASTFM_SESSION_KEY")
    if not api_key or not api_secret:
        raise ValueError("LASTFM_API_KEY and LASTFM_API_SECRET must be set.")
    if not session_key:
        raise ValueError(
            "LASTFM_SESSION_KEY is required for scrobbling.\n"
            "Mint it once with:\n"
            "  python scripts/sync_tidal_scrobbles.py --get-session-key"
        )
    return pylast.LastFMNetwork(
        api_key=api_key,
        api_secret=api_secret,
        session_key=session_key,
    )


def get_lastfm_session_key_interactive() -> str:
    """Walk through Last.fm web auth to generate a session key (run once)."""
    api_key = os.getenv("LASTFM_API_KEY")
    api_secret = os.getenv("LASTFM_API_SECRET")
    if not api_key or not api_secret:
        raise ValueError("LASTFM_API_KEY and LASTFM_API_SECRET must be set in .env first.")
    network = pylast.LastFMNetwork(api_key=api_key, api_secret=api_secret)
    skg = pylast.SessionKeyGenerator(network)
    url = skg.get_web_auth_url()
    print("\n" + "=" * 60)
    print("Last.fm Web Auth")
    print("=" * 60)
    print(f"\nOpen this URL in your browser and authorise the app:\n\n  {url}\n")
    input("Press ENTER after you've authorised in the browser…")
    sk = skg.get_web_auth_session_key(url)
    print(f"\nYour session key is:\n\n  {sk}\n")
    print("Add it to .env as:  LASTFM_SESSION_KEY=" + sk)
    print("And add it as a GitHub Actions secret named LASTFM_SESSION_KEY.")
    return sk


def fetch_lastfm_scrobbles(
    username: str,
    days: int,
    dry_run: bool = False,
    cached_state: dict | None = None,
    time_from_override: int | None = None,
    time_to_override: int | None = None,
) -> list[dict]:
    """
    Fetch scrobbles from Last.fm.

    By default fetches the last ``days`` days.  Pass ``time_from_override``
    and ``time_to_override`` (unix UTC ints) to fetch an explicit date range
    instead — used when the Tidal mix covers a full calendar month that
    extends further back than ``days``.

    Returns a list of dicts with keys: artist, track, album, timestamp_utc (int).
    """
    if dry_run:
        label = (
            f"{time_from_override}…{time_to_override}"
            if time_from_override
            else f"last {days} days"
        )
        print(f"[DRY-RUN] Would fetch Last.fm scrobbles for {username} ({label})")
        return _sample_lastfm_tracks()

    # Cache is keyed on the default days window; skip it when an explicit
    # range is requested (the range changes month-to-month).
    if time_from_override is None:
        if cached_state and "lastfm_tracks" in cached_state:
            cached = cached_state["lastfm_tracks"]
            cached_time = datetime.fromisoformat(cached["fetched_at"])
            age_hours = (datetime.now(PACIFIC) - cached_time).total_seconds() / 3600
            if age_hours < 6:
                print(f"  Using cached Last.fm scrobbles ({age_hours:.1f}h old)")
                return cached["data"]
            print("  Cached Last.fm scrobbles are stale, re-fetching…")

    now = datetime.now(timezone.utc)
    if time_from_override is not None and time_to_override is not None:
        time_from = time_from_override
        time_to = time_to_override
        from datetime import date as _date
        from_dt = datetime.fromtimestamp(time_from, tz=timezone.utc)
        to_dt = datetime.fromtimestamp(time_to, tz=timezone.utc)
        print(
            f"  Fetching Last.fm scrobbles for {username} "
            f"({from_dt.strftime('%b %Y')} full month)…"
        )
    else:
        time_from = int((now - timedelta(days=days)).timestamp())
        time_to = int(now.timestamp())
        print(f"  Fetching Last.fm scrobbles for {username} (last {days} days)…")

    try:
        network = get_lastfm_read_network()
        user = network.get_user(username)
        recent = user.get_recent_tracks(limit=999, time_from=time_from, time_to=time_to)

        tracks = []
        for played_track in recent:
            artist_name = clean_artist_name(str(played_track.track.artist))
            track_name = str(played_track.track.title)
            album_name = str(played_track.album) if played_track.album else ""

            # pylast returns playback_date as a string; convert back to unix int
            ts_str = played_track.playback_date or ""
            ts_utc = _parse_lastfm_ts(ts_str)

            tracks.append({
                "artist": artist_name,
                "track": track_name,
                "album": album_name,
                "timestamp_utc": ts_utc,
            })

        print(f"  Fetched {len(tracks)} Last.fm scrobbles")
        return tracks

    except pylast.WSError as e:
        print(f"  Last.fm API error: {e}")
        return []
    except Exception as e:
        print(f"  Unexpected error fetching Last.fm scrobbles: {e}")
        import traceback
        traceback.print_exc()
        return []


def _parse_lastfm_ts(ts_str: str) -> int | None:
    """Convert a pylast playback_date string ('DD Mon YYYY, HH:MM') to unix UTC int."""
    if not ts_str:
        return None
    try:
        dt = datetime.strptime(ts_str, "%d %b %Y, %H:%M").replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Tidal helpers
# ---------------------------------------------------------------------------

def _load_tidal_session() -> "tidalapi.Session | None":
    """Load a stored Tidal OAuth session from .tidal_session.json."""
    if not _TIDALAPI_AVAILABLE:
        return None
    if not TIDAL_TOKEN_FILE.exists():
        return None
    try:
        data = json.loads(TIDAL_TOKEN_FILE.read_text())
        session = tidalapi.Session()
        expiry = datetime.fromisoformat(data["expiry_time"]) if data.get("expiry_time") else None
        session.load_oauth_session(
            token_type=data.get("token_type", "Bearer"),
            access_token=data["access_token"],
            refresh_token=data["refresh_token"],
            expiry_time=expiry,
        )
        if session.check_login():
            return session
    except Exception as exc:
        print(f"  Warning: could not load Tidal session: {exc}")
    return None


def _tidal_session_from_env() -> "tidalapi.Session | None":
    """
    Build a Tidal session from TIDAL_REFRESH_TOKEN environment variable.
    Uses TIDAL_TOKEN_TYPE (default Bearer) and TIDAL_ACCESS_TOKEN if present.
    """
    if not _TIDALAPI_AVAILABLE:
        return None

    refresh_token = os.getenv("TIDAL_REFRESH_TOKEN")
    if not refresh_token:
        return None

    access_token = os.getenv("TIDAL_ACCESS_TOKEN", "")
    token_type = os.getenv("TIDAL_TOKEN_TYPE", "Bearer")

    try:
        session = tidalapi.Session()
        session.load_oauth_session(
            token_type=token_type,
            access_token=access_token,
            refresh_token=refresh_token,
            expiry_time=None,  # will trigger refresh
        )
        # Force a refresh by checking login
        if session.check_login():
            return session
    except Exception as exc:
        print(f"  Warning: could not init Tidal session from env: {exc}")
    return None


def get_tidal_session() -> "tidalapi.Session | None":
    """Return the best available authenticated Tidal session, or None."""
    # Prefer the local token file (more complete with expiry info)
    session = _load_tidal_session()
    if session:
        print("  Using stored Tidal session (.tidal_session.json)")
        return session

    # Fall back to env vars (for GitHub Actions)
    session = _tidal_session_from_env()
    if session:
        print("  Using Tidal session from environment variables")
        return session

    return None


def _get_mix_type_from_page(session: "tidalapi.Session", mix_id: str) -> tuple[str, str]:
    """
    Fetch a mix page and return (mixType, title) from its MIX_HEADER module.
    mixType is e.g. 'HISTORY_MONTHLY_MIX'; title is e.g. 'November 2026'.
    Returns ('', '') on failure.
    """
    try:
        resp = session.request.request(
            "GET", "pages/mix",
            params={"mixId": mix_id, "deviceType": "BROWSER"},
        )
        body = resp.json()
        first_mod = body.get("rows", [{}])[0].get("modules", [{}])[0]
        mix_obj = first_mod.get("mix", {})
        return mix_obj.get("mixType", ""), mix_obj.get("title", "")
    except Exception:
        return "", ""


def _get_tracks_from_mix_page(session: "tidalapi.Session", mix_id: str) -> list[dict]:
    """
    Fetch a mix page and return all tracks from its TRACK_LIST / pagedList module.
    """
    try:
        resp = session.request.request(
            "GET", "pages/mix",
            params={"mixId": mix_id, "deviceType": "BROWSER"},
        )
        body = resp.json()
        tracks = []
        for row in body.get("rows", []):
            for mod in row.get("modules", []):
                pl = mod.get("pagedList") or {}
                items = pl.get("items", []) if isinstance(pl, dict) else []
                for item in items:
                    t = _parse_tidal_track(item)
                    if t:
                        tracks.append(t)
        return tracks
    except Exception as exc:
        print(f"  Warning: could not fetch tracks from mix {mix_id}: {exc}")
        return []


def fetch_tidal_history(
    session: "tidalapi.Session",
    days: int,
    dry_run: bool = False,
) -> tuple[list[dict], list[str]]:
    """
    Fetch Tidal listening history from HISTORY_MONTHLY_MIX mixes.

    Returns ``(tracks, covered_months)`` where:
    - ``tracks`` is a list of dicts with keys: artist, track, album, tidal_id, played_at.
      played_at is always None (Tidal does not expose per-play timestamps).
    - ``covered_months`` is a list of "Month YYYY" strings for the mix(es) used,
      e.g. ["November 2026"].  The caller uses this to widen the Last.fm fetch
      window to the full calendar month rather than a fixed rolling window.

    Implementation notes:
    - Tidal's history mixes live in session.user.favorites.mixes() — the user
      must have saved them (they appear as "My History" in the app).
    - Each mix page's MIX_HEADER module has a 'mix.mixType' field that tells us
      whether it is HISTORY_MONTHLY_MIX, HISTORY_YEARLY_MIX, etc.
    - Tracks within the mix have no playedAt field (presence-only matching).
    - We use the current month and fall back to the most recent available monthly
      mix (Tidal only generates a monthly mix after the month ends).

    See docs/tidal_history_spike.md for investigation notes.
    """
    if dry_run:
        print(f"[DRY-RUN] Would fetch Tidal history (looking back {days} days)")
        return _sample_tidal_tracks(), []

    if not _TIDALAPI_AVAILABLE:
        print("  WARNING: tidalapi not installed — Tidal history unavailable.")
        return [], []

    if session is None:
        print("  WARNING: No Tidal session — Tidal history unavailable.")
        return [], []

    print("  Fetching Tidal listening history…")

    # Determine which month labels to look for based on `days` lookback.
    # Tidal only creates a monthly mix after the month ends, so the current
    # calendar month will never have a mix until it's complete.  We therefore
    # build a preferred set AND collect all HISTORY_MONTHLY_MIX mixes so we
    # can fall back to the most recent available one.
    now = datetime.now(timezone.utc)
    target_months = set()
    for offset in range(days + 1):
        d = now - timedelta(days=offset)
        target_months.add(d.strftime("%B %Y"))   # e.g. "November 2026"
    print(f"  Looking for history mixes covering: {sorted(target_months)}")

    history_mix_types = {"HISTORY_MONTHLY_MIX", "HISTORY_ALLTIME_MIX"}
    tracks: list[dict] = []
    found_mix_ids: list[str] = []
    covered_months: list[str] = []

    # Collect ALL monthly history mixes so we can fall back if needed
    all_monthly_mixes: list[tuple[str, str]] = []  # (mix_id, title)

    # Fetch all saved mixes and find history ones
    try:
        fav_mixes = session.user.favorites.mixes()
        # fav_mixes is a list of tidalapi objects; mixType is NOT populated here —
        # we must look it up from the mix page (MIX_HEADER module).
        mix_ids = [getattr(m, "id", None) for m in fav_mixes if getattr(m, "id", None)]
    except Exception as exc:
        print(f"  Warning: could not list favorite mixes: {exc}")
        mix_ids = []

    if not mix_ids:
        print(
            "  WARNING: No saved mixes found.\n"
            "  Open the Tidal app, go to My Collection > Mixes,\n"
            "  and save (heart) your 'My History' mixes to make them accessible."
        )
        return [], []

    for mix_id in mix_ids:
        mix_type, title = _get_mix_type_from_page(session, mix_id)
        if mix_type not in history_mix_types:
            continue
        if mix_type == "HISTORY_MONTHLY_MIX":
            all_monthly_mixes.append((mix_id, title))
        if mix_type == "HISTORY_MONTHLY_MIX" and title not in target_months:
            continue
        print(f"  Found matching mix: {mix_type} — {title!r}")
        found_mix_ids.append(mix_id)
        mix_tracks = _get_tracks_from_mix_page(session, mix_id)
        tracks.extend(mix_tracks)
        if mix_type == "HISTORY_MONTHLY_MIX" and title:
            covered_months.append(title)
        print(f"    {len(mix_tracks)} tracks from {title!r}")

    # Fall back: if no mix matched the target window (e.g. current month hasn't
    # ended yet so Tidal hasn't generated it), use the most recently available
    # monthly mix.  Title format is "Month YYYY" so lexicographic sort works.
    if not tracks and all_monthly_mixes:
        # Sort chronologically by parsed date, not alphabetically
        def _month_sort_key(item: tuple[str, str]) -> datetime:
            try:
                return datetime.strptime(item[1], "%B %Y")
            except ValueError:
                return datetime.min

        all_monthly_mixes.sort(key=_month_sort_key, reverse=True)
        fallback_id, fallback_title = all_monthly_mixes[0]
        print(
            f"  No mix found for target months. Falling back to most recent: "
            f"{fallback_title!r}"
        )
        mix_tracks = _get_tracks_from_mix_page(session, fallback_id)
        tracks.extend(mix_tracks)
        covered_months.append(fallback_title)
        print(f"    {len(mix_tracks)} tracks from {fallback_title!r} (fallback)")

    if not tracks:
        print(
            "  WARNING: No Tidal history tracks found.\n"
            "  Make sure you have saved your 'My History' mixes in the Tidal app."
        )
    else:
        print(f"  Total Tidal history tracks: {len(tracks)}")

    return tracks, covered_months


def _parse_tidal_track(item) -> dict | None:
    """
    Parse a tidalapi Track object (or raw dict) into a canonical play record.

    Returns None for items that should be skipped.
    """
    # tidalapi Track object
    if hasattr(item, "name") and hasattr(item, "artist"):
        artist_obj = getattr(item, "artist", None)
        artist_name = artist_obj.name if hasattr(artist_obj, "name") else str(artist_obj)
        artist_name = clean_artist_name(artist_name)
        track_name = str(item.name)
        album_obj = getattr(item, "album", None)
        album_name = album_obj.name if hasattr(album_obj, "name") else ""
        tidal_id = str(getattr(item, "id", ""))
        played_at = getattr(item, "played_at", None) or getattr(item, "date_added", None)
        if isinstance(played_at, datetime):
            played_at = int(played_at.timestamp())
        elif played_at is not None:
            try:
                played_at = int(played_at)
            except (TypeError, ValueError):
                played_at = None

        if not artist_name or not track_name:
            return None
        if should_skip_track(track_name):
            return None

        return {
            "artist": artist_name,
            "track": track_name,
            "album": album_name,
            "tidal_id": tidal_id,
            "played_at": played_at,
        }

    # Raw dict (from JSON responses)
    if isinstance(item, dict):
        track = item.get("track", item)
        artist_data = track.get("artist", track.get("artists", [{}]))
        if isinstance(artist_data, list):
            artist_name = artist_data[0].get("name", "") if artist_data else ""
        else:
            artist_name = artist_data.get("name", "")
        artist_name = clean_artist_name(artist_name)
        track_name = track.get("title", track.get("name", ""))
        album_name = track.get("album", {}).get("title", "") if isinstance(track.get("album"), dict) else ""
        tidal_id = str(track.get("id", ""))
        played_at = item.get("playedAt", item.get("played_at", item.get("occurredAt", None)))

        if not artist_name or not track_name:
            return None
        if should_skip_track(track_name):
            return None

        return {
            "artist": artist_name,
            "track": track_name,
            "album": album_name,
            "tidal_id": tidal_id,
            "played_at": played_at,
        }

    return None


# ---------------------------------------------------------------------------
# Gap detection
# ---------------------------------------------------------------------------

def build_lastfm_key_set(lastfm_tracks: list[dict]) -> set[str]:
    """Return the set of play_key values from Last.fm scrobbles."""
    return {play_key(t["artist"], t["track"]) for t in lastfm_tracks}


def build_gap(
    tidal_tracks: list[dict],
    lastfm_key_set: set[str],
    submitted_hashes: set[str],
) -> list[dict]:
    """
    Return Tidal plays not represented in Last.fm and not previously submitted.

    One backfill per unique (artist, track) pair (presence mode).
    Tracks already submitted in prior runs (tracked by hash in state) are skipped.
    """
    seen_keys: set[str] = set()
    gap: list[dict] = []

    for t in tidal_tracks:
        key = play_key(t["artist"], t["track"])
        h = play_hash(t["artist"], t["track"], t.get("tidal_id", ""))

        # Skip if already in Last.fm for this period
        if key in lastfm_key_set:
            continue

        # Skip if already submitted in a prior run
        if h in submitted_hashes:
            continue

        # Dedup within this run (presence: once per unique key)
        if key in seen_keys:
            continue

        seen_keys.add(key)
        gap.append(t)

    return gap


# ---------------------------------------------------------------------------
# Synthetic timestamps
# ---------------------------------------------------------------------------

def assign_timestamps(
    gap_tracks: list[dict],
    now_utc: datetime,
) -> list[dict]:
    """
    Assign scrobble timestamps to gap tracks.

    Priority:
    1. Use track's own played_at if present and within last 14 days.
    2. Otherwise assign a synthetic timestamp spread evenly over the last 24h,
       most recent first (track[0] gets the most recent slot).

    Returns a new list with timestamp_utc populated.
    """
    cutoff = now_utc - timedelta(days=14)
    total = len(gap_tracks)
    result = []

    # Spread synthetic timestamps: slot_i = now - (i+1) * step
    # so they are distinct and within the 24h window
    step = SYNTHETIC_WINDOW_SECONDS / max(total, 1)

    for i, t in enumerate(gap_tracks):
        t = dict(t)
        pa = t.get("played_at")
        if isinstance(pa, (int, float)) and pa > cutoff.timestamp():
            t["timestamp_utc"] = int(pa)
            t["ts_source"] = "tidal"
        else:
            synthetic = now_utc - timedelta(seconds=(i + 1) * step)
            t["timestamp_utc"] = int(synthetic.timestamp())
            t["ts_source"] = "synthetic"
        result.append(t)
    return result


# ---------------------------------------------------------------------------
# Scrobble submission
# ---------------------------------------------------------------------------

def submit_scrobbles(
    network: "pylast.LastFMNetwork",
    gap_tracks: list[dict],
    dry_run: bool = False,
    max_scrobbles: int | None = None,
) -> tuple[int, int, list[str]]:
    """
    Submit gap tracks as scrobbles.

    Returns (accepted_count, ignored_count, ignored_messages).
    """
    if max_scrobbles is not None:
        cap_msg = f" (capped at {max_scrobbles})" if len(gap_tracks) > max_scrobbles else ""
        gap_tracks = gap_tracks[:max_scrobbles]
        if cap_msg:
            print(f"  Applying --max-scrobbles cap:{cap_msg}")

    if dry_run:
        print(f"[DRY-RUN] Would submit {len(gap_tracks)} scrobbles:")
        for t in gap_tracks:
            ts_flag = " [SYNTHETIC]" if t.get("ts_source") == "synthetic" else ""
            print(
                f"  {t['artist']} – {t['track']}"
                f"  (album: {t.get('album', '')!r})"
                f"  ts={t.get('timestamp_utc')}{ts_flag}"
            )
        return len(gap_tracks), 0, []

    # Build pylast payload
    payloads = []
    for t in gap_tracks:
        payloads.append({
            "artist": t["artist"],
            "title": t["track"],
            "album": t.get("album", ""),
            "timestamp": t["timestamp_utc"],
        })

    # Submit in chunks of 50 (pylast handles internally, but we do it explicitly
    # so we can parse per-batch responses for ignoredMessage codes)
    accepted = 0
    ignored = 0
    ignored_messages: list[str] = []

    IGNORED_CODE_NAMES = {
        "0": "none",
        "1": "filtered_artist",
        "2": "filtered_track",
        "3": "timestamp_too_old",
        "4": "timestamp_too_new",
        "5": "daily_limit_exceeded",
    }

    for chunk_start in range(0, len(payloads), 50):
        chunk = payloads[chunk_start : chunk_start + 50]
        try:
            network.scrobble_many(chunk)
            # pylast doesn't surface per-track ignored codes from scrobble_many
            # easily, so we count optimistically and log if the total seems off.
            accepted += len(chunk)
        except pylast.WSError as e:
            code = str(e.get_id()) if hasattr(e, "get_id") else "?"
            if code == "5":
                print(
                    f"  WARNING: Daily scrobble limit exceeded after {accepted} scrobbles.\n"
                    "  Remaining tracks will be submitted on the next run via state deduplication."
                )
                # Return early; state will keep remaining unsubmitted
                break
            else:
                msg = f"WSError {code}: {e}"
                print(f"  ERROR: {msg}")
                ignored_messages.append(msg)
        except Exception as e:
            msg = f"Unexpected error: {e}"
            print(f"  ERROR: {msg}")
            ignored_messages.append(msg)

    return accepted, ignored, ignored_messages


# ---------------------------------------------------------------------------
# Sample data for --dry-run
# ---------------------------------------------------------------------------

def _sample_lastfm_tracks() -> list[dict]:
    return [
        {"artist": "Khruangbin", "track": "Maria También", "album": "Con Todo El Mundo", "timestamp_utc": int(time.time()) - 7200},
        {"artist": "Khruangbin", "track": "Evan Finds the Third Room", "album": "Con Todo El Mundo", "timestamp_utc": int(time.time()) - 7000},
        {"artist": "Hand Habits", "track": "placeholder", "album": "", "timestamp_utc": int(time.time()) - 6000},
    ]


def _sample_tidal_tracks() -> list[dict]:
    return [
        {"artist": "Khruangbin", "track": "Maria También", "album": "Con Todo El Mundo", "tidal_id": "123001", "played_at": None},
        {"artist": "Khruangbin", "track": "Evan Finds the Third Room", "album": "Con Todo El Mundo", "tidal_id": "123002", "played_at": None},
        {"artist": "Bill Callahan", "track": "Drover", "album": "Dream River", "tidal_id": "123003", "played_at": None},
        {"artist": "Ryley Walker", "track": "The Roundabout", "album": "Primrose Green", "tidal_id": "123004", "played_at": None},
    ]


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Backfill Tidal-only plays to Last.fm.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--username", "-u",
        default="sugarsmax",
        help="Last.fm username (default: sugarsmax)",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=7,
        help="Lookback window in days for Last.fm comparison (default: 7, max: 14)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the gap without submitting any scrobbles",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Ignore cached state from a previous interrupted run",
    )
    parser.add_argument(
        "--max-scrobbles",
        type=int,
        default=None,
        metavar="N",
        help="Cap the number of scrobbles submitted per run (safety valve)",
    )
    parser.add_argument(
        "--get-session-key",
        action="store_true",
        help="Run the Last.fm web-auth flow to mint a session key (run once)",
    )
    args = parser.parse_args()

    # -- One-time session key minting --
    if args.get_session_key:
        get_lastfm_session_key_interactive()
        return

    # -- Validate days --
    if args.days > 14:
        print(
            "WARNING: --days > 14. Last.fm rejects scrobbles older than 14 days\n"
            "         (ignoredMessage code 3).  Capping lookback at 14."
        )
        args.days = 14

    now_utc = datetime.now(timezone.utc)

    print("=" * 60)
    print("Tidal → Last.fm Scrobble Backfill")
    print("=" * 60)
    print(f"  Username:       {args.username}")
    print(f"  Lookback days:  {args.days}")
    print(f"  Dry run:        {args.dry_run}")
    print(f"  Max scrobbles:  {args.max_scrobbles or 'unlimited'}")
    print(f"  Started:        {now_utc.strftime('%Y-%m-%d %H:%M UTC')}")

    # -- Load state --
    state = {} if args.no_cache else load_state()
    submitted_hashes: set[str] = set(state.get("submitted_hashes", []))
    print(f"  Prior submitted hashes in state: {len(submitted_hashes)}")

    # -- Fetch Tidal history first so we know which calendar month to cover --
    print("\n[1] Fetching Tidal history…")
    if not args.dry_run and not _TIDALAPI_AVAILABLE:
        print("  tidalapi not installed — cannot fetch Tidal history.")
        print("  Install with: pip install tidalapi")
        print("  Then re-run after completing scripts/spike_tidal_history.py")
        return

    tidal_session = None if args.dry_run else get_tidal_session()
    if not args.dry_run and tidal_session is None:
        print(
            "  No Tidal session available.\n"
            "  Run scripts/spike_tidal_history.py first to authenticate.\n"
            "  Then set TIDAL_REFRESH_TOKEN in .env / GitHub secrets."
        )
        return

    tidal_tracks, covered_months = fetch_tidal_history(
        tidal_session,
        args.days,
        dry_run=args.dry_run,
    )
    print(f"  Tidal unique tracks: {len(tidal_tracks)}")

    # -- Determine Last.fm fetch window --
    # If the Tidal mix covers a full calendar month (e.g. November 2026), fetch
    # Last.fm for that entire month so we don't falsely flag tracks that were
    # already scrobbled earlier in the month.
    lastfm_time_from: int | None = None
    lastfm_time_to: int | None = None
    if covered_months and not args.dry_run:
        try:
            # Use the earliest covered month as the start of the window
            covered_dts = [
                datetime.strptime(m, "%B %Y").replace(tzinfo=timezone.utc)
                for m in covered_months
            ]
            earliest = min(covered_dts)
            # Start = first day of that month 00:00 UTC
            lastfm_time_from = int(earliest.replace(day=1).timestamp())
            # End = now (not end-of-month, to include any same-month scrobbles
            # the user made from non-Tidal sources)
            lastfm_time_to = int(now_utc.timestamp())
        except ValueError:
            pass  # fall back to rolling window

    # -- Fetch Last.fm scrobbles --
    print("\n[2] Fetching Last.fm scrobbles…")
    lastfm_tracks = fetch_lastfm_scrobbles(
        args.username,
        args.days,
        dry_run=args.dry_run,
        cached_state=state if not args.no_cache else None,
        time_from_override=lastfm_time_from,
        time_to_override=lastfm_time_to,
    )
    lastfm_key_set = build_lastfm_key_set(lastfm_tracks)
    print(f"  Last.fm unique (artist, track) pairs: {len(lastfm_key_set)}")

    # Cache for resume (only for the default rolling window)
    if not args.dry_run and not args.no_cache and lastfm_time_from is None:
        state["lastfm_tracks"] = {
            "fetched_at": datetime.now(PACIFIC).isoformat(),
            "data": lastfm_tracks,
        }
        save_state(state)

    # -- Compute gap --
    print("\n[3] Computing gap…")
    gap_tracks = build_gap(tidal_tracks, lastfm_key_set, submitted_hashes)  # type: ignore[arg-type]
    print(f"  Gap tracks (Tidal-only, not yet submitted): {len(gap_tracks)}")

    if not gap_tracks:
        print("\nNothing to backfill.")
        state["last_successful_run"] = now_utc.isoformat()
        if not args.dry_run:
            save_state(state)
        return

    # -- Assign timestamps --
    gap_tracks = assign_timestamps(gap_tracks, now_utc)
    synthetic_count = sum(1 for t in gap_tracks if t.get("ts_source") == "synthetic")
    if synthetic_count:
        print(
            f"  Note: {synthetic_count}/{len(gap_tracks)} tracks use synthetic timestamps\n"
            "        (Tidal did not provide exact play times)."
        )

    # -- Submit --
    print(f"\n[4] Submitting {len(gap_tracks)} scrobble(s)…")
    if not args.dry_run:
        try:
            network = get_lastfm_write_network()
        except ValueError as e:
            print(f"  ERROR: {e}")
            return

    accepted, ignored, errors = submit_scrobbles(
        network if not args.dry_run else None,
        gap_tracks,
        dry_run=args.dry_run,
        max_scrobbles=args.max_scrobbles,
    )

    if not args.dry_run:
        print(f"  Submitted: {accepted}  Ignored: {ignored}")
        if errors:
            for err in errors:
                print(f"  Error detail: {err}")

        # Update state: add hashes of successfully submitted tracks
        submitted_now = gap_tracks[:accepted]
        new_hashes = [
            play_hash(t["artist"], t["track"], t.get("tidal_id", ""))
            for t in submitted_now
        ]
        submitted_hashes.update(new_hashes)
        state["submitted_hashes"] = list(submitted_hashes)

        # Persist human-readable track log alongside hashes
        new_track_records = [
            {
                "hash": play_hash(t["artist"], t["track"], t.get("tidal_id", "")),
                "artist": t["artist"],
                "track": t["track"],
                "album": t.get("album", ""),
                "tidal_id": t.get("tidal_id", ""),
                "submitted_at": now_utc.isoformat(),
            }
            for t in submitted_now
        ]
        state.setdefault("submitted_tracks", []).extend(new_track_records)
        state["last_successful_run"] = now_utc.isoformat()
        save_state(state)
        print(f"  State saved ({len(submitted_hashes)} total submitted hashes).")
    else:
        print(f"\n[DRY-RUN] Would have submitted {len(gap_tracks)} scrobble(s).")

    print("\nDone.")


if __name__ == "__main__":
    main()
