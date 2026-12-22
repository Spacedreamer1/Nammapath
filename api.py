from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple
import csv
import glob
import hashlib
import io
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from alerts_engine import (
    AlertsEngine,
    FloodSeverity,
    IMPASSABLE_DETOUR_PENALTY_MINS,
    dist_m,
    point_to_polyline_m,
)
from isri_mvp import CrossingRouter, IST, PotholeCell, PotholeState, PotholeStore, TrainTelemetry
from tracker_core import HERE, cluster_crossings, in_bbox

def _load_local_dotenv_fallback() -> None:
    if os.environ.get("ISRI_MODE", "").strip().lower() == "mock":
        return
    for env_path in (os.path.join(HERE, ".env"), os.path.join(os.path.dirname(HERE), ".env")):
        if not os.path.exists(env_path):
            continue
        try:
            with open(env_path, "r", encoding="utf-8") as fh:
                for raw_line in fh:
                    line = raw_line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip('"').strip("'")
                    if k and v and not os.environ.get(k):
                        os.environ[k] = v
        except Exception:
            pass

_load_local_dotenv_fallback()

app = FastAPI(title="ISRI MVP API")
from train_tracker import router as train_router, tracker as live_tracker
app.include_router(train_router)
from uturn_api import router as uturn_router, engine as uturn_engine
app.include_router(uturn_router)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ==============================================================================
# PERSISTED STORES & EXTENSION STATE
# ==============================================================================

HAZARDS_JSON_PATH = (
    os.environ.get("ISRI_HAZARDS_STATE")
    or os.environ.get("ISRI_POTHOLE_STATE")
    or os.path.join(HERE, "hazards.json")
)
LEGACY_POTHOLE_PATH = os.path.join(HERE, "pothole_state.json")
if not os.path.exists(HAZARDS_JSON_PATH) and os.path.exists(LEGACY_POTHOLE_PATH):
    try:
        with open(LEGACY_POTHOLE_PATH, "r", encoding="utf-8") as _src:
            _legacy_haz = json.load(_src)
        with open(HAZARDS_JSON_PATH, "w", encoding="utf-8") as _dst:
            json.dump(_legacy_haz, _dst, indent=1)
    except (OSError, ValueError):
        pass

pothole_store = PotholeStore(HAZARDS_JSON_PATH)
alerts_engine = AlertsEngine(
    os.environ.get("ISRI_ALERTS_STATE") or os.path.join(HERE, "alerts_state.json")
)
cached_osm_crossings = None

STATE_STORE_PATH = (
    os.environ.get("ISRI_STATE_STORE")
    or os.environ.get("ISRI_EXT_STATE")
    or os.path.join(HERE, "state_store.json")
)
EXT_STATE_PATH = STATE_STORE_PATH
LEGACY_EXT_STATE_PATH = os.path.join(HERE, "isri_ext_state.json")
PEAK_WINDOWS_PATH = os.path.join(HERE, "peak_windows.json")
PARKING_BAYS_PATH = os.path.join(HERE, "parking_bays.json")

_ext_lock = threading.RLock()
_SALT_DAILY = "isri-daily-v2"

# Rainfall escalation levels for B.3 Monsoon Flood & Underpass Routing
RAINFALL_LEVELS = ("dry", "light", "heavy", "cloudburst")
UNDERPASS_META: Dict[str, dict] = {
    "FL001": {"tunnel": True, "elevation_risk": "high", "label": "Kengeri Underpass"},
    "FL002": {"tunnel": True, "elevation_risk": "high", "label": "Nayandahalli Underpass"},
    "FL003": {"tunnel": False, "elevation_risk": "high", "label": "Silk Board Basin"},
    "FL004": {"tunnel": False, "elevation_risk": "medium", "label": "Bellandur ORR Dip"},
    "FL005": {"tunnel": True, "elevation_risk": "high", "label": "Hebbal Underpass"},
    "FL006": {"tunnel": False, "elevation_risk": "medium", "label": "KR Puram Approach"},
    "FL007": {"tunnel": False, "elevation_risk": "low", "label": "Shantinagar Double Rd"},
    "FL008": {"tunnel": True, "elevation_risk": "high", "label": "KR Circle Underpass"},
}

TRUST_TIERS = {
    "tier_1": "Tier 1 (Verified Token)",
    "tier_2": "Tier 2 (Siren Audio)",
    "tier_3": "Tier 3 (2-Driver Consensus)",
}

# A.4 Toggleable Bengaluru inner-street "Narrow Lane" dataset
NARROW_LANES: List[dict] = [
    {
        "id": "NL001",
        "name": "Kengeri Market Cross Galli",
        "width_m": 3.1,
        "highway": "service",
        "polyline": [[12.9088, 77.4828], [12.9110, 77.4852], [12.9136, 77.4882]],
    },
    {
        "id": "NL002",
        "name": "RR Nagar 5th Cross Shortcut",
        "width_m": 3.3,
        "highway": "residential",
        "polyline": [[12.9272, 77.5150], [12.9310, 77.5180], [12.9348, 77.5208]],
    },
    {
        "id": "NL003",
        "name": "Byatarayanapura Inner Lane",
        "width_m": 3.0,
        "highway": "living_street",
        "polyline": [[12.9482, 77.5365], [12.9508, 77.5398], [12.9532, 77.5425]],
    },
    {
        "id": "NL004",
        "name": "Vijayanagar 9th Cross Micro-Link",
        "width_m": 3.2,
        "highway": "residential",
        "polyline": [[12.9685, 77.5318], [12.9718, 77.5354], [12.9746, 77.5382]],
    },
    {
        "id": "NL005",
        "name": "Chickpet / KR Market Service Lane",
        "width_m": 2.9,
        "highway": "service",
        "polyline": [[12.9648, 77.5732], [12.9682, 77.5738], [12.9720, 77.5730]],
    },
    {
        "id": "NL006",
        "name": "Bapuji Nagar Tank Bund Lane",
        "width_m": 3.2,
        "highway": "residential",
        "polyline": [[12.9562, 77.5468], [12.9590, 77.5515], [12.9615, 77.5552]],
    },
]

_DEFAULT_EXT_STATE = {
    "rainfall_level": "dry",
    "goods_sim": {
        "active": False,
        "train_id": "G-4012",
        "train_name": "Unscheduled Goods Train",
        "speed_kmh": 22.0,
        "crossing_id": None,
        "crossing_name": "LC 9 / Mysore Rd Crossing",
        "lat": 12.9314985,
        "lon": 77.5063591,
        "buffer_mins": 14.0,
    },
    "reactivated_cells": {},       # cell_id -> iso ts
    "cell_z_peaks": {},            # cell_id -> last z_peak
    "uturn_skip_overrides": {},    # gap_id -> {skips: {tok: iso}, recovery: {tok: iso}, barr: bool}
    "flood_uturn_clusters": {},    # zone_id -> {tok: iso}
    "flood_auto_impassable": {},   # zone_id -> iso ts
    "flood_meta": {},              # zone_id -> {tunnel: bool, elevation_risk: str}
    "parking_bays": [],            # live persisted parking bay occupancy records
    "favorite_corridors": [],      # saved Bengaluru A->B commute corridors
    "corridor_trust": {
        "EM001": "tier_1",
        "EM002": "tier_2",
        "EM003": "tier_3",
    },
}

EXPOSED_FLYOVERS_2W: List[dict] = [
    {"id": "FLY_MYS_SIRSI", "name": "Mysore Rd–Sirsi Circle Flyover", "lat": 12.9592, "lon": 77.5625, "radius_m": 150.0},
    {"id": "FLY_NAYANDAHALLI", "name": "Nayandahalli Ring Rd Flyover", "lat": 12.9428, "lon": 77.5238, "radius_m": 140.0},
    {"id": "FLY_KENGERI_SAT", "name": "Kengeri Satellite Town Flyover", "lat": 12.9098, "lon": 77.4848, "radius_m": 135.0},
    {"id": "FLY_HEBBAL", "name": "Hebbal Elevated Flyover", "lat": 13.0358, "lon": 77.5970, "radius_m": 160.0},
]

METRO_PURPLE_STATIONS: List[dict] = [
    {"id": "M_KGI", "name": "Kengeri Metro", "lat": 12.9081, "lng": 77.4826, "bay_id": "PK001", "line_idx": 0},
    {"id": "M_PAT", "name": "Pattanagere Metro", "lat": 12.9242, "lng": 77.4985, "bay_id": None, "line_idx": 2},
    {"id": "M_GB", "name": "Gnana Bharathi Metro", "lat": 12.9355, "lng": 77.5092, "bay_id": "PK003", "line_idx": 3},
    {"id": "M_RRN", "name": "RR Nagar Metro", "lat": 12.9369, "lng": 77.5198, "bay_id": "PK004", "line_idx": 4},
    {"id": "M_NAY", "name": "Nayandahalli Metro", "lat": 12.9421, "lng": 77.5248, "bay_id": "PK006", "line_idx": 5},
    {"id": "M_MYS", "name": "Mysore Road Metro", "lat": 12.9468, "lng": 77.5301, "bay_id": "PK007", "line_idx": 6},
    {"id": "M_VIJ", "name": "Vijayanagar Metro", "lat": 12.9710, "lng": 77.5372, "bay_id": "PK014", "line_idx": 9},
    {"id": "M_MAG", "name": "Magadi Road Metro", "lat": 12.9756, "lng": 77.5554, "bay_id": None, "line_idx": 11},
    {"id": "M_MAJ", "name": "Majestic Metro", "lat": 12.9768, "lng": 77.5718, "bay_id": "PK008", "line_idx": 12},
]

_DEFAULT_FAVORITE_CORRIDORS: List[dict] = [
    {
        "id": "cor_kgi_maj",
        "name": "Kengeri ↔ Majestic",
        "origin_name": "Kengeri Metro",
        "origin_lat": 12.9083,
        "origin_lon": 77.4828,
        "dest_name": "Majestic KBS",
        "dest_lat": 12.9768,
        "dest_lon": 77.5718,
        "default_mode": "car",
        "preset": True,
    },
    {
        "id": "cor_gb_mys",
        "name": "Gnana Bharathi ↔ Mysore Road",
        "origin_name": "Gnana Bharathi Campus",
        "origin_lat": 12.9355,
        "origin_lon": 77.5092,
        "dest_name": "Mysore Rd Market",
        "dest_lat": 12.9532,
        "dest_lon": 77.5356,
        "default_mode": "2w",
        "preset": True,
    },
    {
        "id": "cor_rrn_vij",
        "name": "RR Nagar ↔ Vijayanagar Metro",
        "origin_name": "RR Nagar Arch",
        "origin_lat": 12.9228,
        "origin_lon": 77.5162,
        "dest_name": "Vijayanagar Metro",
        "dest_lat": 12.9710,
        "dest_lon": 77.5372,
        "default_mode": "2w",
        "preset": True,
    },
]


def _atomic_write_json(path: str, payload: object) -> None:
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp, path)
    except OSError:
        pass


def _load_ext_state() -> dict:
    with _ext_lock:
        src_path = STATE_STORE_PATH if os.path.exists(STATE_STORE_PATH) else (
            LEGACY_EXT_STATE_PATH if os.path.exists(LEGACY_EXT_STATE_PATH) else None
        )
        if src_path:
            try:
                with open(src_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                merged = json.loads(json.dumps(_DEFAULT_EXT_STATE))
                if isinstance(loaded, dict):
                    for k, v in loaded.items():
                        if isinstance(v, dict) and isinstance(merged.get(k), dict):
                            merged[k].update(v)
                        else:
                            merged[k] = v
                if src_path != STATE_STORE_PATH:
                    _atomic_write_json(STATE_STORE_PATH, merged)
                return merged
            except (OSError, ValueError):
                pass
        fresh = json.loads(json.dumps(_DEFAULT_EXT_STATE))
        _atomic_write_json(STATE_STORE_PATH, fresh)
        return fresh


ext_state: dict = _load_ext_state()
for _zid, _fmeta in (ext_state.get("flood_meta") or {}).items():
    if isinstance(_fmeta, dict):
        UNDERPASS_META[_zid] = _fmeta


def _save_ext_state() -> None:
    with _ext_lock:
        _atomic_write_json(STATE_STORE_PATH, ext_state)


def _daily_token(raw_device_id: str, now: Optional[datetime] = None) -> str:
    cur = (now or datetime.now(IST)).astimezone(IST)
    day = cur.strftime("%Y-%m-%d")
    return hashlib.sha256(f"{raw_device_id}:{day}:{_SALT_DAILY}".encode()).hexdigest()[:16]


def _parse_clock_override(clock_override: Optional[str], now: Optional[datetime] = None) -> datetime:
    cur = (now or datetime.now(IST)).astimezone(IST)
    if not clock_override:
        return cur
    s = clock_override.strip()
    if ":" in s and len(s) <= 5:
        try:
            hh, mm = s.split(":", 1)
            return cur.replace(hour=max(0, min(23, int(hh))), minute=max(0, min(59, int(mm))), second=0, microsecond=0)
        except ValueError:
            return cur
    return cur


def _is_night_for_mode(mode: str, cur_ist: datetime) -> bool:
    m = (mode or "auto").strip().lower()
    if m == "night":
        return True
    if m == "day":
        return False
    return cur_ist.hour >= 20 or cur_ist.hour < 6


def _is_peak_hour_ist(cur_ist: datetime) -> bool:
    return (8 <= cur_ist.hour < 11) or (17 <= cur_ist.hour < 21)


def _bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    kx = math.cos(math.radians((lat1 + lat2) / 2.0))
    dy = lat2 - lat1
    dx = (lon2 - lon1) * kx
    return (math.degrees(math.atan2(dx, dy)) + 360.0) % 360.0


def _angle_diff_deg(a: float, b: float) -> float:
    d = abs(a - b) % 360.0
    return min(d, 360.0 - d)


def _offset_latlon(lat: float, lon: float, dx_m: float, dy_m: float) -> Tuple[float, float]:
    kx = 111320.0 * math.cos(math.radians(lat))
    return (lat + dy_m / 110574.0, lon + dx_m / max(1.0, kx))


def _ensure_krcircle_underpass() -> None:
    """Seed KR Circle Underpass (high flood risk) if not present yet."""
    if "FL008" not in alerts_engine.floods:
        from alerts_engine import FloodZone
        alerts_engine.floods["FL008"] = FloodZone(
            zone_id="FL008",
            name="KR Circle Underpass",
            lat=12.9762,
            lon=77.5866,
            radius_m=170.0,
            depth_cm=8.0,
            severity=FloodSeverity.WATCH.value,
            updated_at=datetime.now(IST).isoformat(),
            preset=True,
        )
        alerts_engine._flood_seq = max(alerts_engine._flood_seq, 8)
        alerts_engine.save()


_ensure_krcircle_underpass()

# ==============================================================================
# SEEDED DATA LOADERS: A.3 PEAK WINDOWS & C.1 PARKING BAYS
# ==============================================================================

_DEFAULT_PEAK_WINDOWS = [
    {
        "id": "PW001", "name": "Gnana Bharathi Campus Gate (BU)", "category": "school",
        "lat": 12.9445, "lng": 77.5018, "radius_m": 280,
        "windows": [
            {"days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"], "start_ist": "08:00", "end_ist": "10:15", "slowdown_factor": 1.35, "extra_mins": 4.0},
            {"days": ["Mon", "Tue", "Wed", "Thu", "Fri"], "start_ist": "16:30", "end_ist": "18:15", "slowdown_factor": 1.3, "extra_mins": 3.5},
        ],
    },
    {
        "id": "PW002", "name": "National Public School, Kengeri", "category": "school",
        "lat": 12.9132, "lng": 77.4848, "radius_m": 240,
        "windows": [
            {"days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"], "start_ist": "07:45", "end_ist": "09:15", "slowdown_factor": 1.4, "extra_mins": 4.0},
        ],
    },
    {
        "id": "PW003", "name": "Kengeri Vegetable & Flower Market", "category": "market",
        "lat": 12.9094, "lng": 77.4832, "radius_m": 260,
        "windows": [
            {"days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"], "start_ist": "06:30", "end_ist": "10:30", "slowdown_factor": 1.45, "extra_mins": 4.5},
            {"days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"], "start_ist": "17:00", "end_ist": "20:30", "slowdown_factor": 1.5, "extra_mins": 5.0},
        ],
    },
    {
        "id": "PW004", "name": "Rajarajeshwari Temple Arch (RR Nagar)", "category": "temple",
        "lat": 12.9265, "lng": 77.5192, "radius_m": 260,
        "windows": [
            {"days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"], "start_ist": "07:00", "end_ist": "10:00", "slowdown_factor": 1.3, "extra_mins": 3.0},
            {"days": ["Tue", "Fri", "Sat", "Sun"], "start_ist": "17:30", "end_ist": "21:00", "slowdown_factor": 1.45, "extra_mins": 4.5},
        ],
    },
    {
        "id": "PW005", "name": "Gali Anjaneya Temple (Mysore Rd)", "category": "temple",
        "lat": 12.9522, "lng": 77.5425, "radius_m": 250,
        "windows": [
            {"days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"], "start_ist": "07:30", "end_ist": "10:30", "slowdown_factor": 1.35, "extra_mins": 3.5},
            {"days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"], "start_ist": "17:30", "end_ist": "20:45", "slowdown_factor": 1.4, "extra_mins": 4.0},
        ],
    },
    {
        "id": "PW006", "name": "Vijayanagar Metro Market Strip", "category": "market",
        "lat": 12.9718, "lng": 77.5305, "radius_m": 290,
        "windows": [
            {"days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"], "start_ist": "08:00", "end_ist": "11:00", "slowdown_factor": 1.35, "extra_mins": 3.5},
            {"days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"], "start_ist": "17:00", "end_ist": "21:15", "slowdown_factor": 1.5, "extra_mins": 5.0},
        ],
    },
]

_DEFAULT_PARKING_BAYS = [
    {"id": "PK001", "name": "Kengeri Metro Park & Ride (2W/4W)", "lat": 12.9083, "lng": 77.4828, "vehicle_type": "both", "total_slots": 120, "base_occupancy_pct": 54, "hourly_rate_inr": 20, "is_osm_verified": True, "is_covered": True, "metro_station": "Kengeri Metro"},
    {"id": "PK003", "name": "Gnana Bharathi Metro Parking", "lat": 12.9355, "lng": 77.5092, "vehicle_type": "both", "total_slots": 100, "base_occupancy_pct": 48, "hourly_rate_inr": 20, "is_osm_verified": True, "is_covered": True, "metro_station": "Gnana Bharathi Metro"},
    {"id": "PK004", "name": "Gopalan Arcade Mall Basement", "lat": 12.9369, "lng": 77.5198, "vehicle_type": "both", "total_slots": 220, "base_occupancy_pct": 66, "hourly_rate_inr": 30, "is_osm_verified": True, "is_covered": True},
    {"id": "PK008", "name": "Majestic KBS Multi-Level Parking", "lat": 12.9768, "lng": 77.5718, "vehicle_type": "both", "total_slots": 300, "base_occupancy_pct": 91, "hourly_rate_inr": 30, "is_osm_verified": True, "is_covered": True, "metro_station": "Majestic Metro"},
    {"id": "PK011", "name": "Mantri Square Mall (Malleswaram)", "lat": 12.9916, "lng": 77.5706, "vehicle_type": "both", "total_slots": 340, "base_occupancy_pct": 68, "hourly_rate_inr": 40, "is_osm_verified": True, "is_covered": True},
    {"id": "PK014", "name": "Vijayanagar Metro Park & Ride (2W/4W)", "lat": 12.9710, "lng": 77.5372, "vehicle_type": "both", "total_slots": 140, "base_occupancy_pct": 61, "hourly_rate_inr": 20, "is_osm_verified": True, "is_covered": True, "metro_station": "Vijayanagar Metro"},
]


def _load_json_list(path: str, fallback: List[dict]) -> List[dict]:
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list) and data:
                return data
        except (OSError, ValueError):
            pass
    _atomic_write_json(path, fallback)
    return json.loads(json.dumps(fallback))


peak_windows_data: List[dict] = _load_json_list(PEAK_WINDOWS_PATH, _DEFAULT_PEAK_WINDOWS)


def _load_persisted_parking_bays() -> List[dict]:
    disk_bays = _load_json_list(PARKING_BAYS_PATH, _DEFAULT_PARKING_BAYS)
    disk_by_id = {b["id"]: b for b in disk_bays if isinstance(b, dict) and "id" in b}
    stored = ext_state.get("parking_bays")
    if isinstance(stored, list) and stored:
        merged = []
        seen_ids = set()
        for sb in stored:
            if not isinstance(sb, dict) or "id" not in sb:
                continue
            bid = sb["id"]
            seen_ids.add(bid)
            ref = disk_by_id.get(bid, {})
            item = {**ref, **sb}
            if "is_covered" in ref:
                item["is_covered"] = ref["is_covered"]
            if "metro_station" in ref:
                item["metro_station"] = ref["metro_station"]
            merged.append(item)
        for bid, db in disk_by_id.items():
            if bid not in seen_ids:
                merged.append(json.loads(json.dumps(db)))
        ext_state["parking_bays"] = json.loads(json.dumps(merged))
        _save_ext_state()
        _atomic_write_json(PARKING_BAYS_PATH, merged)
        return merged
    ext_state["parking_bays"] = json.loads(json.dumps(disk_bays))
    _save_ext_state()
    return disk_bays


parking_bays_data: List[dict] = _load_persisted_parking_bays()


def _load_favorite_corridors() -> List[dict]:
    stored = ext_state.get("favorite_corridors")
    if isinstance(stored, list) and stored:
        return stored
    ext_state["favorite_corridors"] = json.loads(json.dumps(_DEFAULT_FAVORITE_CORRIDORS))
    _save_ext_state()
    return ext_state["favorite_corridors"]


_load_favorite_corridors()


# ==============================================================================
# REQUEST MODELS
# ==============================================================================

class TrainInput(BaseModel):
    train_no: str
    dep_mins_ago: float
    distance_from_a_km: float
    avg_speed_kmph: float
    live_delay_mins: float = 0.0
    is_goods_train: bool = False
    data_stale: bool = False
    is_cancelled: bool = False


class CrossingCheckRequest(BaseModel):
    crossing_name: str = "Kengeri-Side Level Crossing"
    base_drive_mins: float
    detour_extra_mins: float = 1.5
    trains: List[TrainInput]


class GoodsSimRequest(BaseModel):
    active: bool = True
    speed_kmh: float = 22.0
    crossing_id: Optional[str] = None
    crossing_name: Optional[str] = None
    lat: Optional[float] = None
    lon: Optional[float] = None


class PotholeEventRequest(BaseModel):
    cell_id: Optional[str] = None
    lane_heading_deg: float = 90.0
    raw_device_id: str = "web-driver-1"
    event_type: str = "jolt"       # "jolt", "smooth", or "yes_fixed"
    speed_kmph: float = 35.0
    displacement_3s_m: float = 28.0
    heading_deg: Optional[float] = None
    hazard_type: str = "pothole"   # "pothole" or "speed_bump" (also accepts "bump")
    lat: Optional[float] = None
    lon: Optional[float] = None
    label: str = ""


class HazardJoltRequest(BaseModel):
    lat: float
    lng: float
    z_peak: float = 2.4
    speed_kmh: float = 30.0
    heading_deg: float = 90.0
    device_token: str = "web-driver-1"
    type: str = "pothole"          # "pothole" | "speed_bump" | "bump"
    label: str = ""
    cell_id: Optional[str] = None


class HazardActionRequest(BaseModel):
    action: str                    # "smooth" | "fixed" | "burst5" | "crawl_ignored" | "delete"
    device_token: str = ""


class HazardFeedbackRequest(BaseModel):
    device_token: str = ""
    raw_device_id: str = ""
    speed_kmh: Optional[float] = None
    heading_deg: Optional[float] = None


class UturnSkipRequest(BaseModel):
    raw_device_id: str = ""
    count: int = 1


class FloodCreateRequest(BaseModel):
    name: str = ""
    lat: float
    lon: float
    depth_cm: float = 18.0
    radius_m: float = 180.0
    severity: Optional[str] = None
    tunnel: bool = False
    elevation_risk: str = "medium"


class FloodReportRequest(BaseModel):
    raw_device_id: str = "web-driver-1"
    report_type: str = "flooded"   # "flooded" | "severe" | "clear"
    depth_cm: Optional[float] = None


class FloodUturnRequest(BaseModel):
    raw_device_id: str = ""
    simulate_count: int = 1
    lat: Optional[float] = None
    lon: Optional[float] = None


class RainfallRequest(BaseModel):
    level: str                     # "dry" | "light" | "heavy" | "cloudburst"


class EmergencyCreateRequest(BaseModel):
    name: str = ""
    vehicle_type: str = "AMBULANCE"  # AMBULANCE | FIRE | TRAUMA
    status: str = "ACTIVE"           # ACTIVE | STANDBY | CLEARED
    eta_mins: float = 10.0
    priority_buffer_m: float = 250.0
    trust_tier: str = "tier_1"       # tier_1 | tier_2 | tier_3
    waypoints: List[List[float]]


class EmergencyStatusRequest(BaseModel):
    status: str


class EmergencyTrustRequest(BaseModel):
    trust_tier: str


class RouteEvaluateRequest(BaseModel):
    polyline: List[List[float]]
    corridor_radius_m: float = 350.0
    mode: str = "day"                # "auto" | "day" | "night"


class RoutePlanRequest(BaseModel):
    mode: str = "auto"               # "auto" (8PM-6AM IST) | "day" | "night"
    prefer_detour: bool = False
    corridor_radius_m: float = 350.0
    candidates: Optional[List[dict]] = None


class DirectionsRequest(BaseModel):
    origin_lat: float
    origin_lon: float
    dest_lat: float
    dest_lon: float
    profile: str = "driving"         # "driving" | "two_wheeler" | "foot" (car/bike/walk)
    mode: str = "auto"               # "auto" (8PM-6AM IST) | "day" | "night"
    clock_override: Optional[str] = None   # optional "HH:MM" IST override
    show_narrow_lanes: bool = True
    corridor_radius_m: float = 250.0
    origin_name: str = ""
    dest_name: str = ""
    metro_threshold_mins: float = 22.0


class ParkingNearRequest(BaseModel):
    dest_lat: float
    dest_lng: float
    origin_lat: Optional[float] = None
    origin_lng: Optional[float] = None
    vehicle_type: str = "4W"         # "2W" | "4W" | "both"
    radius_m: float = 800.0
    dest_name: str = ""
    include_grounding: bool = True
    rain: Optional[str] = None


class ParkingDepartRequest(BaseModel):
    speed_kmh: float = 16.0


