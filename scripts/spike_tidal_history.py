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
    pip install tidalapi
    (tidalapi is not in requirements.txt until Phase 0 passes)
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
    print("Install it with:  pip install tidalapi")
    print("(It is not yet in requirements.txt; this spike proves it works first.)")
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
# Probe helpers
# ---------------------------------------------------------------------------

def _safe_request(session: "tidalapi.Session", method: str, path: str, **kwargs):
    """Wrapper around session.request; returns (status_code, body_or_error)."""
    try:
        resp = session.request.request(method, path, **kwargs)
        try:
            return resp.status_code, resp.json()
        except Exception:
            return resp.status_code, resp.text
    except Exception as exc:
        return None, str(exc)


def probe_endpoint(label: str, session: "tidalapi.Session", method: str, path: str, **kwargs):
    """Try a raw API path and return a findings dict."""
    print(f"\n--- Probe: {label} ---")
    status, body = _safe_request(session, method, path, **kwargs)
    print(f"  Status: {status}")

    finding = {
        "label": label,
        "path": path,
        "status": status,
        "has_tracks": False,
        "track_count": 0,
        "has_timestamps": False,
        "sample": None,
        "error": None,
    }

    if status is None or (isinstance(status, int) and status >= 400):
        error_msg = body if isinstance(body, str) else json.dumps(body)[:200]
        print(f"  Error/fail: {error_msg[:200]}")
        finding["error"] = error_msg[:200]
        return finding

    # Try to extract tracks
    if isinstance(body, dict):
        items = (
            body.get("items")
            or body.get("tracks")
            or body.get("activities")
            or body.get("entries")
            or []
        )
        if items and isinstance(items, list):
            finding["has_tracks"] = True
            finding["track_count"] = len(items)
            first = items[0] if items else {}
            finding["sample"] = json.dumps(first, default=str)[:500]

            # Detect timestamp fields
            ts_keys = {"playedAt", "played_at", "occurredAt", "occurred_at",
                       "timestamp", "dateAdded", "date", "time"}
            flat_keys = set(first.keys()) if isinstance(first, dict) else set()
            # Look inside nested track objects too
            if "track" in first and isinstance(first["track"], dict):
                flat_keys |= set(first["track"].keys())
            ts_found = ts_keys & flat_keys
            finding["has_timestamps"] = bool(ts_found)
            if ts_found:
                print(f"  ** Timestamp field(s) found: {ts_found} **")

            print(f"  Items: {len(items)}")
            if finding["has_timestamps"]:
                print(f"  First item (truncated): {finding['sample'][:300]}")
        else:
            keys = list(body.keys())[:10] if isinstance(body, dict) else "N/A"
            print(f"  Response keys: {keys}")
            finding["sample"] = json.dumps(keys)
    elif isinstance(body, list):
        finding["has_tracks"] = True
        finding["track_count"] = len(body)
        finding["sample"] = json.dumps(body[0], default=str)[:500] if body else "[]"
        print(f"  Items (list): {len(body)}")
    else:
        print(f"  Unexpected body type: {type(body)}")

    return finding


