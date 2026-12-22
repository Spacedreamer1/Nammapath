"""ISRI Monsoon Flood Hazard Alerts & Emergency Vehicle Corridor Prioritization.

Pure Python (stdlib only), thread-safe, IST-aware, with atomic JSON persistence.
Seeds realistic Bengaluru preset flood-prone hotspots and hospital emergency corridors
on first boot when no saved state file exists, while supporting full manual create,
report, status update, delete, and reset-to-presets operations.
"""
import hashlib
import json
import math
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Callable, Dict, List, Optional, Tuple

IST = timezone(timedelta(hours=5, minutes=30))

FLOOD_TTL_HOURS = 6
FLOOD_REPORT_WINDOW_MIN = 90
FLOOD_SALT = "isri-flood-demo-salt"
EMERGENCY_BUFFER_M = 250.0
NIGHT_START_HOUR = 20  # 8:00 PM IST
NIGHT_END_HOUR = 6     # 6:00 AM IST
IMPASSABLE_DETOUR_PENALTY_MINS = 60.0


def is_night_ist(now: datetime) -> bool:
    h = _ensure_ist(now).hour
    return h >= NIGHT_START_HOUR or h < NIGHT_END_HOUR


def resolve_travel_mode(mode: str, now: datetime) -> str:
    m = (mode or "auto").strip().lower()
    if m == "night":
        return "night"
    if m == "day":
        return "day"
    return "night" if is_night_ist(now) else "day"


DEFAULT_KENGERI_MAJESTIC_ROUTES: List[dict] = [
    {
        "id": "direct",
        "name": "Direct Mysore Rd",
        "description": "Shortest path via Mysore Rd & Nayandahalli corridor",
        "base_day_mins": 24.0,
        "base_night_mins": 18.0,
        "polyline": [
            [12.9077, 77.4820], [12.9152, 77.4926], [12.9235, 77.5005],
            [12.9315, 77.5150], [12.9415, 77.5260], [12.9502, 77.5390],
            [12.9585, 77.5470], [12.9665, 77.5585], [12.9760, 77.5680],
            [12.9775, 77.5713],
        ],
    },
    {
        "id": "underpass_bypass",
        "name": "ORR / Chord Rd Underpass Bypass",
        "description": "Grade-separated bypass avoiding Mysore Rd level crossings",
        "base_day_mins": 27.0,
        "base_night_mins": 21.0,
        "polyline": [
            [12.9077, 77.4820], [12.9225, 77.4865], [12.9370, 77.4980],
            [12.9510, 77.5170], [12.9625, 77.5320], [12.9750, 77.5500],
            [12.9800, 77.5660], [12.9775, 77.5713],
        ],
    },
    {
        "id": "smooth_north",
        "name": "Nagarbhavi / Vijayanagar Arterial",
        "description": "Wider, smoother northern arterial preferred at night or in floods",
        "base_day_mins": 30.0,
        "base_night_mins": 22.5,
        "polyline": [
            [12.9077, 77.4820], [12.9260, 77.4795], [12.9465, 77.4920],
            [12.9635, 77.5105], [12.9725, 77.5290], [12.9795, 77.5470],
            [12.9835, 77.5645], [12.9775, 77.5713],
        ],
    },
]


def _ensure_ist(dt: Optional[datetime], default: Optional[Callable[[], datetime]] = None) -> datetime:
    if dt is None:
        return (default() if default else datetime.now(IST)).astimezone(IST)
    return dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)


def _parse_iso_ist(s: Optional[str], fallback: datetime) -> datetime:
    if not s:
        return fallback
    try:
        dt = datetime.fromisoformat(s)
        return dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)
    except ValueError:
        return fallback


def dist_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    kx = 111320.0 * math.cos(math.radians((lat1 + lat2) / 2.0))
    return math.hypot((lon1 - lon2) * kx, (lat1 - lat2) * 110574.0)


def point_to_polyline_m(lat: float, lon: float, polyline: List[List[float]]) -> float:
    """Minimum distance in metres from a point to a polyline of [lat, lon] points."""
    if not polyline:
        return float("inf")
    if len(polyline) == 1:
        return dist_m(lat, lon, polyline[0][0], polyline[0][1])
    kx = 111320.0 * math.cos(math.radians(lat))
    ky = 110574.0
    px, py = lon * kx, lat * ky
    best = float("inf")
    for a, b in zip(polyline, polyline[1:]):
        ax, ay = a[1] * kx, a[0] * ky
        bx, by = b[1] * kx, b[0] * ky
        dx, dy = bx - ax, by - ay
        len2 = dx * dx + dy * dy
        t = 0.0 if len2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / len2))
        d = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
        if d < best:
            best = d
    return best