class FavoriteCorridorRequest(BaseModel):
    id: Optional[str] = None
    name: str
    origin_name: str
    origin_lat: float
    origin_lon: float
    dest_name: str
    dest_lat: float
    dest_lon: float
    default_mode: str = "car"        # "car" | "2w" | "walk"


class MapsGroundingRouteRequest(BaseModel):
    origin_lat: float
    origin_lon: float
    dest_lat: float
    dest_lon: float
    origin_name: str = ""
    dest_name: str = ""
    profile: str = "driving"


class MapsGroundingNearbyRequest(BaseModel):
    lat: float
    lng: float
    place_name: str = ""
    query: str = "parking, metro station, and landmarks"
    vehicle_type: str = "4W"


# ==============================================================================
# HELPERS: A.1 AVOID POLYGONS & GOODS TRAIN
# ==============================================================================

def build_avoid_polygon(lat: float, lon: float, radius_m: float = 80.0, sides: int = 8) -> dict:
    """Build an 80m buffered GeoJSON Polygon around a CLOSED / T-5m crossing."""
    ring = []
    for i in range(sides):
        ang = (2.0 * math.pi * i) / sides
        plat, plon = _offset_latlon(lat, lon, radius_m * math.cos(ang), radius_m * math.sin(ang))
        ring.append([round(plon, 6), round(plat, 6)])
    ring.append(ring[0])
    return {"type": "Polygon", "coordinates": [ring]}


def _active_closed_and_warning_gates() -> Tuple[List[dict], List[dict]]:
    """Combine live closed crossings with active goods-train extended closure gate."""
    closed = [dict(c) for c in (live_tracker.live().get("closed_crossings", []) or [])]
    goods = ext_state.get("goods_sim") or {}
    if goods.get("active"):
        spd = float(goods.get("speed_kmh") or 22.0)
        extended = spd < 30.0
        buf = 14.0 if extended else 6.0
        goods["buffer_mins"] = buf
        entry = {
            "crossing_id": str(goods.get("crossing_id") or "goods_lc9"),
            "name": goods.get("crossing_name") or "LC 9 / Mysore Rd Crossing",
            "lat": float(goods.get("lat") or 12.9314985),
            "lon": float(goods.get("lon") or 77.5063591),
            "train_id": goods.get("train_id") or "G-4012",
            "train_name": goods.get("train_name") or "Unscheduled Goods Train",
            "status": "CLOSED",
            "is_goods_train": True,
            "speed_kmh": spd,
            "buffer_mins": buf,
            "badge": "Goods Train (Extended Closure)" if extended else "Goods Train",
        }
        closed.append(entry)

    avoid_polys = []
    for cc in closed:
        avoid_polys.append({
            "crossing_id": str(cc.get("crossing_id", "")),
            "name": cc.get("name", "Level Crossing"),
            "status": cc.get("status", "CLOSED"),
            "badge": cc.get("badge") or ("T−5m WARNING" if cc.get("status") == "T_MINUS_5" else "CLOSED"),
            "is_goods_train": bool(cc.get("is_goods_train", False)),
            "buffer_mins": float(cc.get("buffer_mins") or 6.0),
            "lat": float(cc["lat"]),
            "lon": float(cc["lon"]),
            "radius_m": 80.0,
            "geojson": build_avoid_polygon(float(cc["lat"]), float(cc["lon"]), 80.0),
        })
    return closed, avoid_polys


# ==============================================================================
# HELPERS: B.1 HAZARD SNAPSHOTS (WITH RE-ACTIVATED LIFECYCLE)
# ==============================================================================

def _enriched_hazards() -> List[dict]:
    cells = pothole_store.snapshot()
    reactivated_map = ext_state.get("reactivated_cells") or {}
    z_map = ext_state.get("cell_z_peaks") or {}
    out = []
    for c in cells:
        cid = c["cell_id"]
        is_react = bool(reactivated_map.get(cid)) and c["state"] == "ACTIVE"
        out.append({
            **c,
            "reactivated": is_react,
            "display_state": "RE-ACTIVATED" if is_react else c["state"],
            "z_peak": z_map.get(cid),
        })
    return out


# ==============================================================================
# HELPERS: A.2 U-TURN ENRICHMENT & SKIP-TO-BARRICADE OVERRIDE
# ==============================================================================

def _uturn_snapshot_enriched() -> List[dict]:
    gaps = uturn_engine.snapshot()
    overrides = ext_state.get("uturn_skip_overrides") or {}
    out = []
    for g in gaps:
        gid = g["gap_id"]
        ov = overrides.get(gid) or {}
        raw_gap = uturn_engine.gaps.get(gid)
        peak_vals, off_vals = [], []
        if raw_gap:
            for bk, bv in raw_gap.buckets.items():
                try:
                    hr = int(bk[2:4])
                    ema = float(bv.get("ema", 0))
                    if (8 <= hr < 11) or (17 <= hr < 21):
                        peak_vals.append(ema)
                    else:
                        off_vals.append(ema)
                except (ValueError, TypeError):
                    pass
        peak_dwell_s = round(sum(peak_vals) / len(peak_vals), 1) if peak_vals else 90.0
        offpeak_dwell_s = round(sum(off_vals) / len(off_vals), 1) if off_vals else 30.0
        skips_ov = len(ov.get("skips") or {})
        rec_ov = len(ov.get("recovery") or {})
        is_barr = bool(ov.get("barr")) or g.get("status") == "BARRICADED"
        st_label = "BARR" if is_barr else g.get("status", "OPEN")
        out.append({
            **g,
            "status": "BARRICADED" if is_barr else g.get("status", "OPEN"),
            "status_badge": st_label,
            "peak_dwell_s": peak_dwell_s,
            "offpeak_dwell_s": offpeak_dwell_s,
            "override_skips": skips_ov,
            "recovery_turns": rec_ov,
        })
    return out


# ==============================================================================
# HELPERS: A.3 PEAK WINDOWS EVALUATION
# ==============================================================================

def _hm_to_mins(hm: str) -> int:
    try:
        h, m = hm.split(":", 1)
        return int(h) * 60 + int(m)
    except (ValueError, AttributeError):
        return -1


def _evaluate_peak_windows(cur_ist: datetime) -> List[dict]:
    day_abbr = cur_ist.strftime("%a")
    cur_m = cur_ist.hour * 60 + cur_ist.minute
    out = []
    for z in peak_windows_data:
        active_win = None
        for w in z.get("windows") or []:
            days = w.get("days") or []
            if days and day_abbr not in days:
                continue
            s_m = _hm_to_mins(str(w.get("start_ist", "")))
            e_m = _hm_to_mins(str(w.get("end_ist", "")))
            if s_m <= cur_m <= e_m:
                active_win = w
                break
        out.append({
            **z,
            "active": active_win is not None,
            "active_window": active_win,
            "extra_mins": float(active_win["extra_mins"]) if active_win else 0.0,
            "slowdown_factor": float(active_win["slowdown_factor"]) if active_win else 1.0,
        })
    return out


# ==============================================================================
# HELPERS: B.3 RAINFALL-ESCALATED FLOOD ZONES
# ==============================================================================

def _effective_flood_zones(now: Optional[datetime] = None) -> List[dict]:
    rain = str(ext_state.get("rainfall_level") or "dry").lower()
    if rain not in RAINFALL_LEVELS:
        rain = "dry"
    clusters = ext_state.get("flood_uturn_clusters") or {}
    auto_imp = ext_state.get("flood_auto_impassable") or {}
    base = alerts_engine.list_floods(now)
    out = []
    for z in base:
        zid = z["zone_id"]
        meta = UNDERPASS_META.get(zid) or {
            "tunnel": "underpass" in z.get("name", "").lower(),
            "elevation_risk": "high" if "underpass" in z.get("name", "").lower() else "medium",
        }
        risk = meta.get("elevation_risk", "medium")
        depth = float(z.get("depth_cm") or 0.0)
        sev = z.get("severity", "WATCH")
        pen = float(z.get("penalty_mins") or 0.0)
        escalated = False

        # Dynamic rainfall intensity escalation
        if rain == "light" and risk == "high" and sev == FloodSeverity.CLEARED.value:
            sev, depth, pen, escalated = FloodSeverity.WATCH.value, max(depth, 10.0), 2.0, True
        elif rain == "heavy":
            if risk == "high" and sev in (FloodSeverity.CLEARED.value, FloodSeverity.WATCH.value):
                sev, depth, pen, escalated = FloodSeverity.WATERLOGGED.value, max(depth, 22.0), 6.5, True
            elif risk == "medium" and sev == FloodSeverity.CLEARED.value:
                sev, depth, pen, escalated = FloodSeverity.WATCH.value, max(depth, 12.0), 2.0, True
        elif rain == "cloudburst":
            if risk == "high":
                sev, depth, pen, escalated = FloodSeverity.FLOODED_IMPASSABLE.value, max(depth, 38.0), 15.0, True
            elif risk == "medium" and sev in (FloodSeverity.CLEARED.value, FloodSeverity.WATCH.value):
                sev, depth, pen, escalated = FloodSeverity.WATERLOGGED.value, max(depth, 24.0), 6.5, True

        # 180° U-turn cluster auto-block override
        u_count = len(clusters.get(zid) or {})
        auto_blocked = zid in auto_imp or u_count >= 3
        if auto_blocked:
            sev = FloodSeverity.FLOODED_IMPASSABLE.value
            depth = max(depth, 35.0)
            pen = max(pen, 15.0)
            escalated = True

        out.append({
            **z,
            "depth_cm": round(depth, 1),
            "severity": sev,
            "penalty_mins": pen,
            "tunnel": bool(meta.get("tunnel", False)),
            "elevation_risk": risk,
            "rain_level": rain,
            "rain_escalated": escalated,
            "uturn_cluster_count": u_count,
            "auto_blocked_by_uturns": auto_blocked,
        })
    return out


# ==============================================================================
# HELPERS: B.4 EMERGENCY CORRIDORS, TRUST TIERS & 450m ±30° CONE
# ==============================================================================

def _enriched_emergency_corridors(closed_crossings: Optional[List[dict]] = None) -> List[dict]:
    trust_map = ext_state.get("corridor_trust") or {}
    raw = alerts_engine.list_corridors(closed_crossings=closed_crossings)
    out = []
    for c in raw:
        cid = c["corridor_id"]
        tk = str(trust_map.get(cid) or "tier_1")
        if tk not in TRUST_TIERS:
            tk = "tier_1"
        out.append({
            **c,
            "trust_tier": tk,
            "trust_label": TRUST_TIERS[tk],
        })
    return out


def _point_in_forward_cone(
    plat: float, plon: float,
    vlat: float, vlon: float,
    heading_deg: float,
    range_m: float = 450.0,
    half_angle_deg: float = 30.0,
) -> bool:
    d = dist_m(vlat, vlon, plat, plon)
    if d > range_m or d < 1.0:
        return d <= 25.0
    brg = _bearing_deg(vlat, vlon, plat, plon)
    return _angle_diff_deg(brg, heading_deg) <= half_angle_deg