def probe_mix_types(session: "tidalapi.Session") -> list[dict]:
    """Try to find history mix IDs and fetch their contents."""
    print("\n=== Mix-based History Probes ===")
    findings = []

    # 1. Get homepage sections — where Tidal embeds the HISTORY_MIXES module
    status, home = _safe_request(session, "GET", "pages/home", params={"deviceType": "BROWSER"})
    print(f"  pages/home status: {status}")
    history_mix_ids = []
    if isinstance(home, dict):
        for section in home.get("rows", []) + home.get("sections", []) + home.get("categories", []):
            sec_type = section.get("type", "") or section.get("moduleType", "")
            if "HISTORY" in sec_type.upper() or "RECENT" in sec_type.upper():
                print(f"  Found history section: {sec_type}")
                for item in section.get("items", []):
                    if isinstance(item, dict) and item.get("id"):
                        history_mix_ids.append(item["id"])

    # 2. User home page (sometimes different structure)
    status2, user_home = _safe_request(session, "GET", "user/home/sections")
    print(f"  user/home/sections status: {status2}")
    if isinstance(user_home, dict):
        for section in user_home.get("sections", user_home.get("items", [])):
            sec_type = section.get("type", "") or section.get("moduleType", "")
            if "HISTORY" in sec_type.upper() or "RECENT" in sec_type.upper():
                print(f"  Found in user/home: {sec_type}")

    # 3. Try user/mixes/history directly
    f = probe_endpoint("user/mixes/history", session, "GET", "user/mixes/history")
    findings.append(f)

    # 4. If we found mix IDs in home, probe them
    for mix_id in history_mix_ids[:2]:
        f = probe_endpoint(
            f"mix/{mix_id}",
            session,
            "GET",
            "pages/mix",
            params={"mixId": mix_id, "deviceType": "BROWSER"},
        )
        findings.append(f)

    # 5. Try tidalapi's high-level Mix interface for known history mix types
    history_mix_type_values = [
        "HISTORY_ALLTIME_MIX",
        "HISTORY_MONTHLY_MIX",
        "HISTORY_YEARLY_MIX",
    ]
    # Try to get a list of all mixes to find one of these types
    status3, mixes_data = _safe_request(
        session,
        "GET",
        "v2/my-collection/mixes",
        params={"limit": 50, "deviceType": "BROWSER"},
    )
    print(f"\n  v2/my-collection/mixes status: {status3}")
    if isinstance(mixes_data, dict):
        mix_items = mixes_data.get("data", mixes_data.get("items", []))
        history_mixes = [
            m for m in (mix_items or [])
            if isinstance(m, dict)
            and m.get("mixType", m.get("type", "")) in history_mix_type_values
        ]
        print(f"  Found {len(history_mixes)} history mixes in v2/my-collection/mixes")
        for hm in history_mixes[:2]:
            mix_id = hm.get("id")
            mix_type = hm.get("mixType", hm.get("type"))
            if mix_id:
                f = probe_endpoint(
                    f"mix:{mix_type}:{mix_id}",
                    session,
                    "GET",
                    "pages/mix",
                    params={"mixId": mix_id, "deviceType": "BROWSER"},
                )
                findings.append(f)

    # 6. Try tidalapi Session.mixes() via raw API if above didn't work
    # (Some versions expose GET v2/mixes or similar)
    for path, params in [
        ("v2/mixes", {"limit": 50, "deviceType": "BROWSER"}),
        ("v2/my-collection/mixes/history", {}),
        ("mixes/history", {}),
    ]:
        f = probe_endpoint(path, session, "GET", path, params=params)
        findings.append(f)

    return findings


def probe_recent_endpoints(session: "tidalapi.Session") -> list[dict]:
    """Probe REST endpoints that might expose recently played tracks."""
    print("\n=== Recent/Feed Endpoint Probes ===")
    probes = [
        ("user/recent/artists", "GET", "user/recent/artists", {}),
        ("user/tracks", "GET", "user/tracks", {"limit": 20}),
        ("v2/feed/activities", "GET", "v2/feed/activities", {}),
        ("user/home/sections:HISTORY", "GET", "user/home/sections", {}),
        (
            "v2/my-history",
            "GET",
            "v2/my-history",
            {"limit": 50, "deviceType": "BROWSER"},
        ),
        ("user/module/HISTORY_MIXES", "GET", "user/module/HISTORY_MIXES", {}),
        (
            "v2/recently-played",
            "GET",
            "v2/recently-played",
            {"limit": 50},
        ),
    ]
    return [
        probe_endpoint(label, session, method, path, params=params)
        for label, method, path, params in probes
    ]