def _driver_token(raw_device_id: str, ts: datetime) -> str:
    day = ts.astimezone(IST).strftime("%Y-%m-%d")
    return hashlib.sha256(f"{raw_device_id}:{day}:{FLOOD_SALT}".encode()).hexdigest()[:16]


# ==============================================================================
# PART 1: MONSOON FLOOD HAZARD ALERTS
# ==============================================================================

class FloodSeverity(Enum):
    WATCH = "WATCH"                            # 1-14 cm standing water / slow traffic
    WATERLOGGED = "WATERLOGGED"                # 15-29 cm waterlogging / major slowdown
    FLOODED_IMPASSABLE = "FLOODED_IMPASSABLE"  # 30+ cm submerged / detour required
    CLEARED = "CLEARED"                        # Drained & passable


SEVERITY_PENALTY_MINS = {
    FloodSeverity.WATCH.value: 2.0,
    FloodSeverity.WATERLOGGED.value: 6.5,
    FloodSeverity.FLOODED_IMPASSABLE.value: 15.0,
    FloodSeverity.CLEARED.value: 0.0,
}

SEVERITY_ADVISORY = {
    FloodSeverity.WATCH.value: "Shallow water pooling; drive slow (25 km/h cap).",
    FloodSeverity.WATERLOGGED.value: "Moderate waterlogging; avoid low-clearance vehicles.",
    FloodSeverity.FLOODED_IMPASSABLE.value: "Road submerged; detour immediately.",
    FloodSeverity.CLEARED.value: "Water drained; normal flow resumed.",
}


def severity_from_depth(depth_cm: float) -> str:
    if depth_cm >= 30.0:
        return FloodSeverity.FLOODED_IMPASSABLE.value
    if depth_cm >= 15.0:
        return FloodSeverity.WATERLOGGED.value
    if depth_cm > 0.0:
        return FloodSeverity.WATCH.value
    return FloodSeverity.CLEARED.value


def preset_flood_zones(now: datetime) -> List[dict]:
    ts = now.isoformat()
    return [
        {
            "zone_id": "FL001",
            "name": "Kengeri Satellite Town Underpass",
            "lat": 12.9178,
            "lon": 77.4848,
            "radius_m": 160.0,
            "depth_cm": 18.0,
            "severity": FloodSeverity.WATERLOGGED.value,
            "preset": True,
            "updated_at": ts,
        },
        {
            "zone_id": "FL002",
            "name": "Nayandahalli Junction Underpass",
            "lat": 12.9428,
            "lon": 77.5218,
            "radius_m": 180.0,
            "depth_cm": 22.0,
            "severity": FloodSeverity.WATERLOGGED.value,
            "preset": True,
            "updated_at": ts,
        },
        {
            "zone_id": "FL003",
            "name": "Silk Board Junction",
            "lat": 12.9177,
            "lon": 77.6238,
            "radius_m": 220.0,
            "depth_cm": 38.0,
            "severity": FloodSeverity.FLOODED_IMPASSABLE.value,
            "preset": True,
            "updated_at": ts,
        },
        {
            "zone_id": "FL004",
            "name": "Bellandur / Ecospace ORR",
            "lat": 12.9279,
            "lon": 77.6762,
            "radius_m": 240.0,
            "depth_cm": 25.0,
            "severity": FloodSeverity.WATERLOGGED.value,
            "preset": True,
            "updated_at": ts,
        },
        {
            "zone_id": "FL005",
            "name": "Hebbal Underpass",
            "lat": 13.0358,
            "lon": 77.5970,
            "radius_m": 200.0,
            "depth_cm": 10.0,
            "severity": FloodSeverity.WATCH.value,
            "preset": True,
            "updated_at": ts,
        },
        {
            "zone_id": "FL006",
            "name": "KR Puram Approach Road",
            "lat": 13.0002,
            "lon": 77.6746,
            "radius_m": 180.0,
            "depth_cm": 20.0,
            "severity": FloodSeverity.WATERLOGGED.value,
            "preset": True,
            "updated_at": ts,
        },
        {
            "zone_id": "FL007",
            "name": "Shantinagar Double Road",
            "lat": 12.9570,
            "lon": 77.5985,
            "radius_m": 160.0,
            "depth_cm": 8.0,
            "severity": FloodSeverity.WATCH.value,
            "preset": True,
            "updated_at": ts,
        },
    ]