def _emergency_cone_hit(polyline: List[List[float]], corridors: List[dict]) -> Optional[dict]:
    """Check if origin or any sampled route point enters an active 450m ±30° emergency cone."""
    sample = polyline[::max(1, len(polyline) // 45)]
    if polyline and sample[-1] != polyline[-1]:
        sample.append(polyline[-1])
    for c in corridors:
        if c.get("status") != "ACTIVE":
            continue
        wps = c.get("waypoints") or []
        if len(wps) < 2:
            continue
        # Check cones anchored along active corridor segments (representative moving vehicle positions)
        for i in range(len(wps) - 1):
            a, b = wps[i], wps[i + 1]
            mid_lat = (a[0] + b[0]) / 2.0
            mid_lon = (a[1] + b[1]) / 2.0
            hdg = _bearing_deg(a[0], a[1], b[0], b[1])
            for pt in sample:
                if _point_in_forward_cone(pt[0], pt[1], mid_lat, mid_lon, hdg, 450.0, 30.0):
                    return {
                        "corridor_id": c["corridor_id"],
                        "name": c["name"],
                        "vehicle_type": c["vehicle_type"],
                        "trust_label": c.get("trust_label", TRUST_TIERS["tier_1"]),
                        "message": "Emergency vehicle approaching behind — please shift left calmly.",
                    }
    return None


# ==============================================================================
# HELPERS: C.1 PARKING BAYS
# ==============================================================================

def _parking_snapshot() -> List[dict]:
    out = []
    for b in parking_bays_data:
        total = max(1, int(b.get("total_slots", 50)))
        occ_pct = max(0.0, min(100.0, float(b.get("base_occupancy_pct", 50))))
        occ_slots = min(total, max(0, int(round(total * occ_pct / 100.0))))
        avail = max(0, total - occ_slots)
        color = "green" if occ_pct < 60 else ("amber" if occ_pct <= 85 else "red")
        is_covered = bool(b.get("is_covered", False)) or b.get("id") in ("PK001", "PK003", "PK004", "PK007", "PK008", "PK009", "PK010", "PK011", "PK014")
        out.append({
            **b,
            "total_slots": total,
            "base_occupancy_pct": round(occ_pct, 1),
            "occupancy_pct": round(occ_pct, 1),
            "occupied_slots": occ_slots,
            "available_slots": avail,
            "color": color,
            "is_covered": is_covered,
        })
    return out


# ==============================================================================
# DASHBOARD & HEALTH
# ==============================================================================

@app.get("/")
@app.get("/dashboard.html")
def serve_dashboard():
    dash = os.path.join(HERE, "dashboard.html")
    if os.path.exists(dash):
        return FileResponse(dash, media_type="text/html; charset=utf-8")
    return {"message": "ISRI API is running. Place dashboard.html beside api.py to view the map."}


@app.get("/manifest.json")
def serve_manifest():
    mf = os.path.join(HERE, "manifest.json")
    if not os.path.exists(mf):
        raise HTTPException(404, "manifest.json not found")
    return FileResponse(mf, media_type="application/manifest+json; charset=utf-8")


@app.get("/sw.js")
def serve_sw():
    sw = os.path.join(HERE, "sw.js")
    if not os.path.exists(sw):
        raise HTTPException(404, "sw.js not found")
    return FileResponse(
        sw,
        media_type="application/javascript; charset=utf-8",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


@app.get("/icon.svg")
def serve_icon_svg():
    p = os.path.join(HERE, "icon.svg")
    if not os.path.exists(p):
        raise HTTPException(404, "icon.svg not found")
    return FileResponse(p, media_type="image/svg+xml")


def _serve_here_png(filename: str):
    p = os.path.join(HERE, filename)
    if not os.path.exists(p):
        raise HTTPException(404, f"{filename} not found")
    return FileResponse(p, media_type="image/png")


@app.get("/pwa-192x192.png")
def serve_pwa_192():
    return _serve_here_png("pwa-192x192.png")


@app.get("/pwa-512x512.png")
def serve_pwa_512():
    return _serve_here_png("pwa-512x512.png")


@app.get("/pwa-maskable-512x512.png")
def serve_pwa_maskable_512():
    return _serve_here_png("pwa-maskable-512x512.png")


@app.get("/apple-touch-icon.png")
def serve_apple_touch_icon():
    return _serve_here_png("apple-touch-icon.png")


@app.get("/health")
def health():
    raw = _osm_crossings_raw()
    return {
        "ok": True,
        "time_ist": datetime.now(IST).isoformat(timespec="seconds"),
        "crossings_raw": len(raw.get("crossings") or []),
        "pothole_cells": len(pothole_store.cells),
        "uturn_gaps": len(uturn_engine.gaps),
        "flood_zones": len(alerts_engine.floods),
        "emergency_corridors": len(alerts_engine.corridors),
        "peak_windows": len(peak_windows_data),
        "parking_bays": len(parking_bays_data),
        "rainfall_level": ext_state.get("rainfall_level", "dry"),
        "hazards_file": os.path.basename(HAZARDS_JSON_PATH),
        "state_store_file": os.path.basename(STATE_STORE_PATH),
        "ors_configured": bool(os.getenv("ORS_API_KEY", "").strip()),
        "tomtom_configured": bool(os.getenv("TOMTOM_API_KEY", "").strip()),
        "gemini_maps_grounding_configured": bool(os.getenv("GEMINI_API_KEY", "").strip()),
    }


@app.get("/state/summary")
def get_state_summary():
    """Return persisted counts for active hazards, impassable floods, barricaded U-turns, and parking occupancy."""
    hazards = _enriched_hazards()
    floods = _effective_flood_zones()
    uturns = _uturn_snapshot_enriched()
    bays = _parking_snapshot()

    active_haz = sum(1 for h in hazards if h.get("state") == "ACTIVE")
    watch_haz = sum(1 for h in hazards if h.get("state") == "WATCH")
    likely_fixed_haz = sum(1 for h in hazards if h.get("state") == "LIKELY_FIXED")
    archived_haz = sum(1 for h in hazards if h.get("state") == "ARCHIVED")
    reactivated_haz = sum(1 for h in hazards if h.get("reactivated"))

    impassable_fl = sum(1 for f in floods if f.get("severity") == FloodSeverity.FLOODED_IMPASSABLE.value)
    waterlogged_fl = sum(1 for f in floods if f.get("severity") == FloodSeverity.WATERLOGGED.value)
    watch_fl = sum(1 for f in floods if f.get("severity") == FloodSeverity.WATCH.value)
    cleared_fl = sum(1 for f in floods if f.get("severity") == FloodSeverity.CLEARED.value)

    barr_ut = sum(1 for g in uturns if g.get("status") == "BARRICADED" or g.get("status_badge") == "BARR")
    cong_ut = sum(1 for g in uturns if g.get("status") == "CONGESTED")
    open_ut = sum(1 for g in uturns if g.get("status") == "OPEN")

    total_slots = sum(int(b["total_slots"]) for b in bays)
    occupied_slots = sum(int(b["occupied_slots"]) for b in bays)
    available_slots = sum(int(b["available_slots"]) for b in bays)
    occ_pct = round((occupied_slots / total_slots) * 100.0, 1) if total_slots > 0 else 0.0

    return {
        "time_ist": datetime.now(IST).isoformat(timespec="seconds"),
        "active_hazards": active_haz,
        "impassable_floods": impassable_fl,
        "barricaded_uturns": barr_ut,
        "parking_occupancy_pct": occ_pct,
        "hazards": {
            "total": len(hazards),
            "watch": watch_haz,
            "active": active_haz,
            "reactivated": reactivated_haz,
            "likely_fixed": likely_fixed_haz,
            "archived": archived_haz,
            "potholes": sum(1 for h in hazards if h.get("hazard_type") != "speed_bump"),
            "speed_bumps": sum(1 for h in hazards if h.get("hazard_type") == "speed_bump"),
        },
        "floods": {
            "total": len(floods),
            "impassable": impassable_fl,
            "waterlogged": waterlogged_fl,
            "watch": watch_fl,
            "cleared": cleared_fl,
            "rainfall_level": ext_state.get("rainfall_level", "dry"),
            "auto_blocked_uturns": sum(1 for f in floods if f.get("auto_blocked_by_uturns")),
        },
        "uturns": {
            "total": len(uturns),
            "barricaded": barr_ut,
            "congested": cong_ut,
            "open": open_ut,
        },
        "parking": {
            "total_bays": len(bays),
            "total_slots": total_slots,
            "occupied_slots": occupied_slots,
            "available_slots": available_slots,
            "occupancy_pct": occ_pct,
            "bays": [
                {
                    "id": b["id"],
                    "name": b["name"],
                    "occupancy_pct": b["occupancy_pct"],
                    "occupied_slots": b["occupied_slots"],
                    "available_slots": b["available_slots"],
                    "total_slots": b["total_slots"],
                    "color": b["color"],
                }
                for b in bays
            ],
        },
        "persistence": {
            "hazards_file": os.path.basename(HAZARDS_JSON_PATH),
            "state_store_file": os.path.basename(STATE_STORE_PATH),
        },
    }


# ==============================================================================
# TOMTOM LIVE CROWD TRAFFIC (TILE PROXY + 60s CACHED SEGMENT SPEEDS)
# ==============================================================================

_TOMTOM_CACHE_TTL_S = 60.0
_TOMTOM_TILE_CACHE_MAX = 400
_TOMTOM_SEGMENT_CACHE_MAX = 600
_TOMTOM_LOCK = threading.Lock()
_TOMTOM_SEGMENT_CACHE: Dict[Tuple[float, float], Tuple[float, dict]] = {}
_TOMTOM_TILE_CACHE: Dict[Tuple[str, int, int, int], Tuple[float, bytes]] = {}
_TOMTOM_FLOW_SEGMENT_BASE = "https://api.tomtom.com/traffic/services/4/flowSegmentData/absolute/10/json"
_TOMTOM_TILE_BASE = "https://api.tomtom.com/traffic/map/4/tile"


def _tomtom_key() -> str:
    return os.getenv("TOMTOM_API_KEY", "").strip()


def _http_get_bytes(url: str, timeout: int = 10) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": _NOMINATIM_UA, "Accept": "image/png,*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _prune_cache_locked(cache: dict, max_entries: int, now_ts: float) -> None:
    expired = [k for k, (ts, _) in cache.items() if (now_ts - ts) >= _TOMTOM_CACHE_TTL_S]
    for k in expired:
        cache.pop(k, None)
    if len(cache) > max_entries:
        oldest = sorted(cache.items(), key=lambda kv: kv[1][0])[: len(cache) - max_entries]
        for k, _ in oldest:
            cache.pop(k, None)


def _fetch_tomtom_segment(lat: float, lng: float) -> dict:
    """Query TomTom Flow Segment Data with a 60s in-memory cache per ~110m rounded grid cell."""
    grid_cell = (round(float(lat), 3), round(float(lng), 3))
    key = _tomtom_key()
    if not key:
        return {
            "available": False,
            "configured": False,
            "cached": False,
            "lat": float(lat),
            "lng": float(lng),
            "grid_cell": [grid_cell[0], grid_cell[1]],
            "reason": "TOMTOM_API_KEY not set",
            "currentSpeed": None,
            "freeFlowSpeed": None,
            "congestion_ratio": 1.0,
            "confidence": None,
            "roadClosure": False,
            "status": "unconfigured",
        }

    now_ts = time.time()
    with _TOMTOM_LOCK:
        hit = _TOMTOM_SEGMENT_CACHE.get(grid_cell)
        if hit and (now_ts - hit[0]) < _TOMTOM_CACHE_TTL_S:
            return {**hit[1], "cached": True, "lat": float(lat), "lng": float(lng)}

    qs = urllib.parse.urlencode({
        "key": key,
        "point": f"{lat:.5f},{lng:.5f}",
        "unit": "KMPH",
    })
    url = f"{_TOMTOM_FLOW_SEGMENT_BASE}?{qs}"
    try:
        raw = _http_get_json(url, timeout=8)
        seg = (raw.get("flowSegmentData") if isinstance(raw, dict) else None) or {}
        if not seg:
            raise ValueError("Missing flowSegmentData in TomTom response")
        cur_spd = float(seg.get("currentSpeed") or 0.0)
        ff_spd = float(seg.get("freeFlowSpeed") or 0.0)
        conf = float(seg.get("confidence")) if seg.get("confidence") is not None else None
        closure = bool(seg.get("roadClosure", False))
        if closure:
            ratio = 3.5
            status = "closure"
        elif ff_spd > 0 and cur_spd > 0:
            ratio = round(max(1.0, ff_spd / cur_spd), 3)
            if ratio >= 1.8:
                status = "heavy"
            elif ratio >= 1.25:
                status = "moderate"
            else:
                status = "clear"
        else:
            ratio = 1.0
            status = "unknown"

        result = {
            "available": True,
            "configured": True,
            "cached": False,
            "lat": float(lat),
            "lng": float(lng),
            "grid_cell": [grid_cell[0], grid_cell[1]],
            "currentSpeed": round(cur_spd, 1),
            "freeFlowSpeed": round(ff_spd, 1),
            "currentTravelTime": seg.get("currentTravelTime"),
            "freeFlowTravelTime": seg.get("freeFlowTravelTime"),
            "congestion_ratio": ratio,
            "confidence": round(conf, 2) if conf is not None else None,
            "roadClosure": closure,
            "frc": seg.get("frc"),
            "status": status,
            "fetched_at_ist": datetime.now(IST).isoformat(timespec="seconds"),
        }
        with _TOMTOM_LOCK:
            _TOMTOM_SEGMENT_CACHE[grid_cell] = (now_ts, result)
            _prune_cache_locked(_TOMTOM_SEGMENT_CACHE, _TOMTOM_SEGMENT_CACHE_MAX, now_ts)
        return result
    except Exception as e:
        return {
            "available": False,
            "configured": True,
            "cached": False,
            "lat": float(lat),
            "lng": float(lng),
            "grid_cell": [grid_cell[0], grid_cell[1]],
            "reason": str(e),
            "currentSpeed": None,
            "freeFlowSpeed": None,
            "congestion_ratio": 1.0,
            "confidence": None,
            "roadClosure": False,
            "status": "error",
        }


def _sample_route_traffic(polyline: List[List[float]], max_samples: int = 3) -> dict:
    """Sample up to 3 interior points along a route geometry using cached TomTom segment data."""
    if not _tomtom_key():
        return {
            "available": False,
            "configured": False,
            "avg_ratio": 1.0,
            "max_ratio": 1.0,
            "avg_current_speed": None,
            "avg_free_flow_speed": None,
            "road_closure": False,
            "samples_used": 0,
            "cached_hits": 0,
            "status": "unconfigured",
        }
    if len(polyline) < 2:
        return {
            "available": False,
            "configured": True,
            "avg_ratio": 1.0,
            "max_ratio": 1.0,
            "avg_current_speed": None,
            "avg_free_flow_speed": None,
            "road_closure": False,
            "samples_used": 0,
            "cached_hits": 0,
            "status": "no_geometry",
        }

    # Pick evenly spaced interior points (25%, 50%, 75%) and deduplicate by grid cell
    n = len(polyline)
    fracs = [0.25, 0.5, 0.75][:max(1, max_samples)]
    seen_cells = set()
    samples = []
    cached_hits = 0
    for f in fracs:
        idx = min(n - 1, max(0, int(round(f * (n - 1)))))
        lat, lng = float(polyline[idx][0]), float(polyline[idx][1])
        cell = (round(lat, 3), round(lng, 3))
        if cell in seen_cells:
            continue
        seen_cells.add(cell)
        seg = _fetch_tomtom_segment(lat, lng)
        if seg.get("available"):
            samples.append(seg)
            if seg.get("cached"):
                cached_hits += 1

    if not samples:
        return {
            "available": False,
            "configured": True,
            "avg_ratio": 1.0,
            "max_ratio": 1.0,
            "avg_current_speed": None,
            "avg_free_flow_speed": None,
            "road_closure": False,
            "samples_used": 0,
            "cached_hits": cached_hits,
            "status": "unavailable",
        }

    ratios = [float(s["congestion_ratio"]) for s in samples]
    cur_spds = [float(s["currentSpeed"]) for s in samples if s.get("currentSpeed") is not None]
    ff_spds = [float(s["freeFlowSpeed"]) for s in samples if s.get("freeFlowSpeed") is not None]
    road_closure = any(bool(s.get("roadClosure")) for s in samples)
    avg_ratio = round(sum(ratios) / len(ratios), 3)
    max_ratio = round(max(ratios), 3)
    return {
        "available": True,
        "configured": True,
        "avg_ratio": avg_ratio,
        "max_ratio": max_ratio,
        "avg_current_speed": round(sum(cur_spds) / len(cur_spds), 1) if cur_spds else None,
        "avg_free_flow_speed": round(sum(ff_spds) / len(ff_spds), 1) if ff_spds else None,
        "road_closure": road_closure,
        "samples_used": len(samples),
        "cached_hits": cached_hits,
        "status": "closure" if road_closure else ("heavy" if avg_ratio >= 1.8 else ("moderate" if avg_ratio >= 1.25 else "clear")),
    }


def _compute_traffic_delay_mins(live_traffic: Optional[dict], base_eta_mins: float, ui_profile: str) -> float:
    """Convert live congestion ratio (freeFlowSpeed / currentSpeed) into added ETA minutes."""
    if not live_traffic or not live_traffic.get("available") or ui_profile == "foot":
        return 0.0
    if live_traffic.get("road_closure"):
        return 15.0
    ratio = float(live_traffic.get("avg_ratio") or 1.0)
    if ratio < 1.08:
        return 0.0
    mode_factor = 0.65 if ui_profile == "two_wheeler" else 1.0
    delay = base_eta_mins * (min(ratio, 3.5) - 1.0) * mode_factor
    return round(delay, 1) if delay >= 0.3 else 0.0


@app.get("/traffic/status")
def traffic_status():
    """Return TomTom Traffic configuration status without exposing TOMTOM_API_KEY."""
    configured = bool(_tomtom_key())
    with _TOMTOM_LOCK:
        seg_count = len(_TOMTOM_SEGMENT_CACHE)
        tile_count = len(_TOMTOM_TILE_CACHE)
    return {
        "configured": configured,
        "cache_ttl_s": int(_TOMTOM_CACHE_TTL_S),
        "cached_segments": seg_count,
        "cached_tiles": tile_count,
        "flow_tile_url": "/traffic/tiles/flow/{z}/{x}/{y}.png",
        "incidents_tile_url": "/traffic/tiles/incidents/{z}/{x}/{y}.png",
    }


@app.get("/traffic/segment")
def traffic_segment(
    lat: float = Query(..., ge=-90.0, le=90.0),
    lng: float = Query(..., ge=-180.0, le=180.0),
):
    """Cached (60s per rounded grid cell) TomTom Traffic Flow Segment Data lookup."""
    return _fetch_tomtom_segment(lat, lng)


@app.get("/traffic/tiles/{layer}/{z}/{x}/{y}.png")
def traffic_tile_proxy(layer: str, z: int, x: int, y: int):
    """Proxy TomTom raster traffic tiles server-side so TOMTOM_API_KEY never reaches the browser."""
    if layer not in ("flow", "incidents"):
        raise HTTPException(400, "Invalid traffic tile layer (use 'flow' or 'incidents')")
    if z < 0 or z > 22 or x < 0 or y < 0 or x >= (1 << z) or y >= (1 << z):
        raise HTTPException(400, "Tile coordinates out of range")
    key = _tomtom_key()
    if not key:
        raise HTTPException(503, "TOMTOM_API_KEY not configured")

    cache_key = (layer, z, x, y)
    now_ts = time.time()
    with _TOMTOM_LOCK:
        hit = _TOMTOM_TILE_CACHE.get(cache_key)
        if hit and (now_ts - hit[0]) < _TOMTOM_CACHE_TTL_S:
            return Response(
                content=hit[1],
                media_type="image/png",
                headers={"Cache-Control": "public, max-age=60", "X-Traffic-Cache": "HIT"},
            )

    if layer == "flow":
        tile_url = f"{_TOMTOM_TILE_BASE}/flow/relative0/{z}/{x}/{y}.png?key={urllib.parse.quote(key)}"
    else:
        tile_url = f"{_TOMTOM_TILE_BASE}/incidents/s3/{z}/{x}/{y}.png?key={urllib.parse.quote(key)}"

    try:
        png_bytes = _http_get_bytes(tile_url, timeout=10)
    except Exception:
        raise HTTPException(502, "Failed to fetch TomTom traffic tile")

    with _TOMTOM_LOCK:
        _TOMTOM_TILE_CACHE[cache_key] = (now_ts, png_bytes)
        _prune_cache_locked(_TOMTOM_TILE_CACHE, _TOMTOM_TILE_CACHE_MAX, now_ts)

    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=60", "X-Traffic-Cache": "MISS"},
    )


# ==============================================================================
# GEMINI GROUNDING WITH GOOGLE MAPS (SEARCH, ROUTE ETA, PARKING & NEARBY POIS)
# ==============================================================================

_GMAPS_INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
_GMAPS_MODEL = "gemini-helium"
_GMAPS_CACHE_TTL_S = 180.0
_GMAPS_CACHE_MAX = 300
_GMAPS_LOCK = threading.Lock()
_GMAPS_CACHE: Dict[Tuple[str, float, float, str], Tuple[float, dict]] = {}


def _gemini_key() -> str:
    return os.getenv("GEMINI_API_KEY", "").strip()


def _extract_snippet_texts(raw_snippets) -> List[str]:
    out: List[str] = []
    if not isinstance(raw_snippets, list):
        return out
    for sn in raw_snippets:
        if isinstance(sn, str) and sn.strip():
            out.append(sn.strip())
        elif isinstance(sn, dict):
            txt = sn.get("text") or sn.get("snippet") or sn.get("content") or ""
            if isinstance(txt, str) and txt.strip():
                out.append(txt.strip())
    return out


def _extract_maps_grounding_payload(interaction: dict) -> dict:
    """Extract text plus deduplicated Google Maps place URLs and review snippets."""
    text_parts: List[str] = []
    places_by_url: Dict[str, dict] = {}

    def _add_place(name: Optional[str], url: Optional[str], snippets=None, source: str = "google_maps_result"):
        u = str(url or "").strip()
        if not u:
            return
        clean_name = str(name or "").strip() or "Google Maps Place"
        snips = _extract_snippet_texts(snippets)
        existing = places_by_url.get(u)
        if existing:
            if existing["name"] == "Google Maps Place" and clean_name != "Google Maps Place":
                existing["name"] = clean_name
            for s in snips:
                if s not in existing["review_snippets"]:
                    existing["review_snippets"].append(s)
        else:
            places_by_url[u] = {
                "name": clean_name,
                "url": u,
                "review_snippets": snips[:4],
                "source": source,
            }

    outputs = interaction.get("outputs")
    if isinstance(outputs, list):
        for step in outputs:
            if not isinstance(step, dict):
                continue
            stype = step.get("type")
            if stype == "google_maps_result":
                for res in (step.get("result") or []):
                    if not isinstance(res, dict):
                        continue
                    for p in (res.get("places") or []):
                        if isinstance(p, dict):
                            _add_place(p.get("name"), p.get("url"), p.get("review_snippets"), "google_maps_result")
                    if res.get("url"):
                        _add_place(res.get("name"), res.get("url"), res.get("review_snippets"), "google_maps_result")
            elif stype in ("model_output", "text"):
                blocks = step.get("content") if stype == "model_output" else [step]
                for blk in (blocks or []):
                    if not isinstance(blk, dict):
                        continue
                    if blk.get("type") == "text" and isinstance(blk.get("text"), str) and blk["text"].strip():
                        text_parts.append(blk["text"].strip())
                    for ann in (blk.get("annotations") or []):
                        if not isinstance(ann, dict):
                            continue
                        atype = ann.get("type")
                        if atype == "place_citation":
                            _add_place(ann.get("name"), ann.get("url"), ann.get("review_snippets"), "place_citation")
                        elif atype == "url_citation":
                            _add_place(ann.get("title") or ann.get("name"), ann.get("url"), None, "url_citation")

    summary = "\n".join(text_parts).strip()
    if not summary and isinstance(interaction.get("output_text"), str):
        summary = interaction["output_text"].strip()

    places = list(places_by_url.values())
    return {
        "summary": summary,
        "places": places,
        "model": _GMAPS_MODEL,
    }


def _parse_route_metrics_from_text(text: str) -> dict:
    dist_km = None
    eta_mins = None
    if text:
        m_km = re.search(r"(\d+(?:\.\d+)?)\s*(?:km|kilometers?|kilometres?)\b", text, re.I)
        if m_km:
            try:
                dist_km = round(float(m_km.group(1)), 1)
            except ValueError:
                pass
        m_hr_min = re.search(r"(\d+)\s*(?:hr|hrs|hour|hours)\s*(?:(\d+)\s*(?:min|mins|minutes?))?", text, re.I)
        if m_hr_min:
            try:
                hrs = int(m_hr_min.group(1))
                mins = int(m_hr_min.group(2) or 0)
                eta_mins = hrs * 60 + mins
            except ValueError:
                pass
        else:
            m_min = re.search(r"(\d+(?:\.\d+)?)\s*(?:min|mins|minutes?)\b", text, re.I)
            if m_min:
                try:
                    eta_mins = round(float(m_min.group(1)), 1)
                except ValueError:
                    pass
    return {"distance_km": dist_km, "eta_mins": eta_mins}


def _call_gemini_maps_grounding(prompt: str, lat: float, lng: float, cache_kind: str = "generic", cache_key_str: str = "") -> dict:
    key = _gemini_key()
    if not key:
        return {
            "configured": False,
            "available": False,
            "cached": False,
            "summary": "",
            "places": [],
            "error": "GEMINI_API_KEY not configured on server",
        }

    norm_key = re.sub(r"\s+", " ", (cache_key_str or prompt).strip().lower())[:180]
    ckey = (cache_kind, round(float(lat), 3), round(float(lng), 3), norm_key)
    now_ts = time.time()
    with _GMAPS_LOCK:
        hit = _GMAPS_CACHE.get(ckey)
        if hit and (now_ts - hit[0]) < _GMAPS_CACHE_TTL_S:
            return {**hit[1], "cached": True}

    body = json.dumps({
        "model": _GMAPS_MODEL,
        "input": prompt,
        "tools": [
            {
                "type": "google_maps",
                "latitude": round(float(lat), 6),
                "longitude": round(float(lng), 6),
            }
        ],
        "store": False,
    }).encode("utf-8")

    req = urllib.request.Request(
        _GMAPS_INTERACTIONS_URL,
        data=body,
        method="POST",
        headers={
            "x-goog-api-key": key,
            "Content-Type": "application/json",
            "User-Agent": "aistudio-build",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=18) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="replace")[:320]
        except Exception:
            pass
        msg = f"Gemini Maps Grounding HTTP {e.code}"
        if "quota" in err_body.lower() or e.code == 429:
            msg = "Gemini Maps Grounding quota exceeded (HTTP 429) — retry shortly"
        elif err_body:
            msg = f"Gemini Maps Grounding HTTP {e.code}: {err_body}"
        return {
            "configured": True,
            "available": False,
            "cached": False,
            "status_code": int(e.code),
            "summary": "",
            "places": [],
            "error": msg,
        }
    except Exception as e:
        return {
            "configured": True,
            "available": False,
            "cached": False,
            "summary": "",
            "places": [],
            "error": f"Gemini Maps Grounding request failed: {e}",
        }

    parsed = _extract_maps_grounding_payload(data if isinstance(data, dict) else {})
    result = {
        "configured": True,
        "available": True,
        "cached": False,
        "model": parsed["model"],
        "summary": parsed["summary"],
        "places": parsed["places"],
        "attribution": "Grounded with Google Maps",
        "error": "",
    }
    with _GMAPS_LOCK:
        _GMAPS_CACHE[ckey] = (now_ts, result)
        _prune_cache_locked(_GMAPS_CACHE, _GMAPS_CACHE_MAX, now_ts)
    return result


def _nominatim_place_coords(query: str, limit: int = 4) -> List[dict]:
    qs = urllib.parse.urlencode({
        "q": query,
        "format": "jsonv2",
        "addressdetails": 1,
        "limit": limit,
        "countrycodes": "in",
        "viewbox": "77.45,13.15,77.78,12.83",
        "bounded": 1,
    })
    try:
        data = _http_get_json(f"https://nominatim.openstreetmap.org/search?{qs}", timeout=7)
    except Exception:
        return []
    out = []
    if isinstance(data, list):
        for item in data:
            try:
                lat, lon = float(item["lat"]), float(item["lon"])
            except (KeyError, ValueError, TypeError):
                continue
            if not in_bbox(lat, lon):
                continue
            display = str(item.get("display_name") or item.get("name") or "")
            short = str(item.get("name") or display.split(",")[0]).strip()
            out.append({
                "name": short,
                "display_name": display,
                "lat": lat,
                "lon": lon,
                "type": str(item.get("type") or "place"),
            })
    return out


def _build_route_grounding(
    origin_lat: float,
    origin_lon: float,
    dest_lat: float,
    dest_lon: float,
    origin_name: str,
    dest_name: str,
    ui_profile: str,
) -> dict:
    o_lbl = origin_name.strip() or f"{origin_lat:.5f}, {origin_lon:.5f}"
    d_lbl = dest_name.strip() or f"{dest_lat:.5f}, {dest_lon:.5f}"
    mode_txt = "walking" if ui_profile == "foot" else ("two-wheeler / scooter" if ui_profile == "two_wheeler" else "driving by car")
    mid_lat = (float(origin_lat) + float(dest_lat)) / 2.0
    mid_lng = (float(origin_lon) + float(dest_lon)) / 2.0
    prompt = (
        f"In Bengaluru, India, give the current Google Maps road distance (in km), typical live traffic-aware travel time "
        f"(in minutes) for {mode_txt} from {o_lbl} ({origin_lat:.5f}, {origin_lon:.5f}) to {d_lbl} ({dest_lat:.5f}, {dest_lon:.5f}), "
        f"and name the primary arterial road corridor and 2-3 major landmarks or junctions along the way."
    )
    ckey = f"{ui_profile}:{round(origin_lat,3)},{round(origin_lon,3)}->{round(dest_lat,3)},{round(dest_lon,3)}"
    res = _call_gemini_maps_grounding(prompt, mid_lat, mid_lng, cache_kind="route", cache_key_str=ckey)
    metrics = _parse_route_metrics_from_text(res.get("summary") or "")
    return {
        **res,
        "origin_label": o_lbl,
        "dest_label": d_lbl,
        "profile": ui_profile,
        **metrics,
    }


def _build_nearby_grounding(lat: float, lng: float, place_name: str, query: str, vehicle_type: str = "4W") -> dict:
    target = place_name.strip() or f"({lat:.5f}, {lng:.5f})"
    vtxt = "two-wheeler / bike" if str(vehicle_type).upper() == "2W" else "car / 4-wheeler"
    qclean = query.strip() or "parking lots, multi-level parking, metro stations, and landmarks"
    prompt = (
        f"Near {target} ({lat:.5f}, {lng:.5f}) in Bengaluru, India, find real nearby places matching: {qclean} "
        f"(suitable for {vtxt} visitors if parking). List top 4-5 real Google Maps places with brief location notes."
    )
    ckey = f"{vehicle_type}:{qclean}:{round(lat,3)},{round(lng,3)}"
    res = _call_gemini_maps_grounding(prompt, lat, lng, cache_kind="nearby", cache_key_str=ckey)
    return {
        **res,
        "target": target,
        "query": qclean,
        "vehicle_type": vehicle_type,
    }


@app.get("/maps/grounding/status")
def maps_grounding_status():
    """Return Google Maps Grounding availability without exposing GEMINI_API_KEY."""
    with _GMAPS_LOCK:
        cached_entries = len(_GMAPS_CACHE)
    return {
        "configured": bool(_gemini_key()),
        "model": _GMAPS_MODEL,
        "cache_ttl_s": int(_GMAPS_CACHE_TTL_S),
        "cached_entries": cached_entries,
    }


@app.get("/maps/grounding/search")
def maps_grounding_search(
    q: str = Query(..., min_length=2, max_length=160),
    lat: float = Query(12.9616, ge=12.75, le=13.25),
    lng: float = Query(77.5846, ge=77.38, le=77.85),
):
    """Verify a Bengaluru place with Gemini Google Maps Grounding and resolve coordinates."""
    query = q.strip()
    prompt = (
        f"Verify the real place or landmark '{query}' in Bengaluru, India. "
        f"Confirm its official Google Maps place name, neighbourhood/road, and nearby landmark."
    )
    gm = _call_gemini_maps_grounding(prompt, lat, lng, cache_kind="search", cache_key_str=query)

    # Resolve coordinates via Nominatim using grounded place name first, then raw query
    nom_items: List[dict] = []
    search_terms = []
    for p in gm.get("places") or []:
        if p.get("name") and p["name"] != "Google Maps Place":
            search_terms.append(f"{p['name']}, Bengaluru")
    search_terms.append(query)

    seen_coords = set()
    for idx_term, term in enumerate(search_terms[:3]):
        for cand in _nominatim_place_coords(term, limit=4):
            ck = (round(cand["lat"], 4), round(cand["lon"], 4))
            if ck in seen_coords:
                continue
            seen_coords.add(ck)
            gm_place = (gm.get("places") or [None])[0] if idx_term == 0 else None
            nom_items.append({
                **cand,
                "google_maps_url": gm_place["url"] if gm_place else None,
                "google_maps_name": gm_place["name"] if gm_place else None,
                "grounded": bool(gm_place),
            })
        if nom_items and idx_term == 0:
            break

    return {
        **gm,
        "query": query,
        "candidates": nom_items[:6],
    }


@app.post("/maps/grounding/route")
def maps_grounding_route(req: MapsGroundingRouteRequest):
    """Live Google Maps traffic-aware distance, duration, and corridor citations."""
    if not in_bbox(req.origin_lat, req.origin_lon) or not in_bbox(req.dest_lat, req.dest_lon):
        raise HTTPException(400, "Coordinates must be within the Bengaluru bounding box")
    ui_profile, _, _ = _normalize_profile(req.profile)
    return _build_route_grounding(
        req.origin_lat,
        req.origin_lon,
        req.dest_lat,
        req.dest_lon,
        req.origin_name,
        req.dest_name,
        ui_profile,
    )


@app.post("/maps/grounding/nearby")
def maps_grounding_nearby(req: MapsGroundingNearbyRequest):
    """Ground nearby parking and Bengaluru POIs/landmarks using Google Maps data."""
    if not in_bbox(req.lat, req.lng):
        raise HTTPException(400, "Coordinates must be within the Bengaluru bounding box")
    return _build_nearby_grounding(req.lat, req.lng, req.place_name, req.query, req.vehicle_type)


# ==============================================================================
# CROSSING PREDICTION, AVOID POLYGONS & GOODS TRAIN SIM (A.1)
# ==============================================================================

@app.post("/crossing/check")
def check_crossing(req: CrossingCheckRequest):
    now = datetime.now(IST)
    router = CrossingRouter(req.crossing_name, req.detour_extra_mins)
    trains = [
        TrainTelemetry(
            train_no=t.train_no,
            station_a_dep=now - timedelta(minutes=t.dep_mins_ago),
            distance_from_a_km=t.distance_from_a_km,
            avg_speed_kmph=t.avg_speed_kmph,
            live_delay_mins=t.live_delay_mins,
            is_goods_train=t.is_goods_train or (0 < t.avg_speed_kmph < 30.0),
            data_stale=t.data_stale,
            is_cancelled=t.is_cancelled,
        )
        for t in req.trains
    ]
    return router.evaluate_route(
        base_drive_mins=req.base_drive_mins,
        current_time=now,
        trains=trains,
    )


@app.get("/crossings/osm")
def get_osm_crossings(merge: bool = True):
    raw = _osm_crossings_raw()
    items = raw.get("crossings") or []
    if not merge or raw.get("source") == "fallback" or not items:
        return {**raw, "merged": False, "raw_count": len(items), "count": len(items)}
    merged = cluster_crossings(items)
    return {
        **raw,
        "crossings": merged,
        "count": len(merged),
        "raw_count": len(items),
        "merged": True,
        "source": f"{raw.get('source', 'local')}, merged to {len(merged)} gates",
    }


@app.get("/crossings/avoid-polygons")
def get_avoid_polygons():
    bundle = build_avoid_polygons()
    return {
        "avoid_polygons": bundle["items"],
        "avoid_multi_polygon": bundle["multi_polygon"],
        "count": len(bundle["items"]),
        "goods_sim": ext_state.get("goods_sim"),
    }


@app.get("/train/goods-sim")
def get_goods_sim():
    return {"goods_sim": ext_state.get("goods_sim")}


@app.post("/train/goods-sim")
def set_goods_sim(req: GoodsSimRequest):
    with _ext_lock:
        gs = ext_state["goods_sim"]
        gs["active"] = bool(req.active)
        gs["speed_kmh"] = max(10.0, min(60.0, float(req.speed_kmh)))
        if req.crossing_id:
            gs["crossing_id"] = req.crossing_id
        if req.crossing_name:
            gs["crossing_name"] = req.crossing_name
        if req.lat is not None and req.lon is not None and in_bbox(req.lat, req.lon):
            gs["lat"] = float(req.lat)
            gs["lon"] = float(req.lon)
        gs["buffer_mins"] = 14.0 if (gs["active"] and gs["speed_kmh"] < 30.0) else 6.0
        _save_ext_state()
    bundle = build_avoid_polygons()
    return {"goods_sim": ext_state["goods_sim"], "avoid_polygons": bundle["items"]}


# ==============================================================================
# POTHOLE & SPEED-BUMP 5-JOLT CONSENSUS (B.1)
# ==============================================================================

def _evaluate_hazard_cell_state(cell: PotholeCell) -> None:
    cell._evaluate_state()
    if cell.state == PotholeState.LIKELY_FIXED and len(cell.smooth_passes) >= cell.ARCHIVE_SMOOTH:
        cell.state = PotholeState.ARCHIVED
        cell.jolts.clear()


def _find_matching_hazard_cluster(
    lat: float,
    lng: float,
    htype: str,
    heading_deg: float,
    radius_m: float = 25.0,
) -> Optional[PotholeCell]:
    best_cell: Optional[PotholeCell] = None
    best_dist = float("inf")
    for c in pothole_store.cells.values():
        if c.lat is None or c.lon is None:
            continue
        if c.hazard_type != htype:
            continue
        d = dist_m(lat, lng, c.lat, c.lon)
        if d <= radius_m and _angle_diff_deg(heading_deg, c.lane_heading_deg) <= 45.0:
            if d < best_dist:
                best_dist = d
                best_cell = c
    return best_cell


def _hazard_cell_response_snap(cell: PotholeCell, now: datetime) -> dict:
    snap = cell.snapshot(now)
    is_r = bool((ext_state.get("reactivated_cells") or {}).get(cell.cell_id)) and snap["state"] == "ACTIVE"
    snap["reactivated"] = is_r
    snap["display_state"] = "RE-ACTIVATED" if is_r else snap["state"]
    z_pk = (ext_state.get("cell_z_peaks") or {}).get(cell.cell_id)
    if z_pk is not None:
        snap["z_peak"] = z_pk
    return snap


def _apply_hazard_smooth(
    cell_id: str,
    device_token: str = "",
    speed_kmh: Optional[float] = None,
    heading_deg: Optional[float] = None,
) -> dict:
    now = datetime.now(IST)
    with pothole_store.lock:
        cell = pothole_store.cells.get(cell_id)
        if not cell:
            raise HTTPException(404, f"unknown hazard {cell_id}")
        if speed_kmh is not None and speed_kmh < 8.0:
            return {
                "accepted": False,
                "reason": "speed_filter",
                "message": f"Ignored: speed {speed_kmh:.1f} km/h < 8 km/h crawl filter.",
                "cell": _hazard_cell_response_snap(cell, now),
            }
        if heading_deg is not None and _angle_diff_deg(heading_deg, cell.lane_heading_deg) > 45.0:
            return {
                "accepted": False,
                "reason": "heading_filter",
                "message": "Ignored: opposite/different lane heading (±45°).",
                "cell": _hazard_cell_response_snap(cell, now),
            }
        cell._prune(now)
        raw_tok = (device_token or "").strip() or f"sm-{len(cell.smooth_passes) + 1}-{now.timestamp():.4f}"
        tok = _daily_token(raw_tok, now)
        already = tok in cell.smooth_passes
        cell.smooth_passes[tok] = now
        _evaluate_hazard_cell_state(cell)
        if cell.state in (PotholeState.LIKELY_FIXED, PotholeState.ARCHIVED):
            ext_state.get("reactivated_cells", {}).pop(cell_id, None)
            _save_ext_state()
        pothole_store.save()
        snap = _hazard_cell_response_snap(cell, now)
        msg = (
            f"Duplicate smooth pass token today ({len(cell.smooth_passes)}/10). State: {snap['display_state']}"
            if already
            else f"Smooth pass recorded ({len(cell.smooth_passes)}/10). State: {snap['display_state']}"
        )
        return {"accepted": not already, "deduped": already, "message": msg, "cell": snap}


def _apply_hazard_fixed(cell_id: str, device_token: str = "") -> dict:
    now = datetime.now(IST)
    with pothole_store.lock:
        cell = pothole_store.cells.get(cell_id)
        if not cell:
            raise HTTPException(404, f"unknown hazard {cell_id}")
        cell._prune(now)
        raw_tok = (device_token or "").strip() or f"fx-{len(cell.fixed_taps) + 1}-{now.timestamp():.4f}"
        tok = _daily_token(raw_tok, now)
        already = tok in cell.fixed_taps
        cell.fixed_taps[tok] = now
        _evaluate_hazard_cell_state(cell)
        if cell.state in (PotholeState.LIKELY_FIXED, PotholeState.ARCHIVED):
            ext_state.get("reactivated_cells", {}).pop(cell_id, None)
            _save_ext_state()
        pothole_store.save()
        snap = _hazard_cell_response_snap(cell, now)
        msg = (
            f"Duplicate fixed tap today ({len(cell.fixed_taps)}/2). State: {snap['display_state']}"
            if already
            else f"Marked Fixed ({len(cell.fixed_taps)}/2). State: {snap['display_state']}"
        )
        return {"accepted": not already, "deduped": already, "message": msg, "cell": snap}


@app.get("/pothole/cells")
def list_pothole_cells():
    return {
        "cells": _enriched_hazards(),
        "time_ist": datetime.now(IST).isoformat(timespec="seconds"),
    }


@app.get("/hazards/cells")
def list_hazard_cells_alias():
    return list_pothole_cells()


def _csv_safe(val: object) -> str:
    s = "" if val is None else str(val)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


@app.get("/hazards/export")
def export_hazards(
    format: str = Query("csv"),
    min_jolts: int = Query(5, ge=1, le=50),
):
    """Export persisted ACTIVE & RE-ACTIVATED hazards with jolt_count >= min_jolts as CSV or GeoJSON."""
    fmt = (format or "csv").strip().lower()
    if fmt not in ("csv", "geojson"):
        raise HTTPException(400, "Invalid format; use 'csv' or 'geojson'")

    enriched = _enriched_hazards()
    filtered = []
    for h in enriched:
        st = str(h.get("state") or "").upper()
        is_active_or_react = (st == "ACTIVE") or bool(h.get("reactivated"))
        if not is_active_or_react:
            continue
        if int(h.get("jolt_count") or 0) < min_jolts:
            continue
        if h.get("lat") is None or h.get("lon") is None:
            continue
        z_peak = float(h.get("z_peak") or 2.5)
        sev_tier = "severe" if z_peak >= 4.2 else ("moderate" if z_peak >= 2.5 else "mild")
        filtered.append({**h, "z_peak": round(z_peak, 2), "severity_tier": sev_tier})

    if fmt == "geojson":
        features = []
        for h in filtered:
            features.append({
                "type": "Feature",
                "id": h["cell_id"],
                "geometry": {
                    "type": "Point",
                    "coordinates": [float(h["lon"]), float(h["lat"])],
                },
                "properties": {
                    "cell_id": h["cell_id"],
                    "hazard_type": h.get("hazard_type", "pothole"),
                    "state": h["state"],
                    "display_state": h.get("display_state", h["state"]),
                    "reactivated": bool(h.get("reactivated")),
                    "jolt_count": int(h.get("jolt_count") or 0),
                    "smooth_count": int(h.get("smooth_count") or 0),
                    "fixed_tap_count": int(h.get("fixed_tap_count") or 0),
                    "z_peak": h["z_peak"],
                    "severity_tier": h["severity_tier"],
                    "lane_heading_deg": float(h.get("lane_heading_deg") or 0.0),
                    "label": h.get("label") or h["cell_id"],
                    "last_jolt_at": h.get("last_jolt_at"),
                },
            })
        payload = {
            "type": "FeatureCollection",
            "generated_at": datetime.now(IST).isoformat(timespec="seconds"),
            "min_jolts": min_jolts,
            "count": len(features),
            "features": features,
        }
        return Response(
            content=json.dumps(payload, indent=2),
            media_type="application/geo+json; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=isri_hazards.geojson"},
        )

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "cell_id", "hazard_type", "state", "display_state", "reactivated",
        "lat", "lng", "jolt_count", "smooth_count", "fixed_tap_count",
        "z_peak", "severity_tier", "lane_heading_deg", "label", "last_jolt_at",
    ])
    for h in filtered:
        writer.writerow([
            _csv_safe(h["cell_id"]),
            _csv_safe(h.get("hazard_type", "pothole")),
            _csv_safe(h["state"]),
            _csv_safe(h.get("display_state", h["state"])),
            "true" if h.get("reactivated") else "false",
            h["lat"],
            h["lon"],
            int(h.get("jolt_count") or 0),
            int(h.get("smooth_count") or 0),
            int(h.get("fixed_tap_count") or 0),
            h["z_peak"],
            h["severity_tier"],
            h.get("lane_heading_deg", 0),
            _csv_safe(h.get("label") or h["cell_id"]),
            _csv_safe(h.get("last_jolt_at") or ""),
        ])
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=isri_hazards.csv"},
    )


