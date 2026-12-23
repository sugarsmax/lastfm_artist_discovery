# Tidal History API Spike

**Purpose:** Determine which Tidal endpoint reliably exposes your recently played
tracks (including car plays), and whether per-play timestamps are available.

## How to run

```bash
# 1. Install tidalapi (one-time)
pip install tidalapi

# 2. Run the spike
python scripts/spike_tidal_history.py

# It will open a Tidal OAuth URL in your terminal.
# Log in with your Tidal account in a browser.
# Tokens are saved to .tidal_session.json (gitignored).

# 3. Re-run without re-authing (tokens reused)
python scripts/spike_tidal_history.py

# 4. Force re-auth
python scripts/spike_tidal_history.py --reauth
```

## Pass criteria

- A known car listen from the last 48h appears in the script's output.
- Metadata available: `artist`, `track`, `album` (and ideally `played_at`).

## Fail criteria

- Car plays do not appear in any probed endpoint.
- Only timestamp-free, unordered lists are available.

If the spike **fails**, the main script (`sync_tidal_scrobbles.py`) switches to
**presence-only** mode: one backfill per track found in Tidal history that has
zero Last.fm scrobbles in the lookback window.

---

## Findings

> **Update this section after running the spike.**

| Field | Value |
|---|---|
| Date run | _TODO_ |
| tidalapi version | _TODO_ |
| Verdict | `no_history_available` / `presence_only` / `timestamps_available` |
| Recommended endpoint | _TODO_ |

### Endpoints that returned data

| Endpoint | Tracks | Timestamps? | Notes |
|---|---|---|---|
| _TODO_ | | | |

### Sample track payload

```json
// paste a sample from docs/tidal_history_spike_findings.json
```

### Decision: timestamp mode

Based on the verdict, `sync_tidal_scrobbles.py` will operate in:

- [ ] **Exact multiset mode** — per-play timestamps available; full count matching
- [ ] **Presence mode** — no timestamps; backfill 1 play per unscrobbled track

---

## Chosen endpoint for `sync_tidal_scrobbles.py`

| Config key | Value |
|---|---|
| Tidal endpoint | _TODO_ |
| `TIDAL_HISTORY_DAYS` env var | 7 (default) or appropriate window |
| Timestamp fallback | Assign synthetic timestamps spread over last 24h |