@dataclass
class FloodZone:
    zone_id: str
    name: str
    lat: float
    lon: float
    radius_m: float = 180.0
    depth_cm: float = 15.0
    severity: str = FloodSeverity.WATCH.value
    flood_reports: Dict[str, str] = field(default_factory=dict)
    clear_reports: Dict[str, str] = field(default_factory=dict)
    updated_at: Optional[str] = None
    preset: bool = False

    def to_dict(self) -> dict:
        return dict(self.__dict__)

    @staticmethod
    def from_dict(d: dict) -> "FloodZone":
        return FloodZone(
            zone_id=str(d["zone_id"]),
            name=str(d.get("name") or d["zone_id"]),
            lat=float(d["lat"]),
            lon=float(d["lon"]),
            radius_m=float(d.get("radius_m", 180.0)),
            depth_cm=float(d.get("depth_cm", 15.0)),
            severity=str(d.get("severity") or severity_from_depth(float(d.get("depth_cm", 15.0)))),
            flood_reports=dict(d.get("flood_reports") or {}),
            clear_reports=dict(d.get("clear_reports") or {}),
            updated_at=d.get("updated_at"),
            preset=bool(d.get("preset", False)),
        )


# ==============================================================================
# PART 2: EMERGENCY VEHICLE CORRIDOR PRIORITIZATION
# ==============================================================================

def preset_emergency_corridors(now: datetime) -> List[dict]:
    ts = now.isoformat()
    return [
        {
            "corridor_id": "EM001",
            "name": "Kengeri → NIMHANS Trauma Corridor",
            "vehicle_type": "AMBULANCE",
            "status": "ACTIVE",
            "priority_buffer_m": 250.0,
            "eta_mins": 14.0,
            "waypoints": [
                [12.9177, 77.4840],
                [12.9315, 77.5064],
                [12.9415, 77.5220],
                [12.9502, 77.5390],
                [12.9522, 77.5680],
                [12.9430, 77.5966],
            ],
            "preset": True,
            "updated_at": ts,
        },
        {
            "corridor_id": "EM002",
            "name": "Victoria Hospital → Manipal Old Airport Rd",
            "vehicle_type": "TRAUMA",
            "status": "ACTIVE",
            "priority_buffer_m": 250.0,
            "eta_mins": 11.0,
            "waypoints": [
                [12.9636, 77.5740],
                [12.9648, 77.5960],
                [12.9610, 77.6240],
                [12.9585, 77.6488],
            ],
            "preset": True,
            "updated_at": ts,
        },
        {
            "corridor_id": "EM003",
            "name": "Hebbal → MS Ramaiah Emergency Corridor",
            "vehicle_type": "FIRE",
            "status": "STANDBY",
            "priority_buffer_m": 250.0,
            "eta_mins": 8.0,
            "waypoints": [
                [13.0358, 77.5970],
                [13.0320, 77.5815],
                [13.0285, 77.5695],
            ],
            "preset": True,
            "updated_at": ts,
        },
    ]


@dataclass
class EmergencyCorridor:
    corridor_id: str
    name: str
    vehicle_type: str = "AMBULANCE"   # AMBULANCE | FIRE | TRAUMA
    status: str = "ACTIVE"            # ACTIVE | STANDBY | CLEARED
    priority_buffer_m: float = EMERGENCY_BUFFER_M
    eta_mins: float = 10.0
    waypoints: List[List[float]] = field(default_factory=list)
    updated_at: Optional[str] = None
    preset: bool = False

    def to_dict(self) -> dict:
        return dict(self.__dict__)

    @staticmethod
    def from_dict(d: dict) -> "EmergencyCorridor":
        wps = [[float(p[0]), float(p[1])] for p in (d.get("waypoints") or []) if len(p) >= 2]
        return EmergencyCorridor(
            corridor_id=str(d["corridor_id"]),
            name=str(d.get("name") or d["corridor_id"]),
            vehicle_type=str(d.get("vehicle_type") or "AMBULANCE").upper(),
            status=str(d.get("status") or "ACTIVE").upper(),
            priority_buffer_m=float(d.get("priority_buffer_m", EMERGENCY_BUFFER_M)),
            eta_mins=float(d.get("eta_mins", 10.0)),
            waypoints=wps,
            updated_at=d.get("updated_at"),
            preset=bool(d.get("preset", False)),
        )


# ==============================================================================
# PART 3: SHARED PERSISTED ALERTS ENGINE
# ==============================================================================