@app.post("/hazards/jolt")
def record_hazard_jolt(req: HazardJoltRequest):
    """B.1 Calm AI jolt ingestion with <8 km/h speed filter, 25m + heading clustering, daily-salted dedup & hazards.json persistence."""
    if not in_bbox(req.lat, req.lng):
        raise HTTPException(400, "Hazard coordinates are outside the Bengaluru bounding box")
    if req.speed_kmh < 8.0:
        return {
            "accepted": False,
            "reason": "speed_filter",
            "message": f"Ignored: speed {req.speed_kmh:.1f} km/h < 8 km/h crawl filter.",
            "cell": None,
        }
    if abs(float(req.z_peak)) < 1.35:
        return {
            "accepted": False,
            "reason": "jitter_filter",
            "message": f"Ignored: z_peak {req.z_peak:.2f} below jolt threshold (1.35).",
            "cell": None,
        }

    htype = "speed_bump" if str(req.type).lower() in ("bump", "speed_bump") else "pothole"
    prefix = "sb" if htype == "speed_bump" else "ph"
    explicit_cid = (req.cell_id or "").strip()

    now = datetime.now(IST)
    with pothole_store.lock:
        if explicit_cid:
            cid = explicit_cid
            existing = pothole_store.cells.get(cid)
            if existing is not None and _angle_diff_deg(req.heading_deg, existing.lane_heading_deg) > 45.0:
                return {
                    "accepted": False,
                    "reason": "heading_filter",
                    "message": "Ignored: opposite/different lane heading (±45°).",
                    "cell": _hazard_cell_response_snap(existing, now),
                }
        else:
            existing = _find_matching_hazard_cluster(req.lat, req.lng, htype, req.heading_deg, radius_m=25.0)
            if existing is not None:
                cid = existing.cell_id
            else:
                base_cid = f"{prefix}_{round(req.lat / 0.00022) * 0.00022:.5f}_{round(req.lng / 0.00022) * 0.00022:.5f}"
                if base_cid not in pothole_store.cells:
                    cid = base_cid
                else:
                    hdg_bucket = int(round((float(req.heading_deg) % 360.0) / 45.0) * 45) % 360
                    cid = f"{base_cid}_h{hdg_bucket}"
                    seq = 2
                    while cid in pothole_store.cells:
                        cid = f"{base_cid}_h{hdg_bucket}_{seq}"
                        seq += 1

        prev_state = existing.state if existing else None
        if existing is None:
            existing = PotholeCell(
                cell_id=cid,
                lane_heading_deg=float(req.heading_deg) % 360.0,
                hazard_type=htype,
                lat=float(req.lat),
                lon=float(req.lng),
                label=req.label or f"{'Speed Bump' if htype == 'speed_bump' else 'Pothole'} @ {req.lat:.4f},{req.lng:.4f}",
            )
            pothole_store.cells[cid] = existing

        tok = _daily_token(req.device_token or "web-driver-1", now)
        existing._prune(now)
        already = tok in existing.jolts
        existing.jolts[tok] = now
        _evaluate_hazard_cell_state(existing)
        pothole_store.save()

        reactivated = False
        if prev_state in (PotholeState.LIKELY_FIXED, PotholeState.ARCHIVED) and existing.state == PotholeState.ACTIVE:
            ext_state.setdefault("reactivated_cells", {})[cid] = now.isoformat()
            reactivated = True
        ext_state.setdefault("cell_z_peaks", {})[cid] = round(float(req.z_peak), 2)
        _save_ext_state()

        snap = _hazard_cell_response_snap(existing, now)
        snap["reactivated"] = reactivated or snap["reactivated"]
        snap["display_state"] = "RE-ACTIVATED" if snap["reactivated"] else snap["state"]
        msg = (
            f"Duplicate token today (25m cell dedup). State: {snap['display_state']} ({snap['jolt_count']}/5)"
            if already
            else f"Jolt recorded ({req.z_peak:.2f}). State: {snap['display_state']} ({snap['jolt_count']}/5)"
        )
        return {"accepted": not already, "deduped": already, "message": msg, "cell": snap}


@app.post("/hazards/{cell_id}/smooth")
def mark_hazard_smooth(cell_id: str, req: Optional[HazardFeedbackRequest] = None):
    req = req or HazardFeedbackRequest()
    return _apply_hazard_smooth(
        cell_id,
        device_token=(req.device_token or req.raw_device_id),
        speed_kmh=req.speed_kmh,
        heading_deg=req.heading_deg,
    )


@app.post("/hazards/{cell_id}/fixed")
def mark_hazard_fixed(cell_id: str, req: Optional[HazardFeedbackRequest] = None):
    req = req or HazardFeedbackRequest()
    return _apply_hazard_fixed(
        cell_id,
        device_token=(req.device_token or req.raw_device_id),
    )


@app.post("/hazards/{cell_id}/action")
def hazard_cell_action(cell_id: str, req: HazardActionRequest):
    act = (req.action or "").strip().lower()
    now = datetime.now(IST)
    if act == "delete":
        ok = pothole_store.delete_cell(cell_id)
        ext_state.get("reactivated_cells", {}).pop(cell_id, None)
        ext_state.get("cell_z_peaks", {}).pop(cell_id, None)
        _save_ext_state()
        return {"removed": ok}
    if act == "crawl_ignored":
        cell = pothole_store.cells.get(cell_id)
        if not cell:
            raise HTTPException(404, f"unknown hazard {cell_id}")
        return {"accepted": False, "message": "Ignored: speed 6.0 km/h < 8 km/h crawl filter.", "cell": _hazard_cell_response_snap(cell, now)}
    if act == "smooth":
        return _apply_hazard_smooth(cell_id, device_token=req.device_token)
    if act == "fixed":
        return _apply_hazard_fixed(cell_id, device_token=req.device_token)

    with pothole_store.lock:
        cell = pothole_store.cells.get(cell_id)
        if not cell:
            raise HTTPException(404, f"unknown hazard {cell_id}")
        prev_state = cell.state
        cell._prune(now)

        if act == "burst5":
            for i in range(5):
                tok = _daily_token(f"burst-{i}-{now.timestamp():.4f}", now)
                cell.jolts[tok] = now
            _evaluate_hazard_cell_state(cell)
            msg = "Simulated 5 unique-driver jolts."
        else:
            raise HTTPException(400, f"Unknown action: {act}")

        if prev_state in (PotholeState.LIKELY_FIXED, PotholeState.ARCHIVED) and cell.state == PotholeState.ACTIVE:
            ext_state.setdefault("reactivated_cells", {})[cell_id] = now.isoformat()
            _save_ext_state()
        elif cell.state in (PotholeState.LIKELY_FIXED, PotholeState.ARCHIVED):
            ext_state.get("reactivated_cells", {}).pop(cell_id, None)
            _save_ext_state()

        pothole_store.save()
        snap = _hazard_cell_response_snap(cell, now)
        return {"accepted": True, "message": f"{msg} State: {snap['display_state']}", "cell": snap}


@app.post("/pothole/event")
def report_pothole_event(req: PotholeEventRequest):
    if req.lat is not None and req.lon is not None and not in_bbox(req.lat, req.lon):
        raise HTTPException(400, "hazard is outside the Bengaluru bounding box")
    cid = (req.cell_id or "").strip()
    if not cid:
        if req.lat is None or req.lon is None:
            raise HTTPException(400, "Provide either cell_id or lat/lon")
        prefix = "sb" if req.hazard_type in ("bump", "speed_bump") else "ph"
        cid = f"{prefix}_{req.lat:.4f}_{req.lon:.4f}"
    heading = req.heading_deg if req.heading_deg is not None else req.lane_heading_deg
    prev = pothole_store.cells[cid].state if cid in pothole_store.cells else None
    res = pothole_store.record_event(
        cell_id=cid,
        lane_heading_deg=req.lane_heading_deg,
        raw_device_id=req.raw_device_id,
        event_type=req.event_type,
        speed_kmph=req.speed_kmph,
        displacement_3s_m=req.displacement_3s_m,
        heading_deg=heading,
        hazard_type=req.hazard_type,
        lat=req.lat,
        lon=req.lon,
        label=req.label,
    )
    if res.get("cell") and prev in (PotholeState.LIKELY_FIXED, PotholeState.ARCHIVED) and res["cell"]["state"] == "ACTIVE":
        ext_state.setdefault("reactivated_cells", {})[cid] = datetime.now(IST).isoformat()
        res["cell"]["reactivated"] = True
        res["cell"]["display_state"] = "RE-ACTIVATED"
        _save_ext_state()
    return res


@app.post("/pothole/sim/{cell_id}")
def simulate_pothole_cell(cell_id: str, kind: str = Query("confirm")):
    prev = pothole_store.cells[cell_id].state if cell_id in pothole_store.cells else None
    res = pothole_store.simulate(cell_id, kind)
    if res["cell"] is None:
        raise HTTPException(404, res["message"])
    if not res["accepted"] and kind != "crawl_ignored":
        raise HTTPException(400, res["message"])
    if prev in (PotholeState.LIKELY_FIXED, PotholeState.ARCHIVED) and res["cell"]["state"] == "ACTIVE":
        ext_state.setdefault("reactivated_cells", {})[cell_id] = datetime.now(IST).isoformat()
        res["cell"]["reactivated"] = True
        res["cell"]["display_state"] = "RE-ACTIVATED"
        _save_ext_state()
    return res


@app.delete("/pothole/cells/{cell_id}")
def delete_pothole_cell(cell_id: str):
    ext_state.get("reactivated_cells", {}).pop(cell_id, None)
    ext_state.get("cell_z_peaks", {}).pop(cell_id, None)
    _save_ext_state()
    return {"removed": pothole_store.delete_cell(cell_id)}


@app.delete("/pothole/cells")
def clear_pothole_cells():
    ext_state["reactivated_cells"] = {}
    ext_state["cell_z_peaks"] = {}
    _save_ext_state()
    return {"cleared": pothole_store.clear()}


# ==============================================================================
# A.2 U-TURN ENHANCEMENTS: SKIP-TO-BARRICADE & PEAK/OFF-PEAK DWELL
# ==============================================================================

@app.get("/uturns/enriched")
def list_enriched_uturns():
    return {"gaps": _uturn_snapshot_enriched(), "time_ist": datetime.now(IST).isoformat(timespec="seconds")}


@app.post("/uturns/{gap_id}/skip")
def uturn_skip_endpoint(gap_id: str, req: Optional[UturnSkipRequest] = None):
    if not uturn_engine.has_gap(gap_id):
        raise HTTPException(404, f"unknown U-turn gap {gap_id}")
    req = req or UturnSkipRequest()
    now = datetime.now(IST)
    count = max(1, min(10, int(req.count or 1)))
    with _ext_lock:
        ov = ext_state.setdefault("uturn_skip_overrides", {}).setdefault(gap_id, {"skips": {}, "recovery": {}, "barr": False})
        for i in range(count):
            dev = req.raw_device_id if (count == 1 and req.raw_device_id) else f"skip-{i}-{now.timestamp():.4f}"
            tok = _daily_token(dev, now)
            ov["skips"][tok] = now.isoformat()
            # Mirror into uturn_engine too
            uturn_engine.record(gap_id, dev, "skip", ts=now)
        if len(ov["skips"]) >= 5:
            ov["barr"] = True
            ov["recovery"] = {}
        _save_ext_state()
    gap = next((g for g in _uturn_snapshot_enriched() if g["gap_id"] == gap_id), None)
    msg = (
        f"Auto-flipped to BARR ({len(ov['skips'])} unique skips) — excluded from routing!"
        if ov["barr"]
        else f"Skip recorded ({len(ov['skips'])}/5 unique drivers)."
    )
    return {"gap": gap, "message": msg, "barricaded": ov["barr"]}


@app.post("/uturns/{gap_id}/reopen")
def uturn_reopen_endpoint(gap_id: str):
    if not uturn_engine.has_gap(gap_id):
        raise HTTPException(404, f"unknown U-turn gap {gap_id}")
    with _ext_lock:
        ext_state.setdefault("uturn_skip_overrides", {}).pop(gap_id, None)
        _save_ext_state()
    uturn_engine.simulate(gap_id, "reopen")
    gap = next((g for g in _uturn_snapshot_enriched() if g["gap_id"] == gap_id), None)
    return {"gap": gap, "message": f"{gap_id} reopened manually."}


@app.post("/uturns/{gap_id}/turn")
def uturn_turn_recovery_endpoint(gap_id: str):
    if not uturn_engine.has_gap(gap_id):
        raise HTTPException(404, f"unknown U-turn gap {gap_id}")
    now = datetime.now(IST)
    dwell_s = 95.0 if _is_peak_hour_ist(now) else 32.0
    dev = f"turn-{now.timestamp():.4f}"
    uturn_engine.record(gap_id, dev, "uturn", dwell_s=dwell_s, ts=now)
    with _ext_lock:
        ov = ext_state.setdefault("uturn_skip_overrides", {}).get(gap_id)
        if ov and ov.get("barr"):
            tok = _daily_token(dev, now)
            ov.setdefault("recovery", {})[tok] = now.isoformat()
            if len(ov["recovery"]) >= 3:
                ov["barr"] = False
                ov["skips"] = {}
                ov["recovery"] = {}
        _save_ext_state()
    gap = next((g for g in _uturn_snapshot_enriched() if g["gap_id"] == gap_id), None)
    return {"gap": gap, "message": f"Recorded U-turn ({dwell_s:.0f}s dwell). Status: {gap['status_badge'] if gap else '?'}"}


# ==============================================================================
# A.3 PEAK WINDOWS & A.4 NARROW LANES
# ==============================================================================

@app.get("/peak-windows")
def get_peak_windows(clock_override: Optional[str] = Query(None)):
    cur = _parse_clock_override(clock_override)
    zones = _evaluate_peak_windows(cur)
    return {
        "zones": zones,
        "active_count": sum(1 for z in zones if z["active"]),
        "clock_ist": cur.strftime("%H:%M IST (%a)"),
        "is_night": _is_night_for_mode("auto", cur),
    }


@app.get("/narrow-lanes")
def get_narrow_lanes():
    return {"lanes": NARROW_LANES, "count": len(NARROW_LANES)}


# ==============================================================================
# B.3 MONSOON FLOOD, RAINFALL INTENSITY & 180° U-TURN CLUSTER AUTO-BLOCK
# ==============================================================================

@app.get("/flood/rainfall")
def get_rainfall():
    return {"level": ext_state.get("rainfall_level", "dry"), "levels": list(RAINFALL_LEVELS)}


@app.post("/flood/rainfall")
def set_rainfall(req: RainfallRequest):
    lvl = (req.level or "dry").strip().lower()
    if lvl not in RAINFALL_LEVELS:
        raise HTTPException(400, f"Invalid rainfall level. Use one of: {', '.join(RAINFALL_LEVELS)}")
    with _ext_lock:
        ext_state["rainfall_level"] = lvl
        _save_ext_state()
    return {"level": lvl, "zones": _effective_flood_zones()}


@app.get("/flood/zones")
def list_flood_zones():
    return {
        "zones": _effective_flood_zones(),
        "rainfall_level": ext_state.get("rainfall_level", "dry"),
        "time_ist": datetime.now(IST).isoformat(timespec="seconds"),
    }


@app.post("/flood/zones")
def create_flood_zone(req: FloodCreateRequest):
    if not in_bbox(req.lat, req.lon):
        raise HTTPException(400, "flood zone is outside the Bengaluru bounding box")
    z = alerts_engine.add_flood(req.name, req.lat, req.lon, req.depth_cm, req.radius_m, req.severity)
    meta = {"tunnel": bool(req.tunnel), "elevation_risk": req.elevation_risk or "medium"}
    UNDERPASS_META[z["zone_id"]] = meta
    with _ext_lock:
        ext_state.setdefault("flood_meta", {})[z["zone_id"]] = meta
        _save_ext_state()
    return {"zone": next((x for x in _effective_flood_zones() if x["zone_id"] == z["zone_id"]), z)}


@app.post("/flood/report/{zone_id}")
def report_flood_zone(zone_id: str, req: FloodReportRequest):
    updated = alerts_engine.report_flood(zone_id, req.raw_device_id, req.report_type, req.depth_cm)
    if updated is None:
        raise HTTPException(404, f"unknown flood zone {zone_id} or invalid report_type")
    if req.report_type.lower() == "clear":
        with _ext_lock:
            ext_state.get("flood_auto_impassable", {}).pop(zone_id, None)
            ext_state.get("flood_uturn_clusters", {}).pop(zone_id, None)
            _save_ext_state()
    elif updated.get("severity") == FloodSeverity.FLOODED_IMPASSABLE.value:
        with _ext_lock:
            ext_state.setdefault("flood_auto_impassable", {})[zone_id] = datetime.now(IST).isoformat()
            _save_ext_state()
    full = next((x for x in _effective_flood_zones() if x["zone_id"] == zone_id), updated)
    return {"zone": full}


@app.post("/flood/{zone_id}/uturn")
def flood_uturn_cluster(zone_id: str, req: Optional[FloodUturnRequest] = None):
    if zone_id not in alerts_engine.floods:
        raise HTTPException(404, f"unknown flood zone {zone_id}")
    req = req or FloodUturnRequest()
    z = alerts_engine.floods[zone_id]
    if req.lat is not None and req.lon is not None:
        if dist_m(z.lat, z.lon, req.lat, req.lon) > 150.0:
            return {"accepted": False, "message": "Ignored: 180° U-turn > 150m from underpass/flood zone."}
    now = datetime.now(IST)
    n = max(1, min(6, int(req.simulate_count or 1)))
    with _ext_lock:
        cmap = ext_state.setdefault("flood_uturn_clusters", {}).setdefault(zone_id, {})
        for i in range(n):
            dev = req.raw_device_id if (n == 1 and req.raw_device_id) else f"fl-ut-{i}-{now.timestamp():.4f}"
            cmap[_daily_token(dev, now)] = now.isoformat()
        triggered = len(cmap) >= 3
        if triggered:
            ext_state.setdefault("flood_auto_impassable", {})[zone_id] = now.isoformat()
            # Ensure rainfall isn't stuck on dry so alert reads clearly as rain-blocked
            if ext_state.get("rainfall_level") == "dry":
                ext_state["rainfall_level"] = "heavy"
        _save_ext_state()
    full = next((x for x in _effective_flood_zones() if x["zone_id"] == zone_id), None)
    return {
        "accepted": True,
        "zone": full,
        "uturn_cluster_count": len(cmap),
        "auto_blocked": triggered,
        "message": (
            f"3+ U-turn cluster detected within 150m — {z.name} auto-marked IMPASSABLE!"
            if triggered
            else f"180° U-turn logged ({len(cmap)}/3 unique drivers)."
        ),
    }


@app.delete("/flood/zones/{zone_id}")
def delete_flood_zone(zone_id: str):
    with _ext_lock:
        ext_state.get("flood_auto_impassable", {}).pop(zone_id, None)
        ext_state.get("flood_uturn_clusters", {}).pop(zone_id, None)
        ext_state.get("flood_meta", {}).pop(zone_id, None)
        _save_ext_state()
    return {"removed": alerts_engine.delete_flood(zone_id)}


@app.post("/flood/reset-presets")
def reset_flood_presets():
    with _ext_lock:
        ext_state["rainfall_level"] = "dry"
        ext_state["flood_auto_impassable"] = {}
        ext_state["flood_uturn_clusters"] = {}
        ext_state["flood_meta"] = {}
        _save_ext_state()
    alerts_engine.reset_flood_presets()
    _ensure_krcircle_underpass()
    return {"zones": _effective_flood_zones(), "rainfall_level": "dry"}


# ==============================================================================
# B.4 EMERGENCY VEHICLE CORRIDORS (TIERED TRUST + 450m CONE)
# ==============================================================================

@app.get("/emergency/corridors")
def list_emergency_corridors():
    closed, _ = _active_closed_and_warning_gates()
    return {
        "corridors": _enriched_emergency_corridors(closed_crossings=closed),
        "trust_tiers": TRUST_TIERS,
        "time_ist": datetime.now(IST).isoformat(timespec="seconds"),
    }


@app.post("/emergency/corridors")
def create_emergency_corridor(req: EmergencyCreateRequest):
    if len(req.waypoints) < 2:
        raise HTTPException(400, "emergency corridor requires at least 2 waypoints")
    for p in req.waypoints:
        if len(p) < 2 or not in_bbox(p[0], p[1]):
            raise HTTPException(400, "waypoint is outside the Bengaluru bounding box")
    c = alerts_engine.add_corridor(
        req.name, req.waypoints, req.vehicle_type, req.status, req.eta_mins, req.priority_buffer_m
    )
    tk = req.trust_tier if req.trust_tier in TRUST_TIERS else "tier_1"
    with _ext_lock:
        ext_state.setdefault("corridor_trust", {})[c["corridor_id"]] = tk
        _save_ext_state()
    c["trust_tier"] = tk
    c["trust_label"] = TRUST_TIERS[tk]
    return {"corridor": c}


@app.post("/emergency/corridors/{corridor_id}/status")
def update_emergency_status(corridor_id: str, req: EmergencyStatusRequest):
    updated = alerts_engine.set_corridor_status(corridor_id, req.status)
    if updated is None:
        raise HTTPException(404, f"unknown corridor {corridor_id} or invalid status")
    closed, _ = _active_closed_and_warning_gates()
    full = next((c for c in _enriched_emergency_corridors(closed) if c["corridor_id"] == corridor_id), updated)
    return {"corridor": full}


@app.post("/emergency/corridors/{corridor_id}/trust")
def update_emergency_trust(corridor_id: str, req: EmergencyTrustRequest):
    if corridor_id not in alerts_engine.corridors:
        raise HTTPException(404, f"unknown corridor {corridor_id}")
    tk = req.trust_tier if req.trust_tier in TRUST_TIERS else None
    if tk is None:
        raise HTTPException(400, f"Invalid trust_tier. Use one of: {', '.join(TRUST_TIERS.keys())}")
    with _ext_lock:
        ext_state.setdefault("corridor_trust", {})[corridor_id] = tk
        _save_ext_state()
    closed, _ = _active_closed_and_warning_gates()
    full = next((c for c in _enriched_emergency_corridors(closed) if c["corridor_id"] == corridor_id), None)
    return {"corridor": full}


@app.delete("/emergency/corridors/{corridor_id}")
def delete_emergency_corridor(corridor_id: str):
    with _ext_lock:
        ext_state.get("corridor_trust", {}).pop(corridor_id, None)
        _save_ext_state()
    return {"removed": alerts_engine.delete_corridor(corridor_id)}


@app.post("/emergency/reset-presets")
def reset_emergency_presets():
    with _ext_lock:
        ext_state["corridor_trust"] = {"EM001": "tier_1", "EM002": "tier_2", "EM003": "tier_3"}
        _save_ext_state()
    alerts_engine.reset_emergency_presets()
    return {"corridors": _enriched_emergency_corridors()}


# ==============================================================================
# C.1 ACTIVE PARKING FINDER (2W & 4W)
# ==============================================================================

