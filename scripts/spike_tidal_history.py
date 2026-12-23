#!/usr/bin/env python3
"""
Tidal History Spike — Phase 0

Authenticates with Tidal via OAuth, then exhaustively probes endpoints
to find the most useful "recently played" or listening history data.

Run this locally ONCE to determine which Tidal endpoint returns your
car plays, and whether per-play timestamps are available.

Usage:
    python scripts/spike_tidal_history.py
    python scripts/spike_tidal_history.py --token-file .tidal_session.json
    python scripts/spike_tidal_history.py --token-file .tidal_session.json --reauth

Output:
    Prints a summary of each endpoint tried, plus a JSON snapshot saved to
    docs/tidal_history_spike_findings.json for reference.

Requirements:
    tidalapi (included in requirements.txt since Phase 0):
        pip install tidalapi  (or: pip install -r requirements.txt)
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

try:
    import tidalapi
except ImportError:
    print("ERROR: tidalapi is not installed.")
    print("Install it with:  pip install -r requirements.txt")
    sys.exit(1)

SCRIPT_DIR = Path(__file__).parent
PROJECT_DIR = SCRIPT_DIR.parent
DOCS_DIR = PROJECT_DIR / "docs"
DOCS_DIR.mkdir(exist_ok=True)

DEFAULT_TOKEN_FILE = PROJECT_DIR / ".tidal_session.json"
FINDINGS_FILE = DOCS_DIR / "tidal_history_spike_findings.json"


# ---------------------------------------------------------------------------
# Session helpers
# ---------------------------------------------------------------------------

def save_session(session: "tidalapi.Session", token_file: Path) -> None:
    """Persist OAuth tokens to a local JSON file (gitignored)."""
    data = {
        "token_type": session.token_type,
        "access_token": session.access_token,
        "refresh_token": session.refresh_token,
        "expiry_time": session.expiry_time.isoformat() if session.expiry_time else None,
    }
    token_file.write_text(json.dumps(data, indent=2))
    print(f"  Session saved to {token_file}")


def load_session(session: "tidalapi.Session", token_file: Path) -> bool:
    """Load stored OAuth tokens; return True if the session is valid."""
    if not token_file.exists():
        return False
    try:
        data = json.loads(token_file.read_text())
        expiry = datetime.fromisoformat(data["expiry_time"]) if data.get("expiry_time") else None
        session.load_oauth_session(
            token_type=data["token_type"],
            access_token=data["access_token"],
            refresh_token=data["refresh_token"],
            expiry_time=expiry,
        )
        return session.check_login()
    except Exception as exc:
        print(f"  Could not load stored session: {exc}")
        return False


def get_session(token_file: Path, force_reauth: bool = False) -> "tidalapi.Session":
    """Return an authenticated Tidal session, loading or re-minting tokens."""
    session = tidalapi.Session()

    if not force_reauth and load_session(session, token_file):
        print(f"  Loaded existing session from {token_file}")
        return session

    print("  Starting Tidal OAuth device-code flow…")
    print("  Open the URL that appears below and log in with your Tidal account.")
    login, future = session.login_oauth()
    print(f"  Login URL: {login.verification_uri_complete}")
    print("  Waiting for authorization…")
    future.result()

    if not session.check_login():
        print("ERROR: Authentication failed.")
        sys.exit(1)

    save_session(session, token_file)
    print("  Authenticated successfully.")
    return session


# ---------------------------------------------------------------------------
# Raw request helper (using tidalapi's internal request object)
# ---------------------------------------------------------------------------

def raw_get(session, path: str, params: dict | None = None):
    """
    Make a raw GET via tidalapi's session.request.
    Returns (status_code_or_None, body_dict_or_str, error_str_or_None).
    """
    try:
        resp = session.request.request("GET", path, params=params or {})
        try:
            return resp.status_code, resp.json(), None
        except Exception:
            return resp.status_code, resp.text, None
    except Exception as exc:
        return None, None, str(exc)


# ---------------------------------------------------------------------------
# Probes
# ---------------------------------------------------------------------------

def probe_pages_home(session, user_id: int, findings: list) -> list[str]:
    """
    Fetch pages/home and print all section types.
    Returns a list of history mix IDs found.
    """
    print("\n=== pages/home ===")
    status, body, err = raw_get(session, "pages/home", {"deviceType": "BROWSER"})
    print(f"  Status: {status}  Error: {err}")

    history_mix_ids = []
    if not isinstance(body, dict):
        print(f"  Body: {str(body)[:300]}")
        return history_mix_ids

    # Save full raw response for inspection
    raw_path = DOCS_DIR / "tidal_home_raw.json"
    raw_path.write_text(json.dumps(body, indent=2, default=str))
    print(f"  Full home response saved to {raw_path}")

    # Walk all rows/sections and print their types
    rows = body.get("rows", body.get("sections", body.get("categories", [])))
    print(f"  Top-level keys: {list(body.keys())}")
    print(f"  Row/section count: {len(rows)}")

    history_mix_type_values = {
        "HISTORY_ALLTIME_MIX", "HISTORY_MONTHLY_MIX", "HISTORY_YEARLY_MIX"
    }

    for i, row in enumerate(rows):
        # rows may contain "modules" rather than items directly
        modules = row.get("modules", row.get("items", [row]))
        for mod in modules:
            mod_type = (
                mod.get("type", "")
                or mod.get("moduleType", "")
                or mod.get("mixType", "")
            )
            title = (
                mod.get("title", "")
                or mod.get("header", {}).get("title", "") if isinstance(mod.get("header"), dict) else ""
            )
            print(f"  [{i}] type={mod_type!r:40s} title={str(title)[:50]!r}")

            # Look for history mixes inside items
            inner_items = mod.get("items", mod.get("pagedList", {}).get("items", []) if isinstance(mod.get("pagedList"), dict) else [])
            for item in (inner_items or []):
                item_type = item.get("type", item.get("mixType", ""))
                item_id = item.get("id", item.get("mixId", ""))
                if item_type in history_mix_type_values and item_id:
                    print(f"    ** HISTORY MIX FOUND: id={item_id} type={item_type}")
                    history_mix_ids.append(item_id)
                # Also look for items nested one more level (tidalapi pages structure)
                if isinstance(item.get("item"), dict):
                    inner = item["item"]
                    t = inner.get("type", inner.get("mixType", ""))
                    iid = inner.get("id", inner.get("mixId", ""))
                    if t in history_mix_type_values and iid:
                        print(f"    ** HISTORY MIX (nested): id={iid} type={t}")
                        history_mix_ids.append(iid)

    findings.append({
        "label": "pages/home",
        "status": status,
        "has_tracks": False,
        "history_mix_ids": history_mix_ids,
    })
    return history_mix_ids


def probe_mix(session, mix_id: str, label: str, findings: list) -> bool:
    """Fetch a mix by ID and print its tracks. Returns True if tracks found."""
    print(f"\n=== Mix: {label} (id={mix_id}) ===")
    status, body, err = raw_get(
        session, "pages/mix",
        {"mixId": mix_id, "deviceType": "BROWSER"}
    )
    print(f"  Status: {status}  Error: {err}")
    if not isinstance(body, dict):
        return False

    # Save for inspection
    (DOCS_DIR / f"tidal_mix_{mix_id[:8]}.json").write_text(
        json.dumps(body, indent=2, default=str)
    )

    # Dig for tracks
    tracks = []
    for section in body.get("rows", body.get("sections", body.get("categories", []))):
        for mod in section.get("modules", section.get("items", [section])):
            page_list = mod.get("pagedList", {}) if isinstance(mod.get("pagedList"), dict) else {}
            items = page_list.get("items", mod.get("items", []))
            for item in (items or []):
                track = item.get("item", item)  # sometimes nested
                artist_data = track.get("artist", track.get("artists", [{}]))
                if isinstance(artist_data, list):
                    artist = artist_data[0].get("name", "") if artist_data else ""
                else:
                    artist = artist_data.get("name", "")
                title = track.get("title", track.get("name", ""))
                played_at = item.get("playedAt") or item.get("played_at") or track.get("playedAt")
                if title:
                    tracks.append({
                        "artist": artist,
                        "track": title,
                        "played_at": played_at,
                    })

    has_ts = any(t["played_at"] for t in tracks)
    print(f"  Tracks found: {len(tracks)}  Has timestamps: {has_ts}")
    for t in tracks[:5]:
        print(f"    {t['artist']} – {t['track']}  (played_at={t['played_at']})")

    findings.append({
        "label": label,
        "mix_id": mix_id,
        "status": status,
        "has_tracks": bool(tracks),
        "track_count": len(tracks),
        "has_timestamps": has_ts,
        "sample_tracks": tracks[:3],
    })
    return bool(tracks)


def probe_tidalapi_mixes(session, findings: list):
    """Use tidalapi high-level API to list all mixes and find history ones."""
    print("\n=== tidalapi high-level mix list ===")
    history_mix_type_values = {
        "HISTORY_ALLTIME_MIX", "HISTORY_MONTHLY_MIX", "HISTORY_YEARLY_MIX"
    }
    history_ids = []

    # Try session.mixes() — returns Page in 0.9.0, need to iterate
    try:
        mixes_page = session.mixes()
        print(f"  session.mixes() type: {type(mixes_page).__name__}")
        # Page object — iterate directly or via .items / .get_next
        all_mixes = []
        if hasattr(mixes_page, "__iter__"):
            for item in mixes_page:
                all_mixes.append(item)
        elif hasattr(mixes_page, "items"):
            all_mixes = mixes_page.items
        print(f"  Mixes from session: {len(all_mixes)}")
        for m in all_mixes:
            mt_val = getattr(getattr(m, "mix_type", None), "value", str(getattr(m, "mix_type", "")))
            mid = getattr(m, "id", "?")
            title = getattr(m, "title", "?")
            print(f"    id={mid}  type={mt_val!r:35s}  title={title!r}")
            if mt_val in history_mix_type_values:
                print(f"    ** HISTORY MIX: {mid}")
                history_ids.append(mid)
    except Exception as exc:
        print(f"  session.mixes() failed: {exc}")

    # Try user.favorites.mixes()
    try:
        fav_mixes_page = session.user.favorites.mixes()
        print(f"\n  session.user.favorites.mixes() type: {type(fav_mixes_page).__name__}")
        fav_mixes = []
        if hasattr(fav_mixes_page, "__iter__"):
            for item in fav_mixes_page:
                fav_mixes.append(item)
        elif hasattr(fav_mixes_page, "items"):
            fav_mixes = fav_mixes_page.items
        elif isinstance(fav_mixes_page, list):
            fav_mixes = fav_mixes_page
        print(f"  Fav mixes count: {len(fav_mixes)}")
        for m in fav_mixes:
            mt_val = getattr(getattr(m, "mix_type", None), "value", str(getattr(m, "mix_type", "")))
            mid = getattr(m, "id", "?")
            print(f"    id={mid}  type={mt_val!r}")
            if mt_val in history_mix_type_values:
                history_ids.append(mid)
    except Exception as exc:
        print(f"  user.favorites.mixes() failed: {exc}")

    findings.append({
        "label": "tidalapi_mix_list",
        "history_mix_ids": history_ids,
    })
    return history_ids


def probe_user_paths(session, user_id: int, findings: list):
    """Try user-ID-based REST paths that tidalapi might expose."""
    print("\n=== User-ID-based REST paths ===")
    paths = [
        (f"users/{user_id}/recent/artists",   {}),
        (f"users/{user_id}/recent/tracks",    {}),
        (f"users/{user_id}/mixes/history",    {}),
        ("v2/my-collection/mixes",            {"limit": 50}),
        (f"users/{user_id}/library/tracks",   {"limit": 20}),
    ]
    for path, params in paths:
        status, body, err = raw_get(session, path, params)
        if status == 200 and isinstance(body, dict):
            items = body.get("items", body.get("tracks", body.get("data", [])))
            print(f"  {path}: 200  items={len(items) if isinstance(items, list) else '?'}")
            if isinstance(items, list) and items:
                first = items[0]
                ts = first.get("playedAt") or first.get("played_at") or first.get("dateAdded")
                track = first.get("track", first) if isinstance(first.get("track"), dict) else first
                title = track.get("title", track.get("name", ""))
                print(f"    sample: {title!r}  ts={ts}")
                findings.append({
                    "label": path,
                    "status": 200,
                    "has_tracks": True,
                    "track_count": len(items),
                    "has_timestamps": bool(ts),
                })
        else:
            print(f"  {path}: status={status}  err={str(err)[:60]}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Tidal history API spike — tries multiple endpoints and reports findings."
    )
    parser.add_argument(
        "--token-file",
        type=Path,
        default=DEFAULT_TOKEN_FILE,
        help=f"Path to store/load OAuth session tokens (default: {DEFAULT_TOKEN_FILE})",
    )
    parser.add_argument(
        "--reauth",
        action="store_true",
        help="Force re-authentication even if a saved session exists",
    )
    parser.add_argument(
        "--findings-file",
        type=Path,
        default=FINDINGS_FILE,
        help=f"Path to write JSON findings (default: {FINDINGS_FILE})",
    )
    args = parser.parse_args()

    print("=" * 60)
    print("Tidal History Spike")
    print("=" * 60)

    print("\n[1] Authenticating with Tidal…")
    session = get_session(args.token_file, force_reauth=args.reauth)

    user_id = session.user.id if hasattr(session.user, "id") else None
    print(f"\n[2] Logged in. User ID: {user_id}")

    findings = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "tidalapi_version": getattr(tidalapi, "__version__", "unknown"),
        "user_id": user_id,
        "probes": [],
    }

    # --- Step 1: pages/home → find history mix IDs ---
    home_mix_ids = probe_pages_home(session, user_id, findings["probes"])

    # --- Step 2: tidalapi high-level mix list ---
    lib_mix_ids = probe_tidalapi_mixes(session, findings["probes"])

    # --- Step 3: probe any history mixes found ---
    all_history_ids = list(dict.fromkeys(home_mix_ids + lib_mix_ids))  # dedup preserving order
    if all_history_ids:
        print(f"\n[3] Fetching {len(all_history_ids)} history mix(es)…")
        for mid in all_history_ids[:3]:
            probe_mix(session, mid, f"history_mix:{mid[:8]}", findings["probes"])
    else:
        print("\n[3] No history mix IDs found — trying user-ID REST paths…")
        probe_user_paths(session, user_id, findings["probes"])

    # --- Summary ---
    print("\n" + "=" * 60)
    print("SUMMARY")
    print("=" * 60)
    successful = [p for p in findings["probes"] if p.get("has_tracks")]
    timestamped = [p for p in successful if p.get("has_timestamps")]

    if not successful:
        print("RESULT: No track data returned by any endpoint.")
        print("        Presence-only matching will be used (tracks in Tidal history,")
        print("        absent from Last.fm for the period).")
        findings["verdict"] = "no_history_available"
    elif not timestamped:
        print(f"RESULT: {len(successful)} endpoint(s) returned tracks WITHOUT per-play timestamps.")
        for p in successful:
            print(f"  - {p['label']}: {p.get('track_count', 0)} tracks")
        findings["verdict"] = "presence_only"
        findings["recommended_endpoint"] = successful[0]["label"]
    else:
        print(f"RESULT: {len(timestamped)} endpoint(s) returned tracks WITH timestamps!")
        for p in timestamped:
            print(f"  - {p['label']}: {p.get('track_count', 0)} tracks  ** HAS TIMESTAMPS **")
        findings["verdict"] = "timestamps_available"
        findings["recommended_endpoint"] = timestamped[0]["label"]

    args.findings_file.write_text(json.dumps(findings, indent=2, default=str))
    print(f"\nFindings written to {args.findings_file}")
    print("Full home page dump at docs/tidal_home_raw.json (if home returned 200).")


if __name__ == "__main__":
    main()