class AlertsEngine:
    """Manages monsoon flood zones + emergency corridors with shared atomic JSON storage."""

    def __init__(self, path: Optional[str] = None, clock: Optional[Callable[[], datetime]] = None,
                 seed_presets: bool = True) -> None:
        self.path = path
        self.clock = clock or (lambda: datetime.now(IST))
        self.lock = threading.RLock()
        self.floods: Dict[str, FloodZone] = {}
        self.corridors: Dict[str, EmergencyCorridor] = {}
        self._flood_seq = 0
        self._em_seq = 0
        loaded = self._load() if path and os.path.exists(path) else False
        if not loaded and seed_presets:
            self.reset_flood_presets(save=False)
            self.reset_emergency_presets(save=False)
            self.save()

    # -- persistence
    def _load(self) -> bool:
        with self.lock:
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.floods = {z["zone_id"]: FloodZone.from_dict(z) for z in data.get("floods", [])}
                self.corridors = {c["corridor_id"]: EmergencyCorridor.from_dict(c) for c in data.get("corridors", [])}
                self._flood_seq = int(data.get("flood_seq", len(self.floods)))
                self._em_seq = int(data.get("em_seq", len(self.corridors)))
                return True
            except (OSError, ValueError, TypeError, KeyError):
                self.floods, self.corridors = {}, {}
                return False

    def save(self) -> None:
        if not self.path:
            return
        with self.lock:
            tmp = self.path + ".tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(
                        {
                            "flood_seq": self._flood_seq,
                            "em_seq": self._em_seq,
                            "floods": [z.to_dict() for z in self.floods.values()],
                            "corridors": [c.to_dict() for c in self.corridors.values()],
                        },
                        f,
                        indent=1,
                    )
                os.replace(tmp, self.path)
            except OSError:
                pass

    # -- monsoon floods
    def reset_flood_presets(self, save: bool = True) -> List[dict]:
        with self.lock:
            now = _ensure_ist(None, self.clock)
            self.floods = {d["zone_id"]: FloodZone.from_dict(d) for d in preset_flood_zones(now)}
            self._flood_seq = max(self._flood_seq, len(self.floods))
            if save:
                self.save()
            return self.list_floods(now)

    def add_flood(self, name: str, lat: float, lon: float, depth_cm: float = 18.0,
                  radius_m: float = 180.0, severity: Optional[str] = None) -> dict:
        with self.lock:
            now = _ensure_ist(None, self.clock)
            self._flood_seq += 1
            zid = f"FL{self._flood_seq:03d}"
            depth = max(0.0, float(depth_cm))
            sev = (severity or severity_from_depth(depth)).upper()
            if sev not in SEVERITY_PENALTY_MINS:
                sev = severity_from_depth(depth)
            z = FloodZone(
                zone_id=zid,
                name=name.strip() or f"Flood Zone {zid}",
                lat=float(lat),
                lon=float(lon),
                radius_m=max(50.0, float(radius_m)),
                depth_cm=depth,
                severity=sev,
                updated_at=now.isoformat(),
                preset=False,
            )
            self.floods[zid] = z
            self.save()
            return self._flood_snapshot(z, now)

    def report_flood(self, zone_id: str, raw_device_id: str, report_type: str,
                     depth_cm: Optional[float] = None, ts: Optional[datetime] = None) -> Optional[dict]:
        """report_type: 'flooded' | 'clear' | 'severe'."""
        with self.lock:
            z = self.floods.get(zone_id)
            if z is None:
                return None
            now = _ensure_ist(ts, self.clock)
            self._prune_flood(z, now)
            tok = _driver_token(raw_device_id, now)
            rtype = report_type.strip().lower()
            if rtype == "flooded":
                z.flood_reports[tok] = now.isoformat()
                z.depth_cm = max(z.depth_cm, float(depth_cm) if depth_cm is not None else 20.0)
                if z.severity == FloodSeverity.CLEARED.value:
                    z.severity = FloodSeverity.WATCH.value
                elif len(z.flood_reports) >= 2 and z.severity == FloodSeverity.WATCH.value:
                    z.severity = FloodSeverity.WATERLOGGED.value
                elif z.depth_cm >= 30.0:
                    z.severity = FloodSeverity.FLOODED_IMPASSABLE.value
            elif rtype == "severe":
                z.flood_reports[tok] = now.isoformat()
                z.depth_cm = max(z.depth_cm, float(depth_cm) if depth_cm is not None else 35.0)
                z.severity = FloodSeverity.FLOODED_IMPASSABLE.value
            elif rtype == "clear":
                z.clear_reports[tok] = now.isoformat()
                if len(z.clear_reports) >= 2:
                    z.severity = FloodSeverity.CLEARED.value
                    z.depth_cm = 0.0
                    z.flood_reports.clear()
                elif len(z.clear_reports) == 1 and z.severity == FloodSeverity.FLOODED_IMPASSABLE.value:
                    z.severity = FloodSeverity.WATERLOGGED.value
                    z.depth_cm = min(z.depth_cm, 20.0)
                elif len(z.clear_reports) == 1 and z.severity == FloodSeverity.WATERLOGGED.value:
                    z.severity = FloodSeverity.WATCH.value
                    z.depth_cm = min(z.depth_cm, 10.0)
            else:
                return None
            z.updated_at = now.isoformat()
            self.save()
            return self._flood_snapshot(z, now)

    def delete_flood(self, zone_id: str) -> bool:
        with self.lock:
            ok = self.floods.pop(zone_id, None) is not None
            if ok:
                self.save()
            return ok

    def _prune_flood(self, z: FloodZone, now: datetime) -> None:
        cutoff = now - timedelta(minutes=FLOOD_REPORT_WINDOW_MIN)
        z.flood_reports = {k: v for k, v in z.flood_reports.items() if _parse_iso_ist(v, now) >= cutoff}
        z.clear_reports = {k: v for k, v in z.clear_reports.items() if _parse_iso_ist(v, now) >= cutoff}
        # Non-preset user alerts auto-clear after TTL if nobody refreshes them
        if not z.preset and z.severity != FloodSeverity.CLEARED.value:
            upd = _parse_iso_ist(z.updated_at, now)
            if now - upd >= timedelta(hours=FLOOD_TTL_HOURS):
                z.severity = FloodSeverity.CLEARED.value
                z.depth_cm = 0.0

    def _flood_snapshot(self, z: FloodZone, now: datetime) -> dict:
        self._prune_flood(z, now)
        return {
            "zone_id": z.zone_id,
            "name": z.name,
            "lat": z.lat,
            "lon": z.lon,
            "radius_m": z.radius_m,
            "depth_cm": round(z.depth_cm, 1),
            "severity": z.severity,
            "penalty_mins": SEVERITY_PENALTY_MINS.get(z.severity, 0.0),
            "advisory": SEVERITY_ADVISORY.get(z.severity, ""),
            "flood_report_count": len(z.flood_reports),
            "clear_report_count": len(z.clear_reports),
            "preset": z.preset,
            "updated_at": z.updated_at,
        }

    def list_floods(self, now: Optional[datetime] = None) -> List[dict]:
        with self.lock:
            cur = _ensure_ist(now, self.clock)
            return [self._flood_snapshot(z, cur) for z in self.floods.values()]

    # -- emergency corridors
    def reset_emergency_presets(self, save: bool = True) -> List[dict]:
        with self.lock:
            now = _ensure_ist(None, self.clock)
            self.corridors = {d["corridor_id"]: EmergencyCorridor.from_dict(d) for d in preset_emergency_corridors(now)}
            self._em_seq = max(self._em_seq, len(self.corridors))
            if save:
                self.save()
            return self.list_corridors()

    def add_corridor(self, name: str, waypoints: List[List[float]], vehicle_type: str = "AMBULANCE",
                     status: str = "ACTIVE", eta_mins: float = 10.0,
                     priority_buffer_m: float = EMERGENCY_BUFFER_M) -> dict:
        with self.lock:
            now = _ensure_ist(None, self.clock)
            self._em_seq += 1
            cid = f"EM{self._em_seq:03d}"
            vtype = vehicle_type.strip().upper()
            if vtype not in ("AMBULANCE", "FIRE", "TRAUMA"):
                vtype = "AMBULANCE"
            st = status.strip().upper()
            if st not in ("ACTIVE", "STANDBY", "CLEARED"):
                st = "ACTIVE"
            c = EmergencyCorridor(
                corridor_id=cid,
                name=name.strip() or f"{vtype.title()} Corridor {cid}",
                vehicle_type=vtype,
                status=st,
                priority_buffer_m=max(50.0, float(priority_buffer_m)),
                eta_mins=max(1.0, float(eta_mins)),
                waypoints=[[float(p[0]), float(p[1])] for p in waypoints],
                updated_at=now.isoformat(),
                preset=False,
            )
            self.corridors[cid] = c
            self.save()
            return self._corridor_snapshot(c, [], now)

    def set_corridor_status(self, corridor_id: str, status: str) -> Optional[dict]:
        with self.lock:
            c = self.corridors.get(corridor_id)
            if c is None:
                return None
            st = status.strip().upper()
            if st not in ("ACTIVE", "STANDBY", "CLEARED"):
                return None
            c.status = st
            c.updated_at = _ensure_ist(None, self.clock).isoformat()
            self.save()
            return self._corridor_snapshot(c, [], _ensure_ist(None, self.clock))

    def delete_corridor(self, corridor_id: str) -> bool:
        with self.lock:
            ok = self.corridors.pop(corridor_id, None) is not None
            if ok:
                self.save()
            return ok

    def _corridor_snapshot(self, c: EmergencyCorridor, closed_crossings: List[dict], now: datetime) -> dict:
        flood_conflicts = []
        for z in self.floods.values():
            self._prune_flood(z, now)
            if z.severity == FloodSeverity.CLEARED.value:
                continue
            d = point_to_polyline_m(z.lat, z.lon, c.waypoints)
            if d <= c.priority_buffer_m + z.radius_m * 0.5:
                flood_conflicts.append({
                    "zone_id": z.zone_id,
                    "name": z.name,
                    "severity": z.severity,
                    "depth_cm": round(z.depth_cm, 1),
                    "distance_m": round(d),
                })

        crossing_conflicts = []
        for cc in closed_crossings or []:
            d = point_to_polyline_m(cc["lat"], cc["lon"], c.waypoints)
            if d <= c.priority_buffer_m:
                crossing_conflicts.append({
                    "crossing_id": str(cc.get("crossing_id", "")),
                    "name": cc.get("name", "Level Crossing"),
                    "train_id": cc.get("train_id"),
                    "distance_m": round(d),
                })

        return {
            "corridor_id": c.corridor_id,
            "name": c.name,
            "vehicle_type": c.vehicle_type,
            "status": c.status,
            "priority_buffer_m": c.priority_buffer_m,
            "eta_mins": c.eta_mins,
            "waypoints": c.waypoints,
            "preset": c.preset,
            "updated_at": c.updated_at,
            "flood_conflicts": flood_conflicts,
            "crossing_conflicts": crossing_conflicts,
            "yield_advisory": (
                f"GREEN CORRIDOR ({c.vehicle_type}): keep lane clear — ETA {c.eta_mins:.0f}m"
                if c.status == "ACTIVE"
                else ("Standby emergency route" if c.status == "STANDBY" else "Corridor cleared")
            ),
        }

    def list_corridors(self, closed_crossings: Optional[List[dict]] = None,
                       now: Optional[datetime] = None) -> List[dict]:
        with self.lock:
            cur = _ensure_ist(now, self.clock)
            return [self._corridor_snapshot(c, closed_crossings or [], cur) for c in self.corridors.values()]

    # -- unified route hazard check across all layers
    def evaluate_route_hazards(
        self,
        polyline: List[List[float]],
        crossings: List[dict],
        closed_crossings: List[dict],
        pothole_cells: List[dict],
        uturn_gaps: List[dict],
        corridor_radius_m: float = 350.0,
        now: Optional[datetime] = None,
        mode: str = "day",
    ) -> dict:
        cur = _ensure_ist(now, self.clock)
        eff_mode = resolve_travel_mode(mode, cur)
        is_night = eff_mode == "night"

        closed_ids = set()
        for cc in closed_crossings or []:
            closed_ids.add(str(cc.get("crossing_id", "")))
            for mid in cc.get("member_ids") or []:
                closed_ids.add(str(mid))

        hit_crossings = []
        for c in crossings or []:
            d = point_to_polyline_m(c["lat"], c["lon"], polyline)
            if d <= corridor_radius_m:
                is_closed = str(c.get("id")) in closed_ids
                hit_crossings.append({
                    "id": c.get("id"),
                    "name": c.get("name") or f"LC #{c.get('id')}",
                    "barrier": c.get("barrier", "unknown"),
                    "distance_m": round(d),
                    "closed": is_closed,
                    "est_delay_mins": 6.0 if is_closed else 0.0,
                })

        hit_potholes = []
        hazard_penalty = 0.0
        for p in pothole_cells or []:
            if p.get("lat") is None or p.get("lon") is None:
                continue
            if p.get("state") not in ("ACTIVE", "WATCH"):
                continue
            d = point_to_polyline_m(p["lat"], p["lon"], polyline)
            if d <= corridor_radius_m:
                htype = str(p.get("hazard_type", "pothole")).lower()
                is_bump = htype in ("bump", "speed_bump")
                state = p["state"]
                if is_night:
                    if state == "ACTIVE":
                        h_pen = 3.0 if is_bump else 3.5
                    else:
                        h_pen = 1.4 if is_bump else 1.8
                else:
                    h_pen = 0.5 if state == "ACTIVE" else 0.0
                hazard_penalty += h_pen
                hit_potholes.append({
                    "cell_id": p["cell_id"],
                    "label": p.get("label") or p["cell_id"],
                    "hazard_type": "speed_bump" if is_bump else "pothole",
                    "state": state,
                    "jolt_count": p.get("jolt_count", 0),
                    "distance_m": round(d),
                    "penalty_mins": round(h_pen, 1),
                })

        hit_uturns = []
        for g in uturn_gaps or []:
            if g.get("status") not in ("CONGESTED", "BARRICADED"):
                continue
            d = point_to_polyline_m(g["lat"], g["lon"], polyline)
            if d <= corridor_radius_m:
                hit_uturns.append({
                    "gap_id": g["gap_id"],
                    "name": g.get("name", g["gap_id"]),
                    "status": g["status"],
                    "penalty_mins": g.get("penalty_mins"),
                    "distance_m": round(d),
                })

        hit_floods = []
        flood_penalty = 0.0
        for z in self.list_floods(cur):
            if z["severity"] == FloodSeverity.CLEARED.value:
                continue
            d = point_to_polyline_m(z["lat"], z["lon"], polyline)
            if d <= max(corridor_radius_m, z["radius_m"]):
                base_f_pen = float(z["penalty_mins"])
                if is_night:
                    if z["severity"] == FloodSeverity.FLOODED_IMPASSABLE.value:
                        f_pen = 35.0
                    elif z["severity"] == FloodSeverity.WATERLOGGED.value:
                        f_pen = 13.0
                    else:
                        f_pen = 4.5
                else:
                    f_pen = base_f_pen
                flood_penalty += f_pen
                hit_floods.append({
                    **z,
                    "distance_m": round(d),
                    "mode_penalty_mins": round(f_pen, 1),
                })

        hit_emergencies = []
        for em in self.list_corridors(closed_crossings, cur):
            if em["status"] != "ACTIVE":
                continue
            min_d = min(
                (point_to_polyline_m(wp[0], wp[1], polyline) for wp in em["waypoints"]),
                default=float("inf"),
            )
            if min_d <= corridor_radius_m:
                hit_emergencies.append({
                    "corridor_id": em["corridor_id"],
                    "name": em["name"],
                    "vehicle_type": em["vehicle_type"],
                    "eta_mins": em["eta_mins"],
                    "distance_m": round(min_d),
                })

        closed_penalty = sum(c["est_delay_mins"] for c in hit_crossings)
        uturn_base = sum((g["penalty_mins"] or 4.0) for g in hit_uturns)
        uturn_penalty = uturn_base * (1.25 if is_night else 1.0)
        total_risk_mins = round(closed_penalty + flood_penalty + uturn_penalty + hazard_penalty, 1)

        impassable_floods = [f for f in hit_floods if f["severity"] == FloodSeverity.FLOODED_IMPASSABLE.value]
        waterlogged_count = sum(1 for f in hit_floods if f["severity"] == FloodSeverity.WATERLOGGED.value)
        watch_flood_count = sum(1 for f in hit_floods if f["severity"] == FloodSeverity.WATCH.value)
        active_h_count = sum(1 for h in hit_potholes if h["state"] == "ACTIVE")
        watch_h_count = sum(1 for h in hit_potholes if h["state"] == "WATCH")

        roughness = (
            active_h_count * 14
            + watch_h_count * 7
            + len(impassable_floods) * 45
            + waterlogged_count * 20
            + watch_flood_count * 8
        )
        smoothness_score = max(0, int(round(100 - roughness * (1.25 if is_night else 1.0))))

        has_closed_gate = any(c["closed"] for c in hit_crossings)
        if impassable_floods:
            recommendation = "DETOUR_FLOOD"
        elif has_closed_gate:
            recommendation = "DETOUR_UNDERPASS"
        elif is_night and (active_h_count > 0 or watch_h_count >= 2 or waterlogged_count > 0):
            recommendation = "DETOUR_SMOOTH_NIGHT"
        elif total_risk_mins >= 5.0:
            recommendation = "CONSIDER_DETOUR"
        else:
            recommendation = "PROCEED_CAUTION" if (hit_potholes or hit_emergencies or hit_floods) else "ROUTE_CLEAR"

        return {
            "evaluated_at": cur.isoformat(timespec="seconds"),
            "travel_mode": eff_mode,
            "corridor_radius_m": corridor_radius_m,
            "recommendation": recommendation,
            "total_risk_mins": total_risk_mins,
            "closed_penalty_mins": round(closed_penalty, 1),
            "flood_penalty_mins": round(flood_penalty, 1),
            "hazard_penalty_mins": round(hazard_penalty, 1),
            "uturn_penalty_mins": round(uturn_penalty, 1),
            "impassable_flood_count": len(impassable_floods),
            "smoothness_score": smoothness_score,
            "crossings": hit_crossings,
            "closed_crossing_count": sum(1 for c in hit_crossings if c["closed"]),
            "hazards": hit_potholes,
            "uturns": hit_uturns,
            "floods": hit_floods,
            "emergency_corridors": hit_emergencies,
        }

    # -- flood-aware & smoothness-first day/night route planner
    def _score_candidates(
        self,
        candidates: List[dict],
        crossings: List[dict],
        closed_crossings: List[dict],
        pothole_cells: List[dict],
        uturn_gaps: List[dict],
        corridor_radius_m: float,
        cur: datetime,
        mode: str,
    ) -> List[dict]:
        is_night = mode == "night"
        scored = []
        for idx, cand in enumerate(candidates):
            base_mins = float(
                cand.get("base_night_mins" if is_night else "base_day_mins",
                         cand.get("base_mins", 24.0 + idx * 3.0))
            )
            ev = self.evaluate_route_hazards(
                polyline=cand["polyline"],
                crossings=crossings,
                closed_crossings=closed_crossings,
                pothole_cells=pothole_cells,
                uturn_gaps=uturn_gaps,
                corridor_radius_m=corridor_radius_m,
                now=cur,
                mode=mode,
            )
            impassable_count = ev["impassable_flood_count"]
            effective_cost = round(
                base_mins + ev["total_risk_mins"] + impassable_count * IMPASSABLE_DETOUR_PENALTY_MINS,
                1,
            )
            scored.append({
                "id": cand.get("id", f"route_{idx}"),
                "name": cand.get("name", f"Route {idx + 1}"),
                "description": cand.get("description", ""),
                "polyline": cand["polyline"],
                "base_mins": round(base_mins, 1),
                "total_eta_mins": round(base_mins + ev["total_risk_mins"], 1),
                "effective_cost_mins": effective_cost,
                "mode": mode,
                "evaluation": ev,
            })
        return sorted(scored, key=lambda r: (r["evaluation"]["impassable_flood_count"], r["effective_cost_mins"]))

    def plan_route(
        self,
        crossings: List[dict],
        closed_crossings: List[dict],
        pothole_cells: List[dict],
        uturn_gaps: List[dict],
        mode: str = "auto",
        prefer_detour: bool = False,
        corridor_radius_m: float = 350.0,
        candidates: Optional[List[dict]] = None,
        now: Optional[datetime] = None,
    ) -> dict:
        cur = _ensure_ist(now, self.clock)
        req_mode = (mode or "auto").strip().lower()
        if req_mode not in ("auto", "day", "night"):
            req_mode = "auto"
        night_now = is_night_ist(cur)
        eff_mode = resolve_travel_mode(req_mode, cur)
        routes = candidates or DEFAULT_KENGERI_MAJESTIC_ROUTES

        day_scored = self._score_candidates(
            routes, crossings, closed_crossings, pothole_cells, uturn_gaps, corridor_radius_m, cur, "day"
        )
        night_scored = self._score_candidates(
            routes, crossings, closed_crossings, pothole_cells, uturn_gaps, corridor_radius_m, cur, "night"
        )

        active_scored = night_scored if eff_mode == "night" else day_scored
        day_best = day_scored[0]
        night_best = night_scored[0]
        selected = active_scored[0]

        if prefer_detour:
            bypass = next((r for r in active_scored if r["id"] == "underpass_bypass"), None)
            if bypass is not None and bypass["evaluation"]["impassable_flood_count"] == 0:
                selected = bypass
            elif bypass is not None and selected["id"] == "direct":
                selected = bypass

        direct_active = next((r for r in active_scored if r["id"] == "direct"), active_scored[0])
        direct_impassable = [
            f for f in direct_active["evaluation"]["floods"]
            if f["severity"] == FloodSeverity.FLOODED_IMPASSABLE.value
        ]
        flood_detour_triggered = bool(direct_impassable) and selected["id"] != "direct"
        night_differs = night_best["id"] != day_best["id"]

        reasons = []
        if flood_detour_triggered:
            names = ", ".join(z["name"] for z in direct_impassable)
            reasons.append(f"Flood detour active: impassable zone on {direct_active['name']} ({names}).")
        elif direct_impassable:
            reasons.append("Warning: all routes intersect an impassable flood zone — lowest-penalty path shown.")
        if eff_mode == "night":
            if night_differs:
                extra = round(night_best["base_mins"] - day_best["base_mins"], 1)
                sign = f"+{extra}" if extra >= 0 else str(extra)
                reasons.append(
                    f"Night smoothness-first route chosen ({sign}m base vs Day route) to avoid potholes/bumps/floods."
                )
            else:
                reasons.append("Night smoothness-first scoring active (potholes, speed bumps & floods weighted heavily).")
        if prefer_detour and selected["id"] == "underpass_bypass":
            reasons.append("Underpass detour override enabled.")
        if not reasons:
            reasons.append(f"Fastest clear {eff_mode} route selected.")

        return {
            "evaluated_at": cur.isoformat(timespec="seconds"),
            "requested_mode": req_mode,
            "effective_mode": eff_mode,
            "is_night_ist": night_now,
            "prefer_detour": prefer_detour,
            "selected_id": selected["id"],
            "selected": selected,
            "day_best": day_best,
            "night_best": night_best,
            "direct_route": direct_active,
            "night_differs_from_day": night_differs,
            "flood_detour_triggered": flood_detour_triggered,
            "direct_flood_warning": {
                "impassable_count": len(direct_impassable),
                "flood_penalty_mins": direct_active["evaluation"]["flood_penalty_mins"],
                "zones": direct_impassable,
            },
            "reason": " ".join(reasons),
            "candidates": active_scored,
        }