@app.get("/parking/bays")
def list_parking_bays():
    return {"bays": _parking_snapshot(), "time_ist": datetime.now(IST).isoformat(timespec="seconds")}


@app.post("/parking/near")
def find_parking_near(req: ParkingNearRequest):
    if not in_bbox(req.dest_lat, req.dest_lng):
        raise HTTPException(400, "Destination is outside the Bengaluru bounding box")
    vtype = (req.vehicle_type or "4W").strip().upper()
    if vtype not in ("2W", "4W", "BOTH"):
        vtype = "4W"
    rain = (req.rain or ext_state.get("rainfall_level") or "dry").strip().lower()
    if rain not in RAINFALL_LEVELS:
        rain = "dry"
    covered_priority = (vtype == "2W" and rain in ("heavy", "cloudburst"))
    radius_m = max(150.0, min(3000.0, float(req.radius_m or 800.0)))
    drive_speed_kmph = 24.0 if vtype == "2W" else 20.0
    results = []
    for b in _parking_snapshot():
        bt = str(b.get("vehicle_type") or "both").upper()
        if vtype != "BOTH" and bt != "BOTH" and bt != vtype:
            continue
        walk_m = dist_m(req.dest_lat, req.dest_lng, float(b["lat"]), float(b["lng"]))
        if walk_m > radius_m:
            continue
        if req.origin_lat is not None and req.origin_lng is not None:
            drive_m = dist_m(req.origin_lat, req.origin_lng, float(b["lat"]), float(b["lng"])) * 1.25
        else:
            drive_m = walk_m * 1.2
        drive_mins = round(drive_m / 1000.0 / drive_speed_kmph * 60.0, 1)
        occ = float(b["occupancy_pct"])
        circle_mins = 0.5 if occ < 60 else (2.5 if occ <= 85 else 6.0)
        if b["available_slots"] <= 0:
            circle_mins = 12.0
        walk_mins = round(walk_m / 1000.0 / 4.8 * 60.0, 1)
        total_mins = round(drive_mins + circle_mins + walk_mins, 1)
        is_cov = bool(b.get("is_covered", False))
        rain_adj = total_mins
        if covered_priority:
            # Rain-Safe 2W Mode: prioritize covered shelters (explicitly including PK001 & PK003)
            if b.get("id") in ("PK001", "PK003"):
                rain_adj = max(0.5, total_mins - 8.0)
            elif is_cov:
                rain_adj = max(0.5, total_mins - 5.0)
            else:
                rain_adj = total_mins + 7.5
        results.append({
            **b,
            "is_covered": is_cov,
            "walk_distance_m": round(walk_m),
            "drive_mins": drive_mins,
            "circle_mins": circle_mins,
            "walk_mins": walk_mins,
            "total_time_mins": total_mins,
            "rain_priority_score": round(rain_adj, 1),
        })
    results.sort(key=lambda x: (x["rain_priority_score"] if covered_priority else x["total_time_mins"], x["total_time_mins"]))
    grounded_parking = None
    if req.include_grounding:
        grounded_parking = _build_nearby_grounding(
            req.dest_lat,
            req.dest_lng,
            req.dest_name or f"Destination ({req.dest_lat:.4f}, {req.dest_lng:.4f})",
            "covered metro parking, mall basement parking, and paid parking lots" if covered_priority else "public parking, mall parking, metro parking, and paid parking lots",
            vtype,
        )
    return {
        "bays": results,
        "radius_m": radius_m,
        "vehicle_type": vtype,
        "rain_level": rain,
        "covered_shelter_priority": covered_priority,
        "grounded_parking": grounded_parking,
    }


@app.post("/parking/{bay_id}/park")
def park_at_bay(bay_id: str):
    with _ext_lock:
        bay = next((b for b in parking_bays_data if b["id"] == bay_id), None)
        if bay is None:
            raise HTTPException(404, f"unknown parking bay {bay_id}")
        total = max(1, int(bay.get("total_slots", 50)))
        cur_slots = int(round(total * float(bay.get("base_occupancy_pct", 50)) / 100.0))
        new_slots = min(total, cur_slots + 1)
        bay["base_occupancy_pct"] = round(new_slots / total * 100.0, 1)
        ext_state["parking_bays"] = json.loads(json.dumps(parking_bays_data))
        _save_ext_state()
        _atomic_write_json(PARKING_BAYS_PATH, parking_bays_data)
    snap = next(b for b in _parking_snapshot() if b["id"] == bay_id)
    return {"bay": snap, "message": f"Parked at {bay['name']}. Occupancy now {snap['occupancy_pct']}%."}


@app.post("/parking/{bay_id}/depart")
def depart_from_bay(bay_id: str, req: Optional[ParkingDepartRequest] = None):
    req = req or ParkingDepartRequest()
    if req.speed_kmh <= 10.0:
        return {"accepted": False, "message": f"Ignored: departure speed {req.speed_kmh:.1f} km/h <= 10 km/h."}
    with _ext_lock:
        bay = next((b for b in parking_bays_data if b["id"] == bay_id), None)
        if bay is None:
            raise HTTPException(404, f"unknown parking bay {bay_id}")
        total = max(1, int(bay.get("total_slots", 50)))
        cur_slots = int(round(total * float(bay.get("base_occupancy_pct", 50)) / 100.0))
        new_slots = max(0, cur_slots - 1)
        bay["base_occupancy_pct"] = round(new_slots / total * 100.0, 1)
        ext_state["parking_bays"] = json.loads(json.dumps(parking_bays_data))
        _save_ext_state()
        _atomic_write_json(PARKING_BAYS_PATH, parking_bays_data)
    snap = next(b for b in _parking_snapshot() if b["id"] == bay_id)
    return {"accepted": True, "bay": snap, "message": f"Departure (>10 km/h) detected! Occupancy now {snap['occupancy_pct']}%."}


# ==============================================================================
# UNIFIED ROUTE EVALUATION ACROSS ALL LAYERS
# ==============================================================================

@app.post("/route/evaluate")
def evaluate_route(req: RouteEvaluateRequest):
    if len(req.polyline) < 2:
        raise HTTPException(400, "polyline requires at least 2 points")
    crossings = get_osm_crossings(merge=True).get("crossings") or []
    closed, _ = _active_closed_and_warning_gates()
    return alerts_engine.evaluate_route_hazards(
        polyline=req.polyline,
        crossings=crossings,
        closed_crossings=closed,
        pothole_cells=_enriched_hazards(),
        uturn_gaps=_uturn_snapshot_enriched(),
        corridor_radius_m=req.corridor_radius_m,
        mode=req.mode,
    )


@app.post("/route/plan")
def plan_route(req: RoutePlanRequest):
    crossings = get_osm_crossings(merge=True).get("crossings") or []
    closed, _ = _active_closed_and_warning_gates()
    return alerts_engine.plan_route(
        crossings=crossings,
        closed_crossings=closed,
        pothole_cells=_enriched_hazards(),
        uturn_gaps=_uturn_snapshot_enriched(),
        mode=req.mode,
        prefer_detour=req.prefer_detour,
        corridor_radius_m=req.corridor_radius_m,
        candidates=req.candidates,
    )


# ==============================================================================
# A-TO-B DIRECTIONS (ORS IN-GRAPH AVOID_POLYGONS + OSRM AUTO-DETOUR FALLBACK)
# ==============================================================================

_NOMINATIM_UA = "ISRI-Bengaluru-Dashboard/1.0 (smart-road-intelligence)"
_OSRM_BASE = "https://router.project-osrm.org/route/v1"
_ORS_BASE = "https://api.openrouteservice.org/v2/directions"

# ORS numeric maneuver type -> (maneuver.type, maneuver.modifier)
_ORS_STEP_TYPE_MAP = {
    0: ("turn", "left"),
    1: ("turn", "right"),
    2: ("turn", "sharp left"),
    3: ("turn", "sharp right"),
    4: ("turn", "slight left"),
    5: ("turn", "slight right"),
    6: ("continue", "straight"),
    7: ("roundabout", ""),
    8: ("roundabout", ""),
    9: ("turn", "uturn"),
    10: ("arrive", ""),
    11: ("depart", ""),
    12: ("fork", "slight left"),
    13: ("fork", "slight right"),
}


def _normalize_profile(raw: str) -> Tuple[str, str, str]:
    p = (raw or "driving").strip().lower().replace("-", "_")
    if p in ("foot", "walk", "walking", "pedestrian"):
        return ("foot", "foot", "Walk")
    if p in ("two_wheeler", "bike", "motorcycle", "scooter", "cycling", "tw"):
        return ("two_wheeler", "bike", "Two-Wheeler")
    return ("driving", "driving", "Car")


def _map_ors_profile(ui_profile: str) -> str:
    """Map UI travel profile to OpenRouteService profile."""
    if ui_profile == "foot":
        return "foot-walking"
    # Both Car and Two-Wheeler use driving-car; Two-Wheeler receives shorter avoid buffers & shortcut allowance.
    return "driving-car"


def _circle_ring_lnglat(lat: float, lon: float, radius_m: float, sides: int = 8) -> List[List[float]]:
    """Build a closed EPSG:4326 [lng, lat] polygon ring around a point."""
    ring: List[List[float]] = []
    for i in range(sides):
        ang = (2.0 * math.pi * i) / sides
        plat, plon = _offset_latlon(lat, lon, radius_m * math.cos(ang), radius_m * math.sin(ang))
        ring.append([round(plon, 6), round(plat, 6)])
    ring.append(ring[0])
    return ring


def _segment_buffer_ring_lnglat(
    p1: Tuple[float, float],
    p2: Tuple[float, float],
    half_width_m: float = 40.0,
) -> List[List[float]]:
    """Build a closed EPSG:4326 [lng, lat] rectangular corridor buffer ring around a segment."""
    lat1, lon1 = float(p1[0]), float(p1[1])
    lat2, lon2 = float(p2[0]), float(p2[1])
    if dist_m(lat1, lon1, lat2, lon2) < 5.0:
        return _circle_ring_lnglat(lat1, lon1, half_width_m, sides=8)
    brg = _bearing_deg(lat1, lon1, lat2, lon2)
    rad_left = math.radians((brg - 90.0) % 360.0)
    rad_right = math.radians((brg + 90.0) % 360.0)
    rad_fwd = math.radians(brg)
    rad_back = math.radians((brg + 180.0) % 360.0)
    cap = min(half_width_m, 25.0)
    s_lat, s_lon = _offset_latlon(lat1, lon1, cap * math.sin(rad_back), cap * math.cos(rad_back))
    e_lat, e_lon = _offset_latlon(lat2, lon2, cap * math.sin(rad_fwd), cap * math.cos(rad_fwd))
    dx_l, dy_l = half_width_m * math.sin(rad_left), half_width_m * math.cos(rad_left)
    dx_r, dy_r = half_width_m * math.sin(rad_right), half_width_m * math.cos(rad_right)
    c1 = _offset_latlon(s_lat, s_lon, dx_l, dy_l)
    c2 = _offset_latlon(e_lat, e_lon, dx_l, dy_l)
    c3 = _offset_latlon(e_lat, e_lon, dx_r, dy_r)
    c4 = _offset_latlon(s_lat, s_lon, dx_r, dy_r)
    ring = [[round(pt[1], 6), round(pt[0], 6)] for pt in (c1, c2, c3, c4)]
    ring.append(ring[0])
    return ring


def _point_in_ring_lnglat(lat: float, lon: float, ring: List[List[float]]) -> bool:
    """Ray-casting point-in-polygon check for closed [lng, lat] rings."""
    inside = False
    n = len(ring)
    if n < 4:
        return False
    j = n - 1
    for i in range(n):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        intersects = ((yi > lat) != (yj > lat)) and (
            lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi
        )
        if intersects:
            inside = not inside
        j = i
    return inside


def build_avoid_polygons(
    ui_profile: str = "driving",
    closed_gates: Optional[List[dict]] = None,
    floods: Optional[List[dict]] = None,
    emergencies: Optional[List[dict]] = None,
    uturns: Optional[List[dict]] = None,
    origin: Optional[Tuple[float, float]] = None,
    dest: Optional[Tuple[float, float]] = None,
) -> dict:
    """Collect EPSG:4326 GeoJSON MultiPolygon buffers around all hard ISRI obstacles.

    Radii / half-widths:
      - Railway crossing in CLOSED or T-5m WARNING: 80m (60m for Two-Wheeler)
      - Flood / underpass marked IMPASSABLE: 100m (85m for Two-Wheeler)
      - Active Emergency Corridor segment: 40m corridor buffer (25m for Two-Wheeler)
      - U-turn gap marked BARR: 30m (20m for Two-Wheeler)
    """
    is_tw = ui_profile == "two_wheeler"
    r_gate = 60.0 if is_tw else 80.0
    r_flood = 85.0 if is_tw else 100.0
    w_em = 25.0 if is_tw else 40.0
    r_uturn = 20.0 if is_tw else 30.0

    if closed_gates is None:
        closed_gates, _ = _active_closed_and_warning_gates()
    if floods is None:
        floods = _effective_flood_zones()
    if emergencies is None:
        emergencies = _enriched_emergency_corridors(closed_gates)
    if uturns is None:
        uturns = _uturn_snapshot_enriched()

    multi_coords: List[List[List[List[float]]]] = []
    items: List[dict] = []
    skipped_near_endpoints = 0

    def _add_ring(ring: List[List[float]], meta: dict) -> None:
        nonlocal skipped_near_endpoints
        # Skip rings that swallow the exact origin or destination so ORS doesn't fail with point-in-polygon.
        if origin and _point_in_ring_lnglat(origin[0], origin[1], ring):
            skipped_near_endpoints += 1
            return
        if dest and _point_in_ring_lnglat(dest[0], dest[1], ring):
            skipped_near_endpoints += 1
            return
        multi_coords.append([ring])
        items.append({**meta, "geojson": {"type": "Polygon", "coordinates": [ring]}})

    # 1) Railway crossings in CLOSED or T-5m WARNING state (80m radius)
    for cc in closed_gates:
        st = str(cc.get("status") or "CLOSED").upper()
        if not ("CLOSED" in st or "T_MINUS_5" in st or "T-5" in st or "T−5" in st or "WARN" in st):
            continue
        lat, lon = float(cc["lat"]), float(cc["lon"])
        ring = _circle_ring_lnglat(lat, lon, r_gate, sides=8)
        _add_ring(ring, {
            "category": "crossing",
            "crossing_id": str(cc.get("crossing_id", "")),
            "name": cc.get("name", "Level Crossing"),
            "status": st,
            "badge": cc.get("badge") or ("T−5m WARNING" if "5" in st or "WARN" in st else "CLOSED"),
            "is_goods_train": bool(cc.get("is_goods_train", False)),
            "buffer_mins": float(cc.get("buffer_mins") or 6.0),
            "lat": lat,
            "lon": lon,
            "radius_m": r_gate,
        })

    # 2) Flood / underpass zones marked IMPASSABLE (100m radius)
    for fz in floods:
        if str(fz.get("severity") or "").upper() != FloodSeverity.FLOODED_IMPASSABLE.value:
            continue
        lat, lon = float(fz["lat"]), float(fz["lon"])
        ring = _circle_ring_lnglat(lat, lon, r_flood, sides=10)
        _add_ring(ring, {
            "category": "flood",
            "zone_id": str(fz.get("zone_id", "")),
            "name": fz.get("name", "Impassable Flood"),
            "status": "IMPASSABLE",
            "badge": "IMPASSABLE Flood",
            "buffer_mins": float(fz.get("penalty_mins") or IMPASSABLE_DETOUR_PENALTY_MINS),
            "lat": lat,
            "lon": lon,
            "radius_m": r_flood,
        })

    # 3) Active Emergency Corridor segments (40m corridor buffer)
    for em in emergencies:
        if str(em.get("status") or "").upper() != "ACTIVE":
            continue
        wps = em.get("waypoints") or []
        for idx in range(len(wps) - 1):
            a, b = wps[idx], wps[idx + 1]
            ring = _segment_buffer_ring_lnglat((a[0], a[1]), (b[0], b[1]), half_width_m=w_em)
            _add_ring(ring, {
                "category": "emergency",
                "corridor_id": str(em.get("corridor_id", "")),
                "name": em.get("name", "Emergency Corridor"),
                "status": "ACTIVE",
                "badge": f"Emergency ({em.get('vehicle_type', 'AMBULANCE')})",
                "buffer_mins": 15.0,
                "lat": round((float(a[0]) + float(b[0])) / 2.0, 6),
                "lon": round((float(a[1]) + float(b[1])) / 2.0, 6),
                "radius_m": w_em,
            })

    # 4) U-turn gaps marked BARR / BARRICADED (30m radius)
    for g in uturns:
        st_b = str(g.get("status_badge") or g.get("status") or "").upper()
        if st_b not in ("BARR", "BARRICADED"):
            continue
        lat, lon = float(g["lat"]), float(g["lon"])
        ring = _circle_ring_lnglat(lat, lon, r_uturn, sides=8)
        _add_ring(ring, {
            "category": "uturn",
            "gap_id": str(g.get("gap_id", "")),
            "name": g.get("name", "Barricaded U-Turn"),
            "status": "BARR",
            "badge": "BARR U-Turn",
            "buffer_mins": 25.0,
            "lat": lat,
            "lon": lon,
            "radius_m": r_uturn,
        })

    # 5) Rain-Safe 2W Mode: under heavy/cloudburst rainfall, avoid exposed flyovers & flood-watch underpasses
    rain_level = str(ext_state.get("rainfall_level") or "dry").lower()
    if is_tw and rain_level in ("heavy", "cloudburst"):
        for fz in floods:
            sev = str(fz.get("severity") or "").upper()
            is_underpass = bool(fz.get("tunnel")) or "underpass" in str(fz.get("name") or "").lower() or fz.get("elevation_risk") == "high"
            if is_underpass and sev in (FloodSeverity.WATCH.value, FloodSeverity.WATERLOGGED.value):
                lat, lon = float(fz["lat"]), float(fz["lon"])
                ring = _circle_ring_lnglat(lat, lon, 75.0, sides=8)
                _add_ring(ring, {
                    "category": "flood",
                    "zone_id": str(fz.get("zone_id", "")),
                    "name": f"{fz.get('name', 'Underpass')} (2W Rain-Safe)",
                    "status": sev,
                    "badge": f"2W Rain-Safe ({sev})",
                    "buffer_mins": 10.0,
                    "lat": lat,
                    "lon": lon,
                    "radius_m": 75.0,
                })
        for fly in EXPOSED_FLYOVERS_2W:
            lat, lon = float(fly["lat"]), float(fly["lon"])
            ring = _circle_ring_lnglat(lat, lon, 65.0, sides=8)
            _add_ring(ring, {
                "category": "flood",
                "zone_id": fly["id"],
                "name": f"{fly['name']} (Exposed 2W)",
                "status": "RAIN_2W_EXPOSED",
                "badge": "2W Rain-Safe Flyover",
                "buffer_mins": 6.5,
                "lat": lat,
                "lon": lon,
                "radius_m": 65.0,
            })

    return {
        "multi_polygon": {"type": "MultiPolygon", "coordinates": multi_coords},
        "items": items,
        "skipped_near_endpoints": skipped_near_endpoints,
        "counts": {
            "crossing": sum(1 for x in items if x["category"] == "crossing"),
            "flood": sum(1 for x in items if x["category"] == "flood"),
            "emergency": sum(1 for x in items if x["category"] == "emergency"),
            "uturn": sum(1 for x in items if x["category"] == "uturn"),
            "total": len(items),
        },
    }