def probe_tidalapi_library(session: "tidalapi.Session") -> dict:
    """Use tidalapi's high-level objects to get history mixes."""
    print("\n=== tidalapi Library Probes ===")
    result = {
        "label": "tidalapi_high_level",
        "has_tracks": False,
        "track_count": 0,
        "has_timestamps": False,
        "tracks": [],
        "error": None,
    }

    try:
        # tidalapi's session.mix(...) requires knowing the mix_id.
        # Try fetching the user's mixes and filtering by type.
        user = session.user
        print(f"  User ID: {user.id if hasattr(user, 'id') else 'unknown'}")

        # Attempt to list all mixes via the high-level API
        all_mixes = []
        if hasattr(session, "mixes"):
            all_mixes = session.mixes()
        elif hasattr(user, "mixes"):
            all_mixes = user.mixes()
        print(f"  session.mixes() / user.mixes() returned {len(all_mixes)} mixes")

        history_types = {
            tidalapi.mix.MixType.history_alltime,
            tidalapi.mix.MixType.history_monthly,
            tidalapi.mix.MixType.history_yearly,
        }
        for m in all_mixes:
            mt = getattr(m, "mix_type", None)
            if mt in history_types:
                print(f"  Found history mix: {m.id} type={mt}")
                try:
                    items = m.items()
                    result["has_tracks"] = True
                    result["track_count"] += len(items)
                    for t in items[:3]:
                        artist = t.artist.name if hasattr(t, "artist") else "?"
                        track_name = t.name if hasattr(t, "name") else "?"
                        album = t.album.name if hasattr(t, "album") and t.album else ""
                        tidal_id = t.id if hasattr(t, "id") else ""
                        # Check for timestamp
                        played_at = getattr(t, "played_at", None) or getattr(t, "date_added", None)
                        if played_at:
                            result["has_timestamps"] = True
                        result["tracks"].append({
                            "artist": artist,
                            "track": track_name,
                            "album": album,
                            "tidal_id": str(tidal_id),
                            "played_at": str(played_at) if played_at else None,
                        })
                        print(f"    Track: {artist} – {track_name}  (played_at={played_at})")
                except Exception as exc:
                    print(f"  Failed to fetch items for mix {m.id}: {exc}")

    except Exception as exc:
        import traceback
        result["error"] = str(exc)
        print(f"  tidalapi high-level probe error: {exc}")
        traceback.print_exc()

    return result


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

    print(f"\n[2] Logged in. User: {getattr(getattr(session, 'user', None), 'id', '?')}")

    # Run all probes
    findings = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "tidalapi_version": getattr(tidalapi, "__version__", "unknown"),
        "probes": [],
    }

    findings["probes"] += probe_mix_types(session)
    findings["probes"] += probe_recent_endpoints(session)
    high_level = probe_tidalapi_library(session)
    findings["probes"].append(high_level)

    # Summarise
    print("\n" + "=" * 60)
    print("SUMMARY")
    print("=" * 60)
    successful = [p for p in findings["probes"] if p.get("has_tracks")]
    timestamped = [p for p in successful if p.get("has_timestamps")]

    if not successful:
        print("RESULT: No endpoint returned tracks. Tidal history is not accessible.")
        print("        The main script will need to use a fallback strategy.")
        findings["verdict"] = "no_history_available"
    elif not timestamped:
        print(f"RESULT: {len(successful)} endpoint(s) returned tracks WITHOUT per-play timestamps.")
        for p in successful:
            print(f"  - {p['label']}: {p['track_count']} tracks")
        print("  Matching will be presence-only (1 backfill per missing track).")
        findings["verdict"] = "presence_only"
        findings["recommended_endpoint"] = successful[0]["label"]
    else:
        print(f"RESULT: {len(timestamped)} endpoint(s) returned tracks WITH timestamps!")
        for p in timestamped:
            print(f"  - {p['label']}: {p['track_count']} tracks  ** HAS TIMESTAMPS **")
        findings["verdict"] = "timestamps_available"
        findings["recommended_endpoint"] = timestamped[0]["label"]

    # Save findings
    args.findings_file.write_text(json.dumps(findings, indent=2, default=str))
    print(f"\nFindings written to {args.findings_file}")
    print("Review docs/tidal_history_spike.md and update with actual results.")


if __name__ == "__main__":
    main()
