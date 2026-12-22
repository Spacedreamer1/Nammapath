# ISRI Live Map Dashboard — Bengaluru

Indian Smart Road Intelligence (ISRI) & "Track Trains, Not Gates" prototype for Bengaluru corridors (Kengeri, Gnana Bharathi, Nayandahalli, Majestic, Cantonment, Baiyappanahalli, KR Puram).

## Quick Start
    pip install fastapi uvicorn pydantic
    python test_tracker_core.py && python test_live.py && python test_uturn.py && python test_alerts.py   # 59 tests, offline
    run.bat                                                                                               # or: python -m uvicorn api:app --port 8001 --reload

Open `http://127.0.0.1:8001/` in your browser (served directly by FastAPI, or open `dashboard.html` directly from disk).

## Files
| file | job |
|---|---|
| `tracker_core.py` | IST clock, OSM track geometry, closures, T−5 pings, merged member-ID lookup, dead-reckoning |
| `train_tracker.py` | FastAPI router: `/stations`, `/track`, `/train/*`, `/trains/live`, `/crossings/pending-pings`, `/live/fix`, `/live-feed/*`, `/sim/*` |
| `live_provider.py` | RailRadar client, persistent quota guard, thread-safe background feeder, looping offline mock |
| `isri_mvp.py` | IST predictive crossing router + 5-jolt pothole & speed-bump consensus state machine + atomic `PotholeStore` (`pothole_state.json`) |
| `uturn_engine.py` | Per-gap hourly dwell EMA learning, 5-skip barricade detection, ranking, atomic persistence (`uturn_state.json`) |
| `uturn_api.py` | FastAPI router for `/uturn/*` |
| `alerts_engine.py` | Monsoon flood hazard alerts & emergency vehicle green corridors (Bengaluru presets + manual CRUD + route evaluation, `alerts_state.json`) |
| `api.py` | Main FastAPI gateway serving `dashboard.html`, `/health`, `/crossings/osm?merge=true|false`, `/pothole/*`, `/flood/*`, `/emergency/*`, `/route/evaluate` |
| `dashboard.html` | Responsive Leaflet HUD with 6 layer toggles, 115 merged ↔ 273 raw switch, inline modals, zero `Math.random()` fallbacks |
| `rail_network.py` | Full Bengaluru OSM rail graph from `rail_raw_v2.json` |
| `build_track.py` | OSM → `stations.json` (snapped stations + curved waypoints + spur trimming) |
| `build_crossings.py` | Enriches `unknown` barrier tags in `crossings.json` from OSM |
| `test_tracker_core.py`, `test_live.py`, `test_uturn.py`, `test_alerts.py` | 59 offline unit tests (17 + 17 + 17 + 8) |

## Key Features & Endpoints
- **Crossings:** `GET /crossings/osm?merge=true` (115 physical gates) or `merge=false` (273 raw OSM nodes). `GET /crossing/check` matches both merged gate IDs and raw member node IDs.
- **Live Trains:** `ISRI_LIVE=mock` (offline demo, looping `MOCK1`–`MOCK3`) or `ISRI_LIVE=railradar` with `RAILRADAR_API_KEY`. `POST /live/fix` supports `ahead`, `next_lat`/`next_lon`, and station names for full OSM rail network routing.
- **Potholes & Speed Bumps (5-Jolt Consensus):** `GET /pothole/cells`, `POST /pothole/event`, `POST /pothole/sim/{cell_id}?kind=confirm|likely_fixed|archive|yes_fixed|crawl_ignored`, `DELETE /pothole/cells/{cell_id}`, `DELETE /pothole/cells`.
- **U-Turn Gaps:** `GET/POST/DELETE /uturn/gaps`, `POST /uturn/event`, `GET /uturn/penalty/{gap_id}`, `POST /uturn/rank`, `POST /uturn/sim/{gap_id}?kind=rush|barricade|reopen`.
- **Monsoon Floods:** `GET/POST/DELETE /flood/zones`, `POST /flood/report/{zone_id}`, `POST /flood/reset-presets`.
- **Emergency Corridors:** `GET/POST/DELETE /emergency/corridors`, `POST /emergency/corridors/{id}/status`, `POST /emergency/reset-presets`.
- **Unified Route Check:** `POST /route/evaluate` checks a polyline against closed crossings, active potholes/speed bumps, congested/barricaded U-turns, monsoon flood hazards, and active emergency corridors.