def _http_get_json(url: str, timeout: int = 10) -> object:
    req = urllib.request.Request(url, headers={"User-Agent": _NOMINATIM_UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return json.loads(raw)


def _http_post_json(url: str, body: dict, headers: Optional[dict] = None, timeout: int = 16) -> object:
    hdrs = {
        "User-Agent": _NOMINATIM_UA,
        "Content-Type": "application/json",
        "Accept": "application/geo+json, application/json",
    }
    if headers:
        hdrs.update(headers)
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return json.loads(raw)


def _fetch_ors_directions(
    ors_profile: str,
    lon1: float,
    lat1: float,
    lon2: float,
    lat2: float,
    multi_polygon: Optional[dict],
    api_key: str,
) -> dict:
    url = f"{_ORS_BASE}/{ors_profile}/geojson"
    payload: dict = {
        "coordinates": [[round(lon1, 6), round(lat1, 6)], [round(lon2, 6), round(lat2, 6)]],
        "alternative_routes": {"share_factor": 0.6, "target_count": 3},
    }
    if multi_polygon and multi_polygon.get("coordinates"):
        payload["options"] = {"avoid_polygons": multi_polygon}
    headers = {"Authorization": api_key}
    try:
        return _http_post_json(url, payload, headers=headers, timeout=16)
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        # If ORS rejects alternative_routes when avoid_polygons constrain the graph, retry single route once.
        if e.code == 400 and "alternative" in err_body.lower():
            payload.pop("alternative_routes", None)
            return _http_post_json(url, payload, headers=headers, timeout=16)
        raise RuntimeError(f"ORS HTTP {e.code}: {err_body[:180] or e.reason}")


def _ors_feature_to_route_dict(feat: dict) -> Optional[dict]:
    """Convert an OpenRouteService GeoJSON Feature to the normalized OSRM-style route dict."""
    geom = feat.get("geometry") or {}
    coords = geom.get("coordinates") or []
    if len(coords) < 2:
        return None
    props = feat.get("properties") or {}
    summary = props.get("summary") or {}
    segments = props.get("segments") or []

    legs = []
    for seg in segments:
        steps_out = []
        named_roads: List[str] = []
        for st in seg.get("steps") or []:
            st_type_code = int(st.get("type", 6)) if st.get("type") is not None else 6
            mtype, mod = _ORS_STEP_TYPE_MAP.get(st_type_code, ("continue", ""))
            name = str(st.get("name") or "").strip()
            if name and name != "-" and name not in named_roads:
                named_roads.append(name)
            wp_idxs = st.get("way_points") or []
            loc = coords[wp_idxs[0]] if (wp_idxs and 0 <= wp_idxs[0] < len(coords)) else None
            steps_out.append({
                "maneuver": {
                    "type": mtype,
                    "modifier": mod,
                    "location": [float(loc[0]), float(loc[1])] if (loc and len(loc) >= 2) else [],
                },
                "name": "" if name == "-" else name,
                "distance": float(st.get("distance") or 0.0),
                "duration": float(st.get("duration") or 0.0),
                "ors_instruction": str(st.get("instruction") or "").strip(),
            })
        leg_summary = ", ".join(named_roads[:2]) if named_roads else ""
        legs.append({
            "summary": leg_summary,
            "distance": float(seg.get("distance") or 0.0),
            "duration": float(seg.get("duration") or 0.0),
            "steps": steps_out,
        })

    return {
        "distance": float(summary.get("distance") or sum(lg["distance"] for lg in legs)),
        "duration": float(summary.get("duration") or sum(lg["duration"] for lg in legs)),
        "geometry": {"type": "LineString", "coordinates": coords},
        "legs": legs,
    }


def _fetch_osrm_routes(osrm_profile: str, lon1: float, lat1: float, lon2: float, lat2: float) -> dict:
    params = "alternatives=true&overview=full&geometries=geojson&steps=true"
    url = f"{_OSRM_BASE}/{osrm_profile}/{lon1:.6f},{lat1:.6f};{lon2:.6f},{lat2:.6f}?{params}"
    return _http_get_json(url, timeout=14)


def _fetch_osrm_via(osrm_profile: str, lon1: float, lat1: float, wlon: float, wlat: float, lon2: float, lat2: float) -> dict:
    params = "alternatives=false&overview=full&geometries=geojson&steps=true"
    url = f"{_OSRM_BASE}/{osrm_profile}/{lon1:.6f},{lat1:.6f};{wlon:.6f},{wlat:.6f};{lon2:.6f},{lat2:.6f}?{params}"
    return _http_get_json(url, timeout=12)


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def _format_osrm_step(step: dict) -> dict:
    man = step.get("maneuver") or {}
    mtype = str(man.get("type") or "continue").lower()
    mod = str(man.get("modifier") or "").lower()
    name = str(step.get("name") or "").strip()
    ref = str(step.get("ref") or "").strip()
    road = name or ref or "the road"

    if mtype == "depart":
        instr = f"Head {mod} on {road}" if mod else f"Depart on {road}"
    elif mtype == "arrive":
        instr = "Arrive at destination" + (f" ({road})" if name else "")
    elif mtype in ("roundabout", "rotary", "roundabout turn"):
        ex = man.get("exit")
        instr = f"Take exit {ex} from roundabout onto {road}" if ex else f"Enter roundabout onto {road}"
    elif mtype == "turn":
        instr = f"Turn {mod} onto {road}" if mod else f"Turn onto {road}"
    elif mtype == "fork":
        instr = f"Keep {mod} onto {road}" if mod else f"Continue onto {road}"
    elif mtype == "merge":
        instr = f"Merge {mod} onto {road}" if mod else f"Merge onto {road}"
    elif mtype in ("on ramp", "off ramp"):
        verb = "Take ramp" if mtype == "on ramp" else "Take exit"
        instr = f"{verb} {mod} onto {road}".replace("  ", " ")
    elif mtype == "new name":
        instr = f"Continue onto {road}"
    else:
        instr = f"Continue {mod} on {road}" if mod else f"Continue on {road}"

    if mod == "uturn" and "u-turn" not in instr.lower():
        instr = f"Make a U-turn onto {road}"

    ors_instr = str(step.get("ors_instruction") or "").strip()
    if ors_instr:
        instr = ors_instr

    loc = man.get("location") or []
    return {
        "instruction": instr,
        "type": mtype,
        "modifier": mod,
        "name": name,
        "distance_m": round(float(step.get("distance") or 0.0)),
        "duration_s": round(float(step.get("duration") or 0.0)),
        "lat": float(loc[1]) if len(loc) >= 2 else None,
        "lon": float(loc[0]) if len(loc) >= 2 else None,
    }


def _polyline_overlap_ratio(poly_a: List[List[float]], poly_b: List[List[float]], tol_m: float = 45.0) -> float:
    """Fraction of sampled points of poly_a lying within tol_m of poly_b."""
    if not poly_a or not poly_b:
        return 0.0
    step = max(1, len(poly_a) // 35)
    pts = poly_a[::step]
    if poly_a[-1] != pts[-1]:
        pts.append(poly_a[-1])
    hits = sum(1 for p in pts if point_to_polyline_m(p[0], p[1], poly_b) <= tol_m)
    return hits / len(pts)


def _dedupe_routes(routes: List[dict], threshold: float = 0.85) -> List[dict]:
    """Deduplicate routes with >85% overlapping geometry, keeping lowest total_eta."""
    ordered = sorted(routes, key=lambda r: (r["total_eta_mins"], r["distance_m"]))
    kept: List[dict] = []
    for cand in ordered:
        is_dup = False
        for k in kept:
            ov = max(
                _polyline_overlap_ratio(cand["polyline"], k["polyline"]),
                _polyline_overlap_ratio(k["polyline"], cand["polyline"]),
            )
            if ov > threshold:
                is_dup = True
                break
        if not is_dup:
            kept.append(cand)
    return kept


def _generate_detour_waypoints(
    origin: Tuple[float, float],
    dest: Tuple[float, float],
    blocker: Tuple[float, float],
) -> List[Tuple[float, float, str]]:
    """Build 3 perpendicular offset waypoints (250m-500m) opposite the rail/flood/emergency blocker."""
    olat, olon = origin
    dlat, dlon = dest
    blat, blon = blocker
    brg = _bearing_deg(olat, olon, dlat, dlon)
    rad_left = math.radians((brg - 90.0) % 360.0)
    rad_right = math.radians((brg + 90.0) % 360.0)
    rad_nw = math.radians(315.0)
    specs = [
        (rad_left, 380.0, "Left Bypass"),
        (rad_right, 380.0, "Right Bypass"),
        (rad_nw, 480.0, "Wide NW Detour"),
    ]
    out = []
    for rad, dist_val, lbl in specs:
        wlat, wlon = _offset_latlon(blat, blon, dist_val * math.sin(rad), dist_val * math.cos(rad))
        if in_bbox(wlat, wlon):
            out.append((round(wlat, 6), round(wlon, 6), lbl))
    return out


def _lane_width_analysis(polyline: List[List[float]], steps: List[dict]) -> dict:
    narrow_hits = []
    for nl in NARROW_LANES:
        d = min((point_to_polyline_m(pt[0], pt[1], polyline) for pt in nl["polyline"]), default=float("inf"))
        if d <= 120.0:
            narrow_hits.append(nl["name"])
    step_narrow = any(
        any(tok in str(s.get("name") or "").lower() for tok in ("galli", "cross", "alley", "lane"))
        for s in steps
    )
    main_count = sum(
        1 for s in steps
        if any(tok in str(s.get("name") or "").lower() for tok in ("road", "rd", "highway", "ring", "chord", "mysore", "magadi", "main"))
    )
    lighting_score = min(100, 55 + main_count * 6 - len(narrow_hits) * 18)
    is_narrow = bool(narrow_hits) or (step_narrow and main_count < 2)
    return {
        "is_narrow": is_narrow,
        "narrow_lanes_hit": narrow_hits,
        "lighting_score": max(20, lighting_score),
    }


def _score_direction_candidate(
    rt: dict,
    cand_id: str,
    is_detour_candidate: bool,
    detour_label: str,
    ui_profile: str,
    target_mode: str,
    cur_ist: datetime,
    crossings: List[dict],
    closed_gates: List[dict],
    hazards: List[dict],
    uturns: List[dict],
    floods: List[dict],
    emergencies: List[dict],
    peak_zones: List[dict],
    radius_m: float,
    live_traffic: Optional[dict] = None,
) -> Optional[dict]:
    coords = (rt.get("geometry") or {}).get("coordinates") or []
    polyline = [[float(p[1]), float(p[0])] for p in coords if len(p) >= 2]
    if len(polyline) < 2:
        return None

    is_night = target_mode == "night"
    is_peak_hr = _is_peak_hour_ist(cur_ist)
    dist_m_val = float(rt.get("distance") or 0.0)
    dist_km = dist_m_val / 1000.0
    raw_dur_mins = float(rt.get("duration") or 0.0) / 60.0

    # Profile-specific realistic Bengaluru base ETA
    if ui_profile == "foot":
        avg_kmh = (dist_km / (raw_dur_mins / 60.0)) if raw_dur_mins > 0 else 0.0
        base_eta = (dist_km / 4.8 * 60.0) if (avg_kmh > 8.5 or avg_kmh < 1.0) else raw_dur_mins
    elif ui_profile == "two_wheeler":
        base_eta = max(1.0, raw_dur_mins * (1.02 if is_night else 0.88))
    else:
        base_eta = max(1.0, raw_dur_mins)

    legs = rt.get("legs") or []
    summary = ", ".join(filter(None, [str(lg.get("summary") or "").strip() for lg in legs]))
    steps_raw = [st for lg in legs for st in (lg.get("steps") or [])]
    steps = [_format_osrm_step(s) for s in steps_raw]

    # 1) Gate penalties (incl. goods train extended buffer)
    hit_closed_gates = []
    hit_crossings = []
    gate_penalty = 0.0
    closed_ids = {str(cc.get("crossing_id", "")) for cc in closed_gates}
    for cc in closed_gates:
        for mid in cc.get("member_ids") or []:
            closed_ids.add(str(mid))
    for c in crossings:
        d = point_to_polyline_m(c["lat"], c["lon"], polyline)
        if d <= radius_m:
            is_cl = str(c.get("id")) in closed_ids
            hit_crossings.append({"id": c.get("id"), "name": c.get("name"), "closed": is_cl, "distance_m": round(d)})
            if is_cl:
                g_match = next((cc for cc in closed_gates if str(cc.get("crossing_id")) == str(c.get("id")) or str(c.get("id")) in [str(m) for m in (cc.get("member_ids") or [])]), None)
                is_g = bool(g_match and g_match.get("is_goods_train"))
                pen = float(g_match.get("buffer_mins") or 14.0) if is_g else 12.0
                gate_penalty += pen
                hit_closed_gates.append({
                    "crossing_id": str(c.get("id")),
                    "name": c.get("name") or f"LC #{c.get('id')}",
                    "lat": c["lat"], "lon": c["lon"],
                    "is_goods_train": is_g,
                    "badge": "Goods Train (Extended Closure)" if is_g else "CLOSED GATE",
                    "penalty_mins": pen,
                })
    # Also check synthetic goods-train crossing even if not matched by OSM id
    for cc in closed_gates:
        if cc.get("is_goods_train") and not any(g["crossing_id"] == str(cc["crossing_id"]) for g in hit_closed_gates):
            if point_to_polyline_m(cc["lat"], cc["lon"], polyline) <= radius_m:
                pen = float(cc.get("buffer_mins") or 14.0)
                gate_penalty += pen
                hit_closed_gates.append({
                    "crossing_id": str(cc["crossing_id"]),
                    "name": cc["name"],
                    "lat": cc["lat"], "lon": cc["lon"],
                    "is_goods_train": True,
                    "badge": cc.get("badge", "Goods Train (Extended Closure)"),
                    "penalty_mins": pen,
                })

    # 2) Flood penalties (rainfall-escalated + 3-U-turn cluster auto-block)
    hit_floods = []
    impassable_floods = []
    flood_penalty = 0.0
    for fz in floods:
        if fz["severity"] == FloodSeverity.CLEARED.value:
            continue
        d = point_to_polyline_m(fz["lat"], fz["lon"], polyline)
        if d <= max(radius_m, float(fz.get("radius_m") or 180.0)):
            if fz["severity"] == FloodSeverity.FLOODED_IMPASSABLE.value:
                fpen = 45.0 if not is_night else 55.0
                impassable_floods.append(fz)
            elif fz["severity"] == FloodSeverity.WATERLOGGED.value:
                fpen = 13.0 if is_night else 6.5
            else:
                fpen = 4.0 if is_night else 2.0
            flood_penalty += fpen
            hit_floods.append({**fz, "distance_m": round(d), "mode_penalty_mins": fpen})

    # 3) Emergency corridor + 450m ±30° cone penalty
    cone_hit = _emergency_cone_hit(polyline, emergencies)
    emergency_penalty = 15.0 if cone_hit else 0.0

    # 4) Peak window penalties (A.3) + insert pre-turn warning steps
    hit_peaks = []
    peak_window_penalty = 0.0
    for pw in peak_zones:
        if not pw.get("active"):
            continue
        d = point_to_polyline_m(pw["lat"], pw["lng"], polyline)
        if d <= float(pw.get("radius_m") or 250.0) + 60.0:
            ex = float(pw.get("extra_mins") or 3.5)
            peak_window_penalty += ex
            hit_peaks.append({
                "id": pw["id"], "name": pw["name"], "category": pw["category"],
                "extra_mins": ex, "lat": pw["lat"], "lng": pw["lng"],
            })
            # Insert pre-turn warning before nearest step
            if steps:
                best_i = 0
                best_sd = float("inf")
                for si, st in enumerate(steps):
                    if st.get("lat") is not None and st.get("lon") is not None:
                        sd = dist_m(pw["lat"], pw["lng"], st["lat"], st["lon"])
                        if sd < best_sd:
                            best_sd = sd
                            best_i = si
                cat_lbl = pw["category"].title()
                steps.insert(best_i, {
                    "instruction": f"⚠ {cat_lbl} Peak Window ahead ({pw['name']}) — expect +{ex:.1f}m slowdown",
                    "type": "warning", "modifier": "", "name": pw["name"],
                    "distance_m": 0, "duration_s": int(ex * 60),
                    "lat": pw["lat"], "lon": pw["lng"], "warning": True,
                })

    # 5) Potholes & speed bumps (B.1 / B.2)
    hit_hazards = []
    hazard_penalty = 0.0
    for h in hazards:
        if h.get("lat") is None or h.get("lon") is None:
            continue
        if h.get("state") not in ("ACTIVE", "WATCH"):
            continue
        d = point_to_polyline_m(h["lat"], h["lon"], polyline)
        if d <= radius_m:
            is_bump = h.get("hazard_type") == "speed_bump"
            if is_night:
                hpen = (3.2 if is_bump else 3.8) if h["state"] == "ACTIVE" else (1.4 if is_bump else 1.8)
            else:
                hpen = 0.5 if h["state"] == "ACTIVE" else 0.0
            hazard_penalty += hpen
            hit_hazards.append({
                "cell_id": h["cell_id"],
                "label": h.get("label") or h["cell_id"],
                "hazard_type": h.get("hazard_type", "pothole"),
                "state": h["state"],
                "display_state": h.get("display_state", h["state"]),
                "lat": h["lat"], "lon": h["lon"],
                "distance_m": round(d),
                "penalty_mins": round(hpen, 1),
            })

    # 6) U-turn median gap dwell penalty + BARR exclusion (A.2)
    hit_uturns = []
    uturn_penalty = 0.0
    uturn_steps = [s for s in steps if s.get("modifier") == "uturn" or "u-turn" in s.get("instruction", "").lower()]
    for g in uturns:
        d = point_to_polyline_m(g["lat"], g["lon"], polyline)
        if d <= 220.0:
            is_barr = g["status"] == "BARRICADED"
            near_turn = any(
                st.get("lat") is not None and dist_m(g["lat"], g["lon"], st["lat"], st["lon"]) <= 180.0
                for st in uturn_steps
            )
            if is_barr:
                uturn_penalty += 25.0
                hit_uturns.append({**g, "penalty_mins": 25.0, "blocked": True})
            elif near_turn or g["status"] == "CONGESTED":
                dwell_s = g["peak_dwell_s"] if is_peak_hr else g["offpeak_dwell_s"]
                upen = round(dwell_s / 60.0, 1)
                uturn_penalty += upen
                hit_uturns.append({**g, "penalty_mins": upen, "blocked": False})

    # 7) A.4 Width-aware Car vs Two-Wheeler + Feature 2: Rain-Safe 2W
    width_info = _lane_width_analysis(polyline, steps)
    width_penalty = 0.0
    if ui_profile == "driving" and width_info["is_narrow"]:
        width_penalty = 6.0
    elif ui_profile == "two_wheeler" and width_info["is_narrow"]:
        base_eta = max(1.0, base_eta - 2.2)  # 2W narrow shortcut time savings

    rain_level = str(ext_state.get("rainfall_level") or "dry").lower()
    rain_safe_2w_active = (ui_profile == "two_wheeler" and rain_level in ("heavy", "cloudburst"))
    rain_2w_flyover_pen = 0.0
    rain_2w_underpass_pen = 0.0
    hit_flyovers_2w: List[dict] = []
    if rain_safe_2w_active:
        for fly in EXPOSED_FLYOVERS_2W:
            df = point_to_polyline_m(fly["lat"], fly["lon"], polyline)
            if df <= max(radius_m, float(fly.get("radius_m") or 150.0)):
                rain_2w_flyover_pen += 6.5
                hit_flyovers_2w.append({"id": fly["id"], "name": fly["name"], "distance_m": round(df)})
        for hf in hit_floods:
            is_underpass = bool(hf.get("tunnel")) or "underpass" in str(hf.get("name") or "").lower() or hf.get("elevation_risk") == "high"
            if is_underpass and hf.get("severity") in (FloodSeverity.WATCH.value, FloodSeverity.WATERLOGGED.value):
                rain_2w_underpass_pen += 8.0 if hf.get("severity") == FloodSeverity.WATERLOGGED.value else 4.5
        flood_penalty += rain_2w_flyover_pen + rain_2w_underpass_pen

    # Smoothness score (0-100)
    active_h = sum(1 for h in hit_hazards if h["state"] == "ACTIVE")
    watch_h = sum(1 for h in hit_hazards if h["state"] == "WATCH")
    roughness = active_h * 14 + watch_h * 6 + len(impassable_floods) * 45 + (len(hit_floods) - len(impassable_floods)) * 14 + len(hit_flyovers_2w) * 12
    if is_night:
        roughness = roughness * 1.2 - (width_info["lighting_score"] - 60) * 0.25
    smoothness_score = max(0, min(100, int(round(100 - max(0.0, roughness)))))

    # 8) TomTom Live Crowd Traffic congestion delay (freeFlowSpeed / currentSpeed)
    traffic_delay_mins = _compute_traffic_delay_mins(live_traffic, base_eta, ui_profile)
    traffic_info = None
    if live_traffic is not None:
        if live_traffic.get("road_closure") and ui_profile != "foot":
            tf_label = f"Live Traffic: Closure (+{traffic_delay_mins:.1f}m)"
        elif traffic_delay_mins >= 0.3:
            tf_label = f"Live Traffic: +{traffic_delay_mins:.1f}m"
        elif live_traffic.get("configured") and live_traffic.get("available"):
            tf_label = "Live Traffic: Clear"
        else:
            tf_label = ""
        traffic_info = {**live_traffic, "delay_mins": traffic_delay_mins, "label": tf_label}

    total_eta = round(
        base_eta + gate_penalty + flood_penalty + emergency_penalty + peak_window_penalty + hazard_penalty + uturn_penalty + width_penalty + traffic_delay_mins,
        1,
    )
    is_blocked = bool(hit_closed_gates) or bool(impassable_floods) or bool(cone_hit) or any(u.get("blocked") for u in hit_uturns) or (bool(live_traffic and live_traffic.get("road_closure")) and ui_profile != "foot")

    blocker_point = None
    if hit_closed_gates:
        blocker_point = (hit_closed_gates[0]["lat"], hit_closed_gates[0]["lon"])
    elif impassable_floods:
        blocker_point = (impassable_floods[0]["lat"], impassable_floods[0]["lon"])
    elif cone_hit:
        c_match = next((c for c in emergencies if c["corridor_id"] == cone_hit["corridor_id"]), None)
        if c_match and c_match.get("waypoints"):
            mid = c_match["waypoints"][len(c_match["waypoints"]) // 2]
            blocker_point = (mid[0], mid[1])

    route_name = detour_label if (is_detour_candidate and detour_label) else (f"via {summary}" if summary else f"Option {cand_id}")
    return {
        "id": cand_id,
        "name": route_name,
        "is_detour_candidate": is_detour_candidate,
        "distance_m": round(dist_m_val),
        "distance_km": round(dist_km, 2),
        "base_mins": round(base_eta, 1),
        "total_eta_mins": total_eta,
        "is_blocked": is_blocked,
        "blocker_point": blocker_point,
        "polyline": polyline,
        "steps": steps,
        "penalties": {
            "gate_penalty": round(gate_penalty, 1),
            "flood_penalty": round(flood_penalty, 1),
            "emergency_penalty": round(emergency_penalty, 1),
            "peak_window_penalty": round(peak_window_penalty, 1),
            "hazard_penalty": round(hazard_penalty, 1),
            "uturn_penalty": round(uturn_penalty, 1),
            "width_penalty": round(width_penalty, 1),
            "traffic_penalty": round(traffic_delay_mins, 1),
            "rain_2w_flyover_penalty": round(rain_2w_flyover_pen, 1),
            "rain_2w_underpass_penalty": round(rain_2w_underpass_pen, 1),
        },
        "rain_safe_2w": {
            "active": rain_safe_2w_active,
            "rain_level": rain_level,
            "flyovers_penalized": hit_flyovers_2w,
            "extra_penalty_mins": round(rain_2w_flyover_pen + rain_2w_underpass_pen, 1),
            "early_voice_offset_m": 300 if rain_safe_2w_active else 0,
        },
        "width_info": width_info,
        "live_traffic": traffic_info,
        "emergency_cone_hit": cone_hit,
        "evaluation": {
            "travel_mode": target_mode,
            "recommendation": "DETOUR_AUTO" if is_blocked else ("NIGHT_SMOOTH" if is_night else "ROUTE_CLEAR"),
            "total_risk_mins": round(total_eta - base_eta, 1),
            "closed_penalty_mins": round(gate_penalty, 1),
            "flood_penalty_mins": round(flood_penalty, 1),
            "hazard_penalty_mins": round(hazard_penalty, 1),
            "uturn_penalty_mins": round(uturn_penalty, 1),
            "traffic_penalty_mins": round(traffic_delay_mins, 1),
            "impassable_flood_count": len(impassable_floods),
            "closed_crossing_count": len(hit_closed_gates),
            "smoothness_score": smoothness_score,
            "lighting_score": width_info["lighting_score"],
            "crossings": hit_crossings,
            "closed_gates": hit_closed_gates,
            "hazards": hit_hazards,
            "uturns": hit_uturns,
            "floods": hit_floods,
            "peak_windows": hit_peaks,
            "emergency_corridors": [cone_hit] if cone_hit else [],
            "live_traffic": traffic_info,
        },
    }


def _build_badges_v2(r: dict, ui_profile: str, is_night: bool, car_eta_ref: Optional[float]) -> List[dict]:
    ev = r["evaluation"]
    badges: List[dict] = []
    if r.get("is_blocked"):
        if ev["closed_crossing_count"] > 0:
            badges.append({"label": "Gate-Blocked / Alt", "kind": "danger"})
        elif ev["impassable_flood_count"] > 0:
            badges.append({"label": "Flood-Blocked / Alt", "kind": "danger"})
        elif r.get("emergency_cone_hit"):
            badges.append({"label": "Emergency-Blocked / Alt", "kind": "rose"})
        else:
            badges.append({"label": "BARR U-Turn / Alt", "kind": "danger"})
    elif r.get("is_best"):
        badges.append({"label": "BEST", "kind": "ok"})

    for cg in ev.get("closed_gates") or []:
        if cg.get("is_goods_train"):
            badges.append({"label": "Goods Train (Extended Closure)", "kind": "danger"})
            break

    if ev["impassable_flood_count"] > 0:
        badges.append({"label": f"IMPASSABLE Flood ({ev['impassable_flood_count']})", "kind": "danger"})
    elif ev.get("floods"):
        badges.append({"label": f"{len(ev['floods'])} Flood (+{r['penalties']['flood_penalty']}m)", "kind": "warn"})

    for pw in ev.get("peak_windows") or []:
        badges.append({"label": f"{pw['category'].title()} Peak (+{pw['extra_mins']:.1f}m)", "kind": "warn"})

    active_h = sum(1 for h in ev.get("hazards") or [] if h.get("state") == "ACTIVE")
    watch_h = sum(1 for h in ev.get("hazards") or [] if h.get("state") == "WATCH")
    if active_h > 0:
        badges.append({"label": f"{active_h} ACTIVE pothole/bump", "kind": "danger"})
    elif watch_h > 0:
        badges.append({"label": f"{watch_h} WATCH hazard", "kind": "warn"})

    if any(u.get("blocked") for u in ev.get("uturns") or []):
        badges.append({"label": "BARR U-Turn", "kind": "danger"})
    elif r["penalties"]["uturn_penalty"] > 0:
        badges.append({"label": f"U-Turn +{r['penalties']['uturn_penalty']}m", "kind": "warn"})

    if r.get("emergency_cone_hit"):
        badges.append({"label": "Emergency Cone", "kind": "rose"})

    # TomTom Live Crowd Traffic badge
    lt = r.get("live_traffic") or {}
    if lt.get("configured") and lt.get("available") and ui_profile != "foot":
        td = float(lt.get("delay_mins") or 0.0)
        if lt.get("road_closure"):
            badges.append({"label": f"Live Traffic: Closure (+{td:.1f}m)", "kind": "danger"})
        elif td >= 3.0:
            badges.append({"label": f"Live Traffic: +{td:.1f}m", "kind": "danger"})
        elif td >= 0.3:
            badges.append({"label": f"Live Traffic: +{td:.1f}m", "kind": "warn"})
        else:
            badges.append({"label": "Live Traffic: Clear", "kind": "ok"})

    # A.4 Width-aware badges
    if ui_profile == "driving" and not r["width_info"]["is_narrow"]:
        badges.append({"label": "Car-Safe Width", "kind": "slate"})
    elif ui_profile == "two_wheeler" and r["width_info"]["is_narrow"] and car_eta_ref is not None:
        saved = max(1.0, round(car_eta_ref - r["total_eta_mins"], 1))
        badges.append({"label": f"2W Shortcut Saved {saved:.1f} min", "kind": "ok"})

    rs2w = r.get("rain_safe_2w") or {}
    if rs2w.get("active"):
        if rs2w.get("extra_penalty_mins", 0.0) > 0:
            badges.append({"label": f"Rain-Safe 2W (+{rs2w['extra_penalty_mins']:.1f}m)", "kind": "warn"})
        else:
            badges.append({"label": "Rain-Safe 2W", "kind": "ok"})

    if is_night and not r.get("is_blocked") and ev["smoothness_score"] >= 80:
        badges.append({"label": "Night Smooth", "kind": "night"})
    if not badges:
        badges.append({"label": "Clear Road", "kind": "ok"})
    return badges


@app.get("/geocode/search")
def geocode_search(
    q: str = Query(..., min_length=2, max_length=140),
    limit: int = Query(6, ge=1, le=10),
    ground: bool = Query(False),
):
    query = q.strip()
    if len(query) < 2:
        return {"results": []}
    qs = urllib.parse.urlencode({
        "q": query, "format": "jsonv2", "addressdetails": 1, "limit": limit,
        "countrycodes": "in", "viewbox": "77.45,13.15,77.78,12.83", "bounded": 1,
    })
    try:
        data = _http_get_json(f"https://nominatim.openstreetmap.org/search?{qs}", timeout=8)
    except Exception as e:
        raise HTTPException(502, f"Nominatim search failed: {e}")

    results = []
    if isinstance(data, list):
        for item in data:
            try:
                lat, lon = float(item["lat"]), float(item["lon"])
            except (KeyError, ValueError, TypeError):
                continue
            if not in_bbox(lat, lon):
                continue
            display = str(item.get("display_name") or item.get("name") or "")
            short = str(item.get("name") or display.split(",")[0]).strip()
            results.append({"name": short, "display_name": display, "lat": lat, "lon": lon, "type": str(item.get("type") or "place")})

    grounding = None
    if ground:
        anchor_lat = results[0]["lat"] if results else 12.9616
        anchor_lon = results[0]["lon"] if results else 77.5846
        grounding = _call_gemini_maps_grounding(
            f"Verify real Bengaluru place '{query}' with its Google Maps name and road/neighbourhood.",
            anchor_lat,
            anchor_lon,
            cache_kind="search",
            cache_key_str=query,
        )
        gm_places = grounding.get("places") or []
        if results and gm_places:
            results[0]["google_maps_url"] = gm_places[0].get("url")
            results[0]["google_maps_name"] = gm_places[0].get("name")
            results[0]["grounded"] = True
        elif not results and gm_places:
            for gp in gm_places[:2]:
                if gp.get("name") and gp["name"] != "Google Maps Place":
                    for cand in _nominatim_place_coords(f"{gp['name']}, Bengaluru", limit=2):
                        results.append({
                            **cand,
                            "google_maps_url": gp.get("url"),
                            "google_maps_name": gp.get("name"),
                            "grounded": True,
                        })
                    if results:
                        break
    return {"results": results, "query": query, "grounding": grounding}


@app.get("/geocode/reverse")
def geocode_reverse(lat: float = Query(...), lon: float = Query(...)):
    if not in_bbox(lat, lon):
        raise HTTPException(400, "Coordinates are outside the Bengaluru bounding box")
    qs = urllib.parse.urlencode({"lat": f"{lat:.6f}", "lon": f"{lon:.6f}", "format": "jsonv2", "zoom": 17})
    try:
        data = _http_get_json(f"https://nominatim.openstreetmap.org/reverse?{qs}", timeout=8)
        if isinstance(data, dict):
            name = str(data.get("name") or "").strip()
            display = str(data.get("display_name") or f"{lat:.4f}, {lon:.4f}")
            short = name or ", ".join(p.strip() for p in display.split(",")[:2])
            return {"name": short, "display_name": display, "lat": lat, "lon": lon}
    except Exception:
        pass
    return {"name": "My Location", "display_name": f"{lat:.5f}, {lon:.5f}", "lat": lat, "lon": lon}


@app.post("/route/directions")
def route_directions(req: DirectionsRequest):
    """True in-graph ORS avoid_polygons routing with automatic OSRM + auto-detour fallback."""
    if not in_bbox(req.origin_lat, req.origin_lon):
        raise HTTPException(400, "Origin is outside the Bengaluru bounding box")
    if not in_bbox(req.dest_lat, req.dest_lon):
        raise HTTPException(400, "Destination is outside the Bengaluru bounding box")
    if _haversine_km(req.origin_lat, req.origin_lon, req.dest_lat, req.dest_lon) < 0.02:
        raise HTTPException(400, "Origin and destination are too close together")

    ui_profile, osrm_profile, profile_label = _normalize_profile(req.profile)
    ors_profile = _map_ors_profile(ui_profile)
    cur_ist = _parse_clock_override(req.clock_override)
    is_night = _is_night_for_mode(req.mode, cur_ist)
    eff_mode = "night" if is_night else "day"

    crossings = get_osm_crossings(merge=True).get("crossings") or []
    closed_gates, _ = _active_closed_and_warning_gates()
    hazards = _enriched_hazards()
    uturns = _uturn_snapshot_enriched()
    floods = _effective_flood_zones(cur_ist)
    emergencies = _enriched_emergency_corridors(closed_gates)
    peak_zones = _evaluate_peak_windows(cur_ist)
    radius_m = max(50.0, min(1000.0, float(req.corridor_radius_m)))

    # Build unified GeoJSON MultiPolygon avoid zones (gates 80m, floods 100m, emergency 40m, BARR U-turns 30m)
    avoid_bundle = build_avoid_polygons(
        ui_profile=ui_profile,
        closed_gates=closed_gates,
        floods=floods,
        emergencies=emergencies,
        uturns=uturns,
        origin=(req.origin_lat, req.origin_lon),
        dest=(req.dest_lat, req.dest_lon),
    )
    avoid_polys = avoid_bundle["items"]
    avoid_multi_poly = avoid_bundle["multi_polygon"]

    ors_key = os.getenv("ORS_API_KEY", "").strip()
    routing_engine = "osrm_fallback"
    ors_fallback_reason = ""
    profile_used = osrm_profile
    routes_raw: List[dict] = []

    if ors_key:
        try:
            ors_geojson = _fetch_ors_directions(
                ors_profile=ors_profile,
                lon1=req.origin_lon,
                lat1=req.origin_lat,
                lon2=req.dest_lon,
                lat2=req.dest_lat,
                multi_polygon=avoid_multi_poly,
                api_key=ors_key,
            )
            feats = ors_geojson.get("features") if isinstance(ors_geojson, dict) else None
            converted = [r for r in (_ors_feature_to_route_dict(f) for f in (feats or [])) if r is not None]
            if converted:
                routes_raw = converted[:3]
                routing_engine = "ors_avoid_polygons"
                profile_used = ors_profile
            else:
                ors_fallback_reason = "ORS returned no routes for avoid_polygons constraints"
        except Exception as e:
            ors_fallback_reason = str(e)
    else:
        ors_fallback_reason = "ORS_API_KEY not set"

    # Automatic fallback to existing OSRM routing if ORS_API_KEY is unset or ORS fails
    osrm_used = osrm_profile
    if not routes_raw:
        try:
            payload = _fetch_osrm_routes(osrm_profile, req.origin_lon, req.origin_lat, req.dest_lon, req.dest_lat)
            routes_raw = (payload.get("routes") if isinstance(payload, dict) else None) or []
            if not routes_raw and osrm_profile != "driving":
                osrm_used = "driving"
                payload = _fetch_osrm_routes("driving", req.origin_lon, req.origin_lat, req.dest_lon, req.dest_lat)
                routes_raw = (payload.get("routes") if isinstance(payload, dict) else None) or []
            profile_used = osrm_used
        except Exception as e:
            raise HTTPException(502, f"Routing service unavailable (ORS fallback={ors_fallback_reason}; OSRM={e})")
    if not routes_raw:
        raise HTTPException(404, "No road route found between the selected points")

    # Cache sampled TomTom live traffic once per candidate route ID to protect free monthly quota
    traffic_by_cid: Dict[str, dict] = {}
    def _get_cand_traffic(rt: dict, cid: str) -> dict:
        if cid not in traffic_by_cid:
            coords = (rt.get("geometry") or {}).get("coordinates") or []
            poly = [[float(p[1]), float(p[0])] for p in coords if len(p) >= 2]
            traffic_by_cid[cid] = _sample_route_traffic(poly, max_samples=3)
        return traffic_by_cid[cid]

    def _score_set(raw_list: List[Tuple[dict, str, bool, str]], target_mode: str, prof: str) -> List[dict]:
        items = []
        for rt, cid, is_det, d_lbl in raw_list:
            lt_data = _get_cand_traffic(rt, cid)
            sc = _score_direction_candidate(
                rt, cid, is_det, d_lbl, prof, target_mode, cur_ist,
                crossings, closed_gates, hazards, uturns, floods, emergencies, peak_zones, radius_m,
                live_traffic=lt_data,
            )
            if sc is not None:
                items.append(sc)
        return items

    id_prefix = "ors" if routing_engine == "ors_avoid_polygons" else "osrm"
    raw_pool: List[Tuple[dict, str, bool, str]] = [
        (rt, f"{id_prefix}_{idx}", False, "") for idx, rt in enumerate(routes_raw[:3])
    ]

    initial_scored = _score_set(raw_pool, eff_mode, ui_profile)
    if not initial_scored:
        raise HTTPException(404, "No valid route geometries returned by routing engine")

    # Bug Fix #0 auto-detour rerouting applies on OSRM fallback (ORS already routes around avoid_polygons in-graph)
    auto_detour_triggered = False
    detour_waypoints_used = []
    if routing_engine != "ors_avoid_polygons" and all(r["is_blocked"] for r in initial_scored):
        blocker = next((r["blocker_point"] for r in initial_scored if r["blocker_point"]), None)
        if blocker is None:
            blocker = ((req.origin_lat + req.dest_lat) / 2.0, (req.origin_lon + req.dest_lon) / 2.0)
        wps = _generate_detour_waypoints((req.origin_lat, req.origin_lon), (req.dest_lat, req.dest_lon), blocker)
        for wi, (wlat, wlon, wlbl) in enumerate(wps):
            detour_waypoints_used.append({"lat": wlat, "lon": wlon, "label": wlbl})
            try:
                wp_resp = _fetch_osrm_via(osrm_used, req.origin_lon, req.origin_lat, wlon, wlat, req.dest_lon, req.dest_lat)
                for rt in (wp_resp.get("routes") or [])[:1]:
                    raw_pool.append((rt, f"detour_{wi}", True, f"Auto-Detour ({wlbl})"))
                    auto_detour_triggered = True
            except Exception:
                continue

    # Re-score ALL candidates (original + detour), dedupe >85% overlap, sort strictly by total_eta
    all_active = _dedupe_routes(_score_set(raw_pool, eff_mode, ui_profile), threshold=0.85)
    all_day = _dedupe_routes(_score_set(raw_pool, "day", ui_profile), threshold=0.85)
    all_night = _dedupe_routes(_score_set(raw_pool, "night", ui_profile), threshold=0.85)
    car_comp = _dedupe_routes(_score_set(raw_pool, eff_mode, "driving"), threshold=0.85)
    tw_comp = _dedupe_routes(_score_set(raw_pool, eff_mode, "two_wheeler"), threshold=0.85)

    # B.2 Smoothness-First Night Route: allow up to +2.0m base ETA trade for lower hazard density / better lighting
    day_fastest = all_day[0] if all_day else all_active[0]
    night_best = all_night[0] if all_night else all_active[0]
    if is_night and len(all_active) > 1:
        clear_cands = [r for r in all_active if not r["is_blocked"]]
        if clear_cands:
            min_base = min(c["base_mins"] for c in clear_cands)
            smooth_pool = [c for c in clear_cands if c["base_mins"] <= min_base + 2.0]
            if smooth_pool:
                smooth_pool.sort(key=lambda c: (-c["evaluation"]["smoothness_score"], -c["evaluation"]["lighting_score"], c["total_eta_mins"]))
                night_best = smooth_pool[0]

    # Strict sort by total_eta; promote lowest total_eta clear route to BEST
    all_active.sort(key=lambda r: r["total_eta_mins"])
    clear_routes = [r for r in all_active if not r["is_blocked"]]
    if clear_routes:
        selected = clear_routes[0]
        if is_night and night_best and not night_best["is_blocked"] and night_best["evaluation"]["smoothness_score"] > selected["evaluation"]["smoothness_score"]:
            selected = night_best
    else:
        selected = all_active[0]

    # Move selected to front while keeping remaining sorted by total_eta
    ordered = [selected] + [r for r in all_active if r["id"] != selected["id"]]
    ordered = ordered[:4]

    car_eta_ref = car_comp[0]["total_eta_mins"] if car_comp else None
    tw_eta_ref = tw_comp[0]["total_eta_mins"] if tw_comp else None

    for r in ordered:
        r["is_best"] = (r["id"] == selected["id"])
        r["badges"] = _build_badges_v2(r, ui_profile, is_night, car_eta_ref)
        r.pop("blocker_point", None)

    night_differs = (day_fastest["id"] != night_best["id"])
    flood_detour_triggered = any(r["evaluation"]["impassable_flood_count"] > 0 for r in ordered) and selected["evaluation"]["impassable_flood_count"] == 0
    cone_alert = selected.get("emergency_cone_hit") or next((r["emergency_cone_hit"] for r in ordered if r.get("emergency_cone_hit")), None)

    reasons = []
    if routing_engine == "ors_avoid_polygons":
        reasons.append(
            f"ORS in-graph routing active ({avoid_bundle['counts']['total']} avoid polygon(s): "
            f"{avoid_bundle['counts']['crossing']} gate, {avoid_bundle['counts']['flood']} flood, "
            f"{avoid_bundle['counts']['emergency']} emergency, {avoid_bundle['counts']['uturn']} BARR U-turn)."
        )
    elif auto_detour_triggered:
        reasons.append("OSRM fallback + auto-detour triggered: generated perpendicular bypass waypoints around blocked obstacle.")
    elif flood_detour_triggered:
        reasons.append("Flood detour active: avoided IMPASSABLE waterlogging.")
    if is_night and night_differs:
        reasons.append(f"Night Smoothness-First picked {night_best['name']} (Smooth {night_best['evaluation']['smoothness_score']}/100) over Day Fastest.")
    elif is_night:
        reasons.append("Night Smoothness-First active (trading up to +2m for fewer potholes & better lighting).")
    if selected["evaluation"]["peak_windows"]:
        reasons.append(f"{len(selected['evaluation']['peak_windows'])} active peak window zone(s) on route.")
    sel_traffic = selected.get("live_traffic") or {}
    if sel_traffic.get("configured") and sel_traffic.get("available") and ui_profile != "foot":
        if sel_traffic.get("road_closure"):
            reasons.append(f"Live traffic reports a road closure (+{sel_traffic.get('delay_mins', 0):.1f}m).")
        elif float(sel_traffic.get("delay_mins") or 0.0) >= 0.3:
            reasons.append(f"Live traffic delay +{sel_traffic['delay_mins']:.1f}m (ratio {sel_traffic.get('avg_ratio', 1.0):.2f}x).")
    if not reasons:
        reasons.append(f"Lowest total_eta {eff_mode} {profile_label.lower()} route selected.")

    maps_grounding = _build_route_grounding(
        req.origin_lat,
        req.origin_lon,
        req.dest_lat,
        req.dest_lon,
        req.origin_name,
        req.dest_name,
        ui_profile,
    )

    metro_comparison = _compute_last_mile_metro(
        req.origin_lat,
        req.origin_lon,
        req.dest_lat,
        req.dest_lon,
        ui_profile=ui_profile,
        full_drive_eta_mins=selected["total_eta_mins"],
        delay_mins=selected["evaluation"]["total_risk_mins"],
        threshold_mins=req.metro_threshold_mins,
    )

    return {
        "evaluated_at": cur_ist.isoformat(timespec="seconds"),
        "clock_ist": cur_ist.strftime("%H:%M IST (%a)"),
        "routing_engine": routing_engine,
        "ors_fallback_reason": ors_fallback_reason,
        "ors_profile": ors_profile,
        "tomtom_configured": bool(_tomtom_key()),
        "gemini_maps_grounding_configured": bool(_gemini_key()),
        "maps_grounding": maps_grounding,
        "live_traffic_summary": sel_traffic,
        "profile": ui_profile,
        "profile_label": profile_label,
        "osrm_profile_used": profile_used,
        "requested_mode": (req.mode or "auto").lower(),
        "effective_mode": eff_mode,
        "is_night_ist": is_night,
        "rain_level": str(ext_state.get("rainfall_level") or "dry").lower(),
        "rain_safe_2w": selected.get("rain_safe_2w"),
        "metro_comparison": metro_comparison,
        "auto_detour_triggered": auto_detour_triggered,
        "detour_waypoints_used": detour_waypoints_used,
        "avoid_polygons": avoid_polys,
        "avoid_multi_polygon": avoid_multi_poly,
        "avoid_counts": avoid_bundle["counts"],
        "flood_detour_triggered": flood_detour_triggered,
        "night_differs_from_day": night_differs,
        "day_vs_night": {
            "day_fastest": {"id": day_fastest["id"], "name": day_fastest["name"], "total_eta_mins": day_fastest["total_eta_mins"], "base_mins": day_fastest["base_mins"], "smoothness": day_fastest["evaluation"]["smoothness_score"]},
            "night_smooth": {"id": night_best["id"], "name": night_best["name"], "total_eta_mins": night_best["total_eta_mins"], "base_mins": night_best["base_mins"], "smoothness": night_best["evaluation"]["smoothness_score"]},
        },
        "width_comparison": {
            "car_eta_mins": car_eta_ref,
            "two_wheeler_eta_mins": tw_eta_ref,
            "saved_mins": round(car_eta_ref - tw_eta_ref, 1) if (car_eta_ref is not None and tw_eta_ref is not None) else 0.0,
        },
        "emergency_cone_alert": cone_alert,
        "origin": {"name": req.origin_name.strip() or f"{req.origin_lat:.4f}, {req.origin_lon:.4f}", "lat": req.origin_lat, "lon": req.origin_lon},
        "destination": {"name": req.dest_name.strip() or f"{req.dest_lat:.4f}, {req.dest_lon:.4f}", "lat": req.dest_lat, "lon": req.dest_lon},
        "selected_id": selected["id"],
        "selected": selected,
        "reason": " ".join(reasons),
        "routes": ordered,
    }


# ==============================================================================
# FEATURE 1, 4, 5: LEAVE NOW ADVISOR, NAMMA METRO LAST-MILE, FAVORITE CORRIDORS
# ==============================================================================

def _corridor_line_points(olat: float, olng: float, dlat: float, dlng: float) -> List[List[float]]:
    return [[olat, olng], [(olat + dlat) / 2.0, (olng + dlng) / 2.0], [dlat, dlng]]


def _cached_corridor_traffic_ratio(olat: float, olng: float, dlat: float, dlng: float) -> float:
    """Use cached TomTom segment samples along the corridor without burning monthly quota."""
    mid_lat, mid_lng = (olat + dlat) / 2.0, (olng + dlng) / 2.0
    if _tomtom_key():
        seg = _fetch_tomtom_segment(mid_lat, mid_lng)
        if seg and seg.get("available"):
            cur = float(seg.get("currentSpeed") or 0.0)
            ff = float(seg.get("freeFlowSpeed") or 0.0)
            if cur > 0 and ff > 0:
                return max(1.0, min(3.2, ff / cur))
    return 1.0


def _compute_last_mile_metro(
    origin_lat: float,
    origin_lon: float,
    dest_lat: float,
    dest_lon: float,
    ui_profile: str,
    full_drive_eta_mins: float,
    delay_mins: float = 0.0,
    threshold_mins: float = 22.0,
) -> dict:
    """Compute Drive-to-Metro + Namma Metro Purple Line ETA vs Full Drive ETA."""
    bays_by_id = {b["id"]: b for b in _parking_snapshot()}
    anchor_stations = [s for s in METRO_PURPLE_STATIONS if s.get("bay_id") in bays_by_id and s["bay_id"] in ("PK001", "PK003", "PK008", "PK014")]
    if not anchor_stations:
        anchor_stations = METRO_PURPLE_STATIONS

    board = min(anchor_stations, key=lambda s: dist_m(origin_lat, origin_lon, s["lat"], s["lng"]))
    alight = min(METRO_PURPLE_STATIONS, key=lambda s: dist_m(dest_lat, dest_lon, s["lat"], s["lng"]))

    bay = bays_by_id.get(board.get("bay_id") or "")
    drive_km = max(0.2, (_haversine_km(origin_lat, origin_lon, board["lat"], board["lng"]) * 1.25))
    drive_speed = 25.0 if ui_profile == "two_wheeler" else 20.0
    drive_to_metro_mins = round((drive_km / drive_speed) * 60.0, 1)

    occ_pct = float(bay["occupancy_pct"]) if bay else 55.0
    circle_mins = 0.5 if occ_pct < 60 else (2.0 if occ_pct <= 85 else 5.0)
    hops = abs(int(alight["line_idx"]) - int(board["line_idx"]))
    metro_wait_mins = 3.5 if hops > 0 else 0.0
    metro_ride_mins = round(hops * 2.2, 1)

    last_mile_km = max(0.1, _haversine_km(alight["lat"], alight["lng"], dest_lat, dest_lon) * 1.2)
    last_mile_mins = round((last_mile_km / 4.8) * 60.0, 1) if last_mile_km <= 1.2 else round((last_mile_km / 18.0) * 60.0 + 2.0, 1)
    combo_eta_mins = round(drive_to_metro_mins + circle_mins + metro_wait_mins + metro_ride_mins + last_mile_mins, 1)

    triggered = (ui_profile != "foot") and (full_drive_eta_mins >= threshold_mins or delay_mins >= 8.0) and hops >= 1 and board["name"] != alight["name"]
    saved_mins = round(full_drive_eta_mins - combo_eta_mins, 1)
    return {
        "available": True,
        "recommended": bool(triggered and saved_mins > 0.5),
        "threshold_triggered": bool(triggered),
        "threshold_mins": round(threshold_mins, 1),
        "full_drive_eta_mins": round(full_drive_eta_mins, 1),
        "combo_eta_mins": combo_eta_mins,
        "saved_mins": saved_mins,
        "board_station": board["name"],
        "alight_station": alight["name"],
        "hops": hops,
        "drive_to_metro_mins": drive_to_metro_mins,
        "parking_circle_mins": circle_mins,
        "metro_train_mins": round(metro_wait_mins + metro_ride_mins, 1),
        "last_mile_mins": last_mile_mins,
        "bay": {
            "id": bay["id"] if bay else None,
            "name": bay["name"] if bay else f"{board['name']} Park & Ride",
            "lat": bay["lat"] if bay else board["lat"],
            "lng": bay["lng"] if bay else board["lng"],
            "occupancy_pct": occ_pct,
            "available_slots": bay["available_slots"] if bay else 40,
            "total_slots": bay["total_slots"] if bay else 100,
        },
    }


@app.get("/metro/last-mile")
def metro_last_mile(
    origin_lat: float = Query(..., ge=12.75, le=13.25),
    origin_lng: float = Query(..., ge=77.38, le=77.85),
    dest_lat: float = Query(..., ge=12.75, le=13.25),
    dest_lng: float = Query(..., ge=77.38, le=77.85),
    mode: str = Query("car"),
    full_eta_mins: Optional[float] = Query(None),
    delay_mins: float = Query(0.0),
    threshold_mins: float = Query(22.0),
):
    ui_profile = "two_wheeler" if mode.strip().lower() in ("2w", "two_wheeler", "bike") else ("foot" if mode.strip().lower() in ("walk", "foot") else "driving")
    if full_eta_mins is None:
        dist_km = _haversine_km(origin_lat, origin_lng, dest_lat, dest_lng) * 1.28
        spd = 25.0 if ui_profile == "two_wheeler" else 20.0
        full_eta_mins = round((dist_km / spd) * 60.0 + delay_mins, 1)
    return _compute_last_mile_metro(
        origin_lat, origin_lng, dest_lat, dest_lng,
        ui_profile=ui_profile,
        full_drive_eta_mins=float(full_eta_mins),
        delay_mins=float(delay_mins),
        threshold_mins=float(threshold_mins),
    )


def _evaluate_leave_now_slots(
    origin_lat: float,
    origin_lng: float,
    dest_lat: float,
    dest_lng: float,
    mode: str = "car",
    rain: Optional[str] = None,
    clock_override: Optional[str] = None,
) -> dict:
    cur_ist = _parse_clock_override(clock_override)
    ui_profile = "two_wheeler" if str(mode).strip().lower() in ("2w", "two_wheeler", "bike") else ("foot" if str(mode).strip().lower() in ("walk", "foot") else "driving")
    rain_lvl = (rain or str(ext_state.get("rainfall_level") or "dry")).strip().lower()
    if rain_lvl not in RAINFALL_LEVELS:
        rain_lvl = "dry"

    corr_poly = _corridor_line_points(origin_lat, origin_lng, dest_lat, dest_lng)
    dist_km = max(0.3, _haversine_km(origin_lat, origin_lng, dest_lat, dest_lng) * 1.28)
    speed_kmh = 4.8 if ui_profile == "foot" else (26.0 if ui_profile == "two_wheeler" else 21.0)
    base_mins = round((dist_km / speed_kmh) * 60.0, 1)

    closed_gates, _ = _active_closed_and_warning_gates()
    goods = ext_state.get("goods_sim") or {}
    floods = _effective_flood_zones(cur_ist)
    ratio = _cached_corridor_traffic_ratio(origin_lat, origin_lng, dest_lat, dest_lng)

    # Identify corridor crossings near line
    crossings = get_osm_crossings(merge=True).get("crossings") or []
    corr_gates = [
        c for c in crossings
        if point_to_polyline_m(c["lat"], c["lon"], corr_poly) <= 650.0
    ]
    corr_floods = [
        fz for fz in floods
        if point_to_polyline_m(fz["lat"], fz["lon"], corr_poly) <= 850.0
    ]

    slots: List[dict] = []
    for offset in (0, 15, 30, 45):
        slot_ist = cur_ist + timedelta(minutes=offset)
        slot_hm = slot_ist.strftime("%H:%M")

        # 1) Predictive railway gate & goods train window penalty
        gate_mins = 0.0
        avoided_reasons = []
        hit_gate_names = []
        for cg in closed_gates:
            if point_to_polyline_m(float(cg["lat"]), float(cg["lon"]), corr_poly) <= 750.0:
                buf = float(cg.get("buffer_mins") or (14.0 if cg.get("is_goods_train") else 7.0))
                if offset == 0:
                    gate_mins += buf
                    hit_gate_names.append(cg.get("name") or "LC 9")
                elif offset == 15:
                    # Residual queue clearing if extended goods closure
                    if cg.get("is_goods_train"):
                        gate_mins += round(buf * 0.2, 1)
                        hit_gate_names.append(cg.get("name") or "LC 9")
        # Predictive scheduled train crossing overlap during peak commuter waves
        slot_m = slot_ist.hour * 60 + slot_ist.minute
        if corr_gates and gate_mins == 0.0 and ((450 <= slot_m <= 570) or (1050 <= slot_m <= 1200)):
            # Periodic 20-min suburban bank around :00 and :40
            mod = slot_m % 20
            if mod <= 5:
                gate_mins += 5.5
                hit_gate_names.append(corr_gates[0].get("name") or "LC 9")

        # 2) Peak windows along corridor evaluated at departure + mid-trip time
        eval_ist = slot_ist + timedelta(minutes=int(round(base_mins * 0.4)))
        peaks = _evaluate_peak_windows(eval_ist)
        peak_mins = 0.0
        hit_peak_names = []
        for pw in peaks:
            if not pw.get("active"):
                continue
            if point_to_polyline_m(pw["lat"], pw["lng"], corr_poly) <= max(float(pw.get("radius_m") or 280.0), 650.0):
                ex = float(pw.get("extra_mins") or 3.5)
                peak_mins += ex
                aw = pw.get("active_window") or {}
                short_pw = str(pw["name"]).split("(")[0].split(",")[0].strip()
                st_str = str(aw.get("start_ist") or "")
                hit_peak_names.append(f"{short_pw} {st_str}".strip())

        # 3) Rainfall underpass / 2W penalty (with slight drain easing +30/+45 for transient squalls)
        rain_mins = 0.0
        for fz in corr_floods:
            meta = UNDERPASS_META.get(fz.get("zone_id", "")) or {"elevation_risk": fz.get("elevation_risk", "medium"), "tunnel": fz.get("tunnel", False)}
            r_risk = meta.get("elevation_risk", "medium")
            is_tun = bool(meta.get("tunnel"))
            if rain_lvl == "cloudburst" and r_risk == "high":
                base_rp = 16.0 if ui_profile == "two_wheeler" else 11.0
                rain_mins += base_rp * (1.0 if offset == 0 else (0.85 if offset == 15 else (0.65 if offset == 30 else 0.5)))
            elif rain_lvl == "heavy" and (r_risk == "high" or is_tun):
                base_rp = 8.5 if ui_profile == "two_wheeler" else 5.0
                rain_mins += base_rp * (1.0 if offset == 0 else (0.85 if offset == 15 else (0.7 if offset == 30 else 0.55)))
            elif rain_lvl == "light" and is_tun:
                rain_mins += 1.5
        if rain_lvl in ("heavy", "cloudburst") and rain_mins == 0.0:
            rain_mins = round((3.0 if ui_profile == "two_wheeler" else 1.5) * (1.0 if offset < 30 else 0.75), 1)
        rain_mins = round(rain_mins, 1)

        # 4) TomTom cached traffic scaled by IST rush curve at slot time
        rush_mult = 1.18 if ((480 <= slot_m <= 630) or (1050 <= slot_m <= 1230)) else (0.88 if (slot_m >= 1260 or slot_m < 420) else 1.0)
        eff_ratio = max(1.0, 1.0 + (ratio - 1.0) * rush_mult)
        mode_tf = 0.65 if ui_profile == "two_wheeler" else (0.0 if ui_profile == "foot" else 1.0)
        traffic_mins = round(base_mins * max(0.0, eff_ratio - 1.0) * mode_tf + (2.5 * mode_tf if rush_mult > 1.1 else 0.0), 1)

        risk_mins = round(gate_mins + peak_mins + rain_mins + traffic_mins, 1)
        total_eta = round(base_mins + risk_mins, 1)
        tags = []
        if gate_mins > 0:
            tags.append(f"+{gate_mins:.0f}m Gate")
        if peak_mins > 0:
            tags.append(f"+{peak_mins:.0f}m Peak")
        if rain_mins >= 1.5:
            tags.append(f"+{rain_mins:.0f}m Rain")
        if traffic_mins >= 1.5:
            tags.append(f"+{traffic_mins:.0f}m Traffic")
        if not tags:
            tags.append("Clear")

        slots.append({
            "offset_mins": offset,
            "label": "Now" if offset == 0 else f"+{offset}m",
            "time_ist": slot_hm,
            "total_eta_mins": total_eta,
            "base_mins": base_mins,
            "gate_mins": round(gate_mins, 1),
            "peak_mins": round(peak_mins, 1),
            "rain_mins": rain_mins,
            "traffic_mins": traffic_mins,
            "risk_mins": risk_mins,
            "tags": tags,
            "gate_names": hit_gate_names,
            "peak_names": hit_peak_names,
            "is_recommended": False,
        })

    best_slot = min(slots, key=lambda s: (s["total_eta_mins"], s["risk_mins"], s["offset_mins"]))
    best_slot["is_recommended"] = True
    now_slot = slots[0]

    # Build concise natural explanation referencing avoided obstacles from earlier slots
    saved_vs_now = round(now_slot["total_eta_mins"] - best_slot["total_eta_mins"], 1)
    avoid_parts = []
    if best_slot["offset_mins"] > 0:
        if now_slot["gate_mins"] > best_slot["gate_mins"] and now_slot["gate_names"]:
            gname = str(now_slot["gate_names"][0]).split("/")[0].strip()
            avoid_parts.append(f"{gname} closure")
        if now_slot["peak_mins"] > best_slot["peak_mins"] and now_slot["peak_names"]:
            avoid_parts.append(f"{now_slot['peak_names'][0]} surge")
        if now_slot["rain_mins"] > best_slot["rain_mins"] + 1.0:
            avoid_parts.append(f"{rain_lvl} rain underpass slowdown")
        if not avoid_parts and now_slot["traffic_mins"] > best_slot["traffic_mins"] + 1.0:
            avoid_parts.append("peak traffic congestion")

        if avoid_parts:
            reason = f"Leave in {best_slot['offset_mins']} min to avoid {' and '.join(avoid_parts)} (saves {saved_vs_now:.1f}m)."
        elif saved_vs_now > 0:
            reason = f"Leave in {best_slot['offset_mins']} min ({best_slot['time_ist']} IST) to save {saved_vs_now:.1f}m."
        else:
            reason = f"Best departure at +{best_slot['offset_mins']}m ({best_slot['time_ist']} IST) · {best_slot['total_eta_mins']}m."
    else:
        reason = f"Leave now ({best_slot['time_ist']} IST) — lowest corridor delay ({best_slot['total_eta_mins']}m)."

    return {
        "evaluated_at": cur_ist.isoformat(timespec="seconds"),
        "mode": "2w" if ui_profile == "two_wheeler" else ("walk" if ui_profile == "foot" else "car"),
        "rain": rain_lvl,
        "recommended_offset_mins": best_slot["offset_mins"],
        "recommended_time_ist": best_slot["time_ist"],
        "best_eta_mins": best_slot["total_eta_mins"],
        "reason": reason,
        "slots": slots,
    }


@app.get("/commute/leave-now")
def commute_leave_now(
    origin_lat: float = Query(..., ge=12.75, le=13.25),
    origin_lng: float = Query(..., ge=77.38, le=77.85),
    dest_lat: float = Query(..., ge=12.75, le=13.25),
    dest_lng: float = Query(..., ge=77.38, le=77.85),
    mode: str = Query("car"),
    rain: Optional[str] = Query(None),
    clock_override: Optional[str] = Query(None),
):
    return _evaluate_leave_now_slots(origin_lat, origin_lng, dest_lat, dest_lng, mode=mode, rain=rain, clock_override=clock_override)


@app.get("/corridors")
def list_favorite_corridors():
    corridors = _load_favorite_corridors()
    closed_gates, _ = _active_closed_and_warning_gates()
    floods = _effective_flood_zones()
    peaks = _evaluate_peak_windows(datetime.now(IST))
    enriched = []
    for c in corridors:
        poly = _corridor_line_points(float(c["origin_lat"]), float(c["origin_lon"]), float(c["dest_lat"]), float(c["dest_lon"]))
        gate_hits = sum(1 for cg in closed_gates if point_to_polyline_m(float(cg["lat"]), float(cg["lon"]), poly) <= 800.0)
        flood_hits = sum(
            1 for fz in floods
            if fz.get("severity") != FloodSeverity.CLEARED.value and point_to_polyline_m(float(fz["lat"]), float(fz["lon"]), poly) <= 800.0
        )
        peak_hits = sum(
            1 for pw in peaks
            if pw.get("active") and point_to_polyline_m(pw["lat"], pw["lng"], poly) <= 800.0
        )
        ratio = _cached_corridor_traffic_ratio(float(c["origin_lat"]), float(c["origin_lon"]), float(c["dest_lat"]), float(c["dest_lon"]))
        dist_km = _haversine_km(float(c["origin_lat"]), float(c["origin_lon"]), float(c["dest_lat"]), float(c["dest_lon"])) * 1.28
        est_base = (dist_km / (25.0 if c.get("default_mode") == "2w" else 20.0)) * 60.0
        tf_delay = round(est_base * max(0.0, ratio - 1.0), 1)
        enriched.append({
            **c,
            "live_status": {
                "closed_gates": gate_hits,
                "floods": flood_hits,
                "peak_windows": peak_hits,
                "traffic_delay_mins": tf_delay,
            },
        })
    return {"corridors": enriched}


@app.post("/corridors")
def save_favorite_corridor(req: FavoriteCorridorRequest):
    if not in_bbox(req.origin_lat, req.origin_lon) or not in_bbox(req.dest_lat, req.dest_lon):
        raise HTTPException(400, "Corridor endpoints must be within Bengaluru bounding box")
    mode = req.default_mode.strip().lower()
    if mode not in ("car", "2w", "walk"):
        mode = "car"
    cid = (req.id or "").strip() or f"cor_{int(time.time() * 1000)}"
    item = {
        "id": cid,
        "name": req.name.strip()[:80] or f"{req.origin_name} ↔ {req.dest_name}",
        "origin_name": req.origin_name.strip()[:80] or f"{req.origin_lat:.4f},{req.origin_lon:.4f}",
        "origin_lat": float(req.origin_lat),
        "origin_lon": float(req.origin_lon),
        "dest_name": req.dest_name.strip()[:80] or f"{req.dest_lat:.4f},{req.dest_lon:.4f}",
        "dest_lat": float(req.dest_lat),
        "dest_lon": float(req.dest_lon),
        "default_mode": mode,
        "preset": False,
    }
    with _ext_lock:
        corridors = _load_favorite_corridors()
        idx = next((i for i, x in enumerate(corridors) if x.get("id") == cid), -1)
        if idx >= 0:
            corridors[idx] = {**corridors[idx], **item}
        else:
            corridors.insert(0, item)
        ext_state["favorite_corridors"] = corridors[:20]
        _save_ext_state()
    return {"corridor": item, "corridors": ext_state["favorite_corridors"]}


@app.delete("/corridors/{corridor_id}")
def delete_favorite_corridor(corridor_id: str):
    with _ext_lock:
        corridors = _load_favorite_corridors()
        before = len(corridors)
        corridors = [c for c in corridors if c.get("id") != corridor_id]
        ext_state["favorite_corridors"] = corridors
        _save_ext_state()
    return {"removed": len(corridors) < before, "corridors": corridors}


# ==============================================================================
# OSM CROSSINGS LOADER & EMBEDDED SNAPSHOT (273 crossings)
# ==============================================================================

def _osm_crossings_raw():
    global cached_osm_crossings
    if cached_osm_crossings is not None:
        return cached_osm_crossings

    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [os.path.join(here, "crossings.json"), os.path.join(os.getcwd(), "crossings.json")]
    candidates += sorted(glob.glob(os.path.join(here, "*crossing*.json*")))
    local_error = None
    for local_path in dict.fromkeys(candidates):
        if not os.path.exists(local_path):
            continue
        try:
            with open(local_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
        except Exception as e:
            local_error = f"{local_path}: {e}"
            continue
        if isinstance(payload, dict) and payload.get("crossings"):
            cached_osm_crossings = dict(payload)
            cached_osm_crossings["source"] = f"local {os.path.basename(local_path)}"
            cached_osm_crossings["count"] = len(payload["crossings"])
            return cached_osm_crossings
        if isinstance(payload, dict) and "elements" in payload:
            crossings = [
                {"id": el["id"], "name": el.get("tags", {}).get("name", f"Level Crossing #{el['id']}"), "lat": el["lat"], "lon": el["lon"], "barrier": el.get("tags", {}).get("crossing:barrier", "unknown")}
                for el in payload["elements"] if "lat" in el and "lon" in el
            ]
            if crossings:
                cached_osm_crossings = {"source": f"local {os.path.basename(local_path)}", "count": len(crossings), "crossings": crossings}
                return cached_osm_crossings
        local_error = f"{local_path}: no crossings inside"

    if _EMBEDDED_CROSSINGS:
        cached_osm_crossings = {
            "source": "embedded snapshot (crossings file not found)",
            "note": local_error or "crossings file not found",
            "count": len(_EMBEDDED_CROSSINGS),
            "crossings": [
                {"id": r[0], "name": r[1] or f"Level Crossing #{r[0]}", "lat": r[2], "lon": r[3], "barrier": r[4]}
                for r in _EMBEDDED_CROSSINGS
            ],
        }
        return cached_osm_crossings

    return {
        "source": "fallback", "count": 2,
        "crossings": [
            {"id": 1, "name": "Kengeri-Side Level Crossing (Fallback)", "lat": 12.9175, "lon": 77.4840, "barrier": "full"},
            {"id": 2, "name": "LC 9 Level Crossing Gate (ISI Rear Exit Rd)", "lat": 12.9314, "lon": 77.5061, "barrier": "full"},
        ],
    }


_EMBEDDED_CROSSINGS = json.loads('''[[293711133,"",12.8527207,77.711115,"full"],[293714686,"",13.0382285,77.6102561,"unknown"],[347295382,"",12.9746665,77.5684848,"unknown"],[352902972,"",12.9314985,77.5063591,"full"],[443219241,"",13.0212479,77.623331,"unknown"],[456132384,"",12.9747279,77.568318,"unknown"],[595302080,"Agara level crossing",13.0321508,77.6537077,"unknown"],[648122956,"",13.1473919,77.5702324,"unknown"],[648127824,"",13.13127,77.5757269,"unknown"],[648127828,"",13.1312979,77.5757695,"unknown"],[695068066,"",12.9087734,77.7057481,"full"],[695079388,"",12.857,77.7106626,"full"],[695117609,"",12.8393222,77.7123533,"full"],[699722362,"",13.1192594,77.5834017,"full"],[1024500711,"",12.9661448,77.7033584,"full"],[1024656602,"",12.9482901,77.7057956,"unknown"],[1147826190,"",13.0388928,77.5521424,"unknown"],[1232839879,"",13.0460411,77.5651661,"unknown"],[1285970770,"",12.923572,77.493973,"full"],[1485692933,"",13.0675008,77.5158994,"unknown"],[1582740766,"",12.9836957,77.6798201,"no"],[1586674044,"",13.0288039,77.6157705,"unknown"],[1625434225,"",12.9314381,77.5063746,"full"],[1634931782,"",12.9963823,77.7433922,"unknown"],[1780473771,"",12.9689802,77.5593862,"unknown"],[1817566746,"",12.908848,77.7058037,"double_half"],[1857119521,"",13.0135182,77.6215423,"unknown"],[1894246671,"",13.1004499,77.4806401,"unknown"],[2260041583,"",13.0130197,77.5582892,"full"],[2260041586,"",13.0129863,77.5582464,"full"],[2613372143,"",13.0258662,77.5500517,"unknown"],[2713433863,"",12.9914475,77.6558601,"unknown"],[3247853056,"",12.9769555,77.6548592,"no"],[3265462761,"",13.0545636,77.5692503,"full"],[3298493354,"",12.9870139,77.6482744,"unknown"],[3298493355,"",12.987122,77.6482912,"unknown"],[3307010995,"",13.0257764,77.5499571,"unknown"],[3421011734,"",12.9741763,77.5681494,"unknown"],[3421011753,"",12.9753003,77.5678103,"unknown"],[3421011759,"",12.9756345,77.5674356,"unknown"],[3526244051,"",13.0040921,77.6361328,"unknown"],[3526244052,"",13.0042021,77.6361203,"unknown"],[3559322204,"",13.0334551,77.6120334,"unknown"],[3639546822,"",13.0281457,77.5490828,"no"],[3639546831,"",13.0281303,77.5490215,"no"],[3755598066,"",12.9799712,77.5693921,"unknown"],[3755602074,"",12.9799463,77.5694413,"unknown"],[3755686254,"",12.9746606,77.5684985,"unknown"],[3756259530,"",12.979887,77.5695471,"unknown"],[3756259532,"",12.9799117,77.5694971,"unknown"],[3756259542,"",12.9803057,77.5691764,"unknown"],[3756264412,"",12.9800466,77.569272,"unknown"],[3764952269,"",13.0281411,77.5491496,"no"],[3764952270,"",13.0281314,77.5491985,"no"],[3792218471,"",12.9939398,77.6318548,"full"],[4076305539,"",12.9939832,77.6318652,"unknown"],[4108357565,"",13.0256467,77.5503374,"unknown"],[4108357567,"",13.0256581,77.5503843,"unknown"],[4108357568,"",13.0256694,77.5504361,"unknown"],[4108357569,"",13.0256841,77.5504719,"unknown"],[4108357570,"",13.0257509,77.5498328,"unknown"],[4108357573,"",13.0257764,77.5499079,"unknown"],[4304639893,"",12.9689385,77.5593736,"unknown"],[4597636749,"",13.0790196,77.6104134,"unknown"],[4940340191,"",13.1192275,77.5833471,"full"],[5073663757,"",12.9922942,77.6463924,"unknown"],[5073663758,"",12.992307,77.6464456,"unknown"],[5073663781,"",13.032207,77.6537214,"unknown"],[5073663799,"",13.0790284,77.6104979,"unknown"],[5781414900,"",12.9019199,77.7064082,"no"],[6021366281,"",13.0460025,77.5651764,"unknown"],[6022274873,"",13.0281202,77.548973,"no"],[6068630335,"",12.974186,77.5681069,"unknown"],[6068630353,"",12.9742022,77.5680397,"unknown"],[6068630354,"",12.9741578,77.5682002,"unknown"],[6068630368,"",12.9799953,77.569355,"unknown"],[6068630549,"",12.9742243,77.5679171,"unknown"],[6068630558,"",12.9742153,77.5679705,"unknown"],[6068630706,"",12.9752279,77.5678675,"unknown"],[6068773193,"",12.9746316,77.5685732,"unknown"],[6068773198,"",12.9746084,77.5686322,"unknown"],[6075134761,"",13.0545264,77.5692851,"full"],[6141603066,"",13.0929259,77.488712,"unknown"],[6195764243,"",13.0051458,77.6411467,"unknown"],[6327469936,"",12.895853,77.4551526,"full"],[6327469937,"",12.8958056,77.4551781,"full"],[6331168521,"",13.0106325,77.6650768,"unknown"],[6331168522,"",13.0107149,77.6651111,"unknown"],[6952164932,"",12.9384995,77.5153632,"unknown"],[6952164933,"",12.9384722,77.5153844,"unknown"],[6952164934,"",12.9384601,77.5153938,"unknown"],[7123785495,"",12.9937999,77.7677788,"unknown"],[7247396090,"",13.1000984,77.4803276,"unknown"],[7247396091,"",13.1004199,77.4806164,"unknown"],[7436997120,"",13.0244382,77.6220742,"unknown"],[7731684351,"",12.9924262,77.6567122,"unknown"],[7731684352,"",12.9926471,77.6565608,"unknown"],[7731684353,"",12.9923548,77.6567612,"unknown"],[7731684354,"",12.9925359,77.656637,"unknown"],[7731684355,"",12.9924624,77.6566874,"unknown"],[7731684356,"",12.9922099,77.6568601,"unknown"],[7731684357,"",12.9921761,77.6568833,"unknown"],[7731684358,"",12.9923218,77.6567838,"unknown"],[7731684359,"",12.992283,77.6568104,"unknown"],[7731684360,"",12.992497,77.6566637,"unknown"],[7731684361,"",12.9923918,77.6567358,"unknown"],[7731684362,"",12.9922482,77.6568342,"unknown"],[7731684363,"",12.9926102,77.6565861,"unknown"],[7731684364,"",12.9925756,77.6566098,"unknown"],[7731684365,"",12.9921391,77.6569088,"unknown"],[7731684366,"",12.9926897,77.6565317,"unknown"],[7731684367,"",12.9916959,77.6557363,"unknown"],[7731684368,"",12.9916413,77.6557581,"unknown"],[7731684369,"",12.9915641,77.655789,"unknown"],[8021315799,"",12.9964102,77.7313903,"no"],[8021315800,"",12.9964957,77.7313738,"no"],[8021315801,"",12.9965809,77.7313574,"no"],[8021315802,"",12.9966354,77.7313469,"no"],[8021315803,"",12.9986121,77.7424694,"unknown"],[8021315804,"",12.9986497,77.7424559,"unknown"],[8021315805,"",12.9986029,77.7419775,"unknown"],[8021315806,"",12.9985651,77.7419875,"unknown"],[8021315807,"",12.9975479,77.7365029,"unknown"],[8021315808,"",12.9976009,77.7365142,"unknown"],[8021315809,"",12.9983196,77.7462304,"unknown"],[8021315810,"",12.998427,77.7462133,"unknown"],[8021315811,"",12.9984886,77.7461856,"unknown"],[8021315813,"",12.9981522,77.7482222,"unknown"],[8021315816,"",12.9967168,77.7456927,"unknown"],[8021315817,"",12.9959192,77.7453491,"unknown"],[8021315818,"",12.9968716,77.7425746,"unknown"],[8021315819,"",12.9968031,77.7426284,"unknown"],[8021315820,"",12.9889156,77.7419389,"unknown"],[8021315821,"",12.9889125,77.7419643,"unknown"],[8021315822,"",12.9889117,77.7420034,"unknown"],[8021315823,"",12.9971788,77.743054,"unknown"],[8021315824,"",12.9972657,77.7430491,"unknown"],[8021315826,"",12.9975759,77.7428219,"unknown"],[8021315827,"",12.9977295,77.7427241,"unknown"],[8021315828,"",12.9980032,77.742638,"unknown"],[8021315829,"",12.998136,77.7425326,"unknown"],[8021315830,"",12.99819,77.7425098,"unknown"],[8021315831,"",12.9982263,77.7424927,"unknown"],[8021315832,"",12.9982705,77.7424617,"unknown"],[8021315833,"",12.9983139,77.7423977,"unknown"],[8021315834,"",12.9983543,77.7423412,"unknown"],[8021315835,"",12.9983796,77.7423015,"unknown"],[8021315836,"",12.9972532,77.7363116,"unknown"],[8021315837,"",12.9972317,77.7363193,"unknown"],[8021315838,"",12.9971941,77.7363347,"unknown"],[8021315839,"",12.9971168,77.736363,"unknown"],[8021315840,"",12.997076,77.7363733,"unknown"],[8021315841,"",12.9970302,77.7363823,"unknown"],[8021315842,"",12.996988,77.7363897,"unknown"],[8021315843,"",12.9968612,77.7365701,"unknown"],[8021315844,"",12.9966527,77.7365051,"unknown"],[8021315845,"",12.9966179,77.7365004,"unknown"],[8021315846,"",12.9964593,77.7364827,"unknown"],[8021315847,"",12.9960593,77.7363142,"unknown"],[8021315848,"",12.9960067,77.7363038,"unknown"],[8021315849,"",12.9970039,77.7336077,"unknown"],[8021315850,"",12.9970612,77.7336258,"unknown"],[8463771241,"",12.9756109,77.5673655,"unknown"],[8463771242,"",12.9756393,77.5675013,"unknown"],[8463776642,"",12.974366,77.5691281,"unknown"],[8463776648,"",12.9800638,77.5692365,"unknown"],[8463776649,"",12.9800249,77.5693107,"unknown"],[8463776659,"",12.9745668,77.567131,"unknown"],[8463776660,"",12.9745765,77.5670817,"unknown"],[8463776661,"",12.9745962,77.5669819,"unknown"],[8463776662,"",12.9745863,77.5670319,"unknown"],[8463776663,"",12.9746076,77.566924,"unknown"],[8463776664,"",12.9753116,77.5677976,"unknown"],[8463776666,"",12.9742207,77.5679354,"unknown"],[9626130068,"",13.147398,77.5702847,"unknown"],[9635256981,"",13.0401574,77.5438342,"unknown"],[9635258267,"",13.0675493,77.51589,"full"],[9635264181,"",13.0927997,77.4886835,"unknown"],[9635264182,"",13.0928668,77.4886954,"unknown"],[9700106343,"",12.992536,77.7450357,"unknown"],[9700303063,"",12.9861435,77.7693151,"unknown"],[9700303064,"",12.9861383,77.7692489,"unknown"],[9700303065,"",12.9861331,77.7691795,"unknown"],[9700303066,"",12.9860965,77.7685322,"unknown"],[9700303067,"",12.9860913,77.7684821,"unknown"],[9700303068,"",12.9860861,77.7684215,"unknown"],[10003706927,"",12.8668484,77.7097648,"unknown"],[10081167401,"",13.0010239,77.6713496,"unknown"],[10081167402,"",13.0010737,77.671366,"unknown"],[10172010087,"",13.0458673,77.5808454,"unknown"],[10181984154,"",12.9836781,77.649455,"unknown"],[10182390933,"",12.9191988,77.7053019,"unknown"],[10208827705,"",13.1103335,77.585076,"unknown"],[10208827706,"",13.1104312,77.5852908,"unknown"],[10208827707,"",13.110017,77.5857711,"unknown"],[10208827708,"",13.1102093,77.5862062,"unknown"],[10208827709,"",13.1104536,77.5868164,"unknown"],[10208827710,"",13.1105335,77.5870156,"unknown"],[10208827711,"",13.1106077,77.5872011,"unknown"],[10208850156,"",13.106352,77.5872847,"unknown"],[10208850157,"",13.1064023,77.5873979,"unknown"],[10208850158,"",13.1068582,77.5884237,"unknown"],[10208850159,"",13.1068909,77.5884972,"unknown"],[10208850160,"",13.1069631,77.5886597,"unknown"],[10208850161,"",13.1070457,77.5888454,"unknown"],[10208850162,"",13.1070363,77.5888244,"unknown"],[10208850163,"",13.1070769,77.5889158,"unknown"],[10208850164,"",13.1071217,77.5890166,"unknown"],[10208850165,"",13.1071689,77.589123,"unknown"],[10208851503,"",13.110641,77.5872828,"unknown"],[10208851504,"",13.110688,77.5874267,"unknown"],[10208919620,"",12.9975094,77.7428743,"unknown"],[10538840642,"",13.0007246,77.6920181,"unknown"],[10538840643,"",13.000842,77.6920227,"unknown"],[10538840644,"",13.000891,77.6920258,"unknown"],[10538840645,"",13.0009748,77.6920301,"unknown"],[10538840646,"",13.001022,77.6920328,"unknown"],[10538840647,"",13.001095,77.6920374,"unknown"],[10538840648,"",13.0011605,77.6920406,"unknown"],[10538840649,"",13.0013313,77.6920546,"unknown"],[10538840650,"",13.0013974,77.6920589,"unknown"],[10538840651,"",13.0016242,77.6920741,"unknown"],[10862101517,"",12.9746804,77.5684491,"unknown"],[10988941931,"",12.974608,77.6587503,"unknown"],[10988941932,"",12.9760516,77.6591875,"unknown"],[10988941933,"",12.976005,77.6557924,"unknown"],[10988941935,"",12.9770275,77.6547908,"unknown"],[11013431943,"",12.999922,77.696004,"unknown"],[11013431944,"",12.999971,77.6960201,"unknown"],[11029989148,"",12.9510869,77.5575942,"unknown"],[11029989150,"",12.9516102,77.5559159,"unknown"],[11048549560,"",13.043412,77.5334932,"unknown"],[11050481258,"",12.9964951,77.7422543,"unknown"],[11054542384,"",12.9754716,77.5676865,"unknown"],[11054542386,"",12.973182,77.5678973,"unknown"],[11054542387,"",12.9731367,77.5678465,"unknown"],[11054542395,"",12.9731997,77.567913,"unknown"],[11054590340,"",12.9740816,77.5693338,"unknown"],[11054590341,"",12.9740984,77.5692714,"unknown"],[11054590342,"",12.9740894,77.5693024,"unknown"],[11054622951,"",12.9762018,77.5677114,"unknown"],[11054622952,"",12.9762041,77.567718,"unknown"],[11055572905,"",12.9802801,77.5692058,"unknown"],[11204167496,"",13.1363119,77.5890526,"full"],[11214904153,"",13.0090317,77.5599649,"unknown"],[11214904154,"",13.0090319,77.5599167,"unknown"],[11254487511,"",12.8393173,77.7124397,"half"],[11254487512,"",12.8569409,77.7107334,"unknown"],[11254487513,"",12.8527193,77.711144,"unknown"],[11254559327,"",12.8770978,77.708793,"unknown"],[11254559328,"",12.8686605,77.7095971,"unknown"],[11254559329,"",12.8715128,77.7093305,"unknown"],[11254559330,"",12.8706912,77.7094091,"unknown"],[11254559331,"",12.8700309,77.7094702,"unknown"],[11254559332,"",12.8766981,77.708906,"unknown"],[11254559333,"",12.8770015,77.7088768,"unknown"],[11254559334,"",12.8750845,77.7090439,"unknown"],[11254559335,"",12.8728839,77.7092424,"unknown"],[11254559336,"",12.8723398,77.7092996,"unknown"],[11254599737,"",12.8726346,77.7092686,"unknown"],[11254599738,"",12.8673584,77.7097746,"unknown"],[11254599739,"",12.8759408,77.708979,"unknown"],[11254599741,"",12.8668935,77.7098165,"unknown"],[11268852989,"",12.8361945,77.7127037,"unknown"],[11268852997,"",12.8361864,77.71264,"unknown"],[11515633685,"",13.0262141,77.620035,"yes"],[12153025275,"",13.0262272,77.6200021,"unknown"],[12397714529,"",13.0288409,77.6157416,"unknown"],[12475213527,"",13.1107399,77.5857834,"unknown"],[12475213528,"",13.1105504,77.5854703,"unknown"],[12848445717,"",12.9236187,77.4939522,"unknown"],[13342713112,"",12.9086469,77.7058237,"unknown"],[13342713113,"",12.9086424,77.7057608,"unknown"]]''')


def _startup_report():
    here = os.path.dirname(os.path.abspath(__file__))
    found = sorted(glob.glob(os.path.join(here, "*crossing*.json*")))
    print(f"[ISRI] api.py running from: {here}")
    if not found:
        print(f"[ISRI] using embedded snapshot: {len(_EMBEDDED_CROSSINGS)} crossings.")
    else:
        for f in found:
            try:
                with open(f, "r", encoding="utf-8") as fh:
                    d = json.load(fh)
                n = len(d.get("crossings", d.get("elements", []))) if isinstance(d, dict) else len(d)
                print(f"[ISRI] crossings OK: {os.path.basename(f)} -> {n}")
            except Exception as e:
                print(f"[ISRI] crossings BROKEN: {os.path.basename(f)} -> {e}")
    print(
        f"[ISRI] stores ready: {len(pothole_store.cells)} hazards, "
        f"{len(uturn_engine.gaps)} U-turns, {len(alerts_engine.floods)} floods, "
        f"{len(alerts_engine.corridors)} corridors, {len(peak_windows_data)} peak windows, "
        f"{len(parking_bays_data)} parking bays"
    )


_startup_report()
