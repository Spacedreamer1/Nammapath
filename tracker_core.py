"""ISRI train tracker core: pure logic, no FastAPI imports (easy to test).

Time model
----------
Everything reads time from ONE Clock. Set clock.speed = 60 and a 30-minute
train run takes 30 real seconds, so you can verify closures / pings quickly.

Delay model
-----------
delay_mins = the train is held at the origin that long after "Depart".
It starts moving at depart_time + delay_mins and takes est_travel_mins to
reach the destination.
"""
import json
import math
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

IST = timezone(timedelta(hours=5, minutes=30))  # fixed offset: no tzdata needed on Windows

BBOX = (12.83, 77.45, 13.15, 77.78)  # south, west, north, east (Bengaluru geofence)
CLOSE_AHEAD_M = 800.0     # crossing closes when train is this close (along the track)
CLEAR_BEHIND_M = 100.0    # crossing reopens once the train is this far past it
T_MINUS_MINS = 5.0        # confirmation ping this long before the train arrives
AUTO_TOL_M = 300.0        # auto-schedule tolerance when track is straight station-to-station lines
AUTO_TOL_ACCURATE_M = 80.0  # ... and when real OSM track geometry is loaded (build_track.py)
MANUAL_TOL_M = 600.0      # accept crossings the dashboard sends within this of the track

# --- live (real-data) trains
LIVE_MAX_EXTRAPOLATE_S = 20 * 60   # never dead-reckon further than this past the last fix
LIVE_DEFAULT_SPEED_MPS = 8.0       # ~29 km/h, used for ETAs when a train reports 0 speed
OFF_CORRIDOR_M = 250.0             # fix farther than this from our 7-station track = position only
STALE_DROP_MINS = 30.0             # drop a live train whose last fix is older than this
CLUSTER_M = 50.0                   # OSM often has one crossing node PER parallel track: merge within this
NET_TOL_M = 25.0                   # crossing counts as "on the route" this close to real OSM track
NET_REUSE_TOL_M = 80.0             # keep the existing route while new fixes stay this close to it
NET_REBUILD_REMAINING_M = 1500.0   # ...and re-route when less than this is left of it

HERE = os.path.dirname(os.path.abspath(__file__))

# Used only if stations.json is missing. APPROXIMATE: replace with your own file.
DEFAULT_STATIONS = {
    "KGI": {"name": "Kengeri", "lat": 12.9177, "lon": 77.4836},
    "GBH": {"name": "GBH", "lat": 12.9375, "lon": 77.5030},
    "NYH": {"name": "Nayandahalli", "lat": 12.9420, "lon": 77.5200},
    "SBC": {"name": "KSR Bengaluru (Majestic)", "lat": 12.9780, "lon": 77.5726},
    "BNC": {"name": "Bengaluru Cantt", "lat": 12.9937, "lon": 77.5948},
    "BYPL": {"name": "Baiyappanahalli", "lat": 12.9905, "lon": 77.6528},
    "KJM": {"name": "Krishnarajapuram", "lat": 13.0010, "lon": 77.6960},
}
DEFAULT_TRACK = ["KGI", "GBH", "NYH", "SBC", "BNC", "BYPL", "KJM"]


def _as_ist(dt: datetime) -> datetime:
    return dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)


# ------------------------------------------------------------------ clock
class Clock:
    """Sim-able clock. now() = anchor + (real elapsed * speed)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.speed = 1.0
        self._anchor_real = time.time()
        self._anchor_sim = datetime.now(IST)

    def now(self) -> datetime:
        with self._lock:
            return self._anchor_sim + timedelta(seconds=(time.time() - self._anchor_real) * self.speed)

    def set_speed(self, speed: float) -> None:
        cur = self.now()  # rebase so changing speed never makes time jump
        with self._lock:
            self._anchor_sim, self._anchor_real, self.speed = cur, time.time(), max(0.1, float(speed))

    def jump(self, mins: float) -> None:
        cur = self.now()
        with self._lock:
            self._anchor_sim, self._anchor_real = cur + timedelta(minutes=mins), time.time()

    def set_time(self, dt: datetime) -> None:
        with self._lock:
            self._anchor_sim, self._anchor_real = _as_ist(dt), time.time()


def is_rush_hour(now: datetime) -> bool:
    h = _as_ist(now).hour
    return 8 <= h < 11 or 17 <= h < 21


def ping_interval_mins(now: datetime) -> float:
    return 10.0 if is_rush_hour(now) else 15.0


def ping_mode(now: datetime) -> str:
    return "rush_hour_10m" if is_rush_hour(now) else "off_peak_15m"


# --------------------------------------------------------------- geometry
def in_bbox(lat: float, lon: float) -> bool:
    s, w, n, e = BBOX
    return s <= lat <= n and w <= lon <= e


def bbox_distance_m(lat: float, lon: float) -> float:
    """Metres from a point to the Bengaluru box (0 if inside)."""
    s, w, n, e = BBOX
    dy = max(s - lat, 0.0, lat - n) * 110574.0
    dx = max(w - lon, 0.0, lon - e) * 111320.0 * math.cos(math.radians(lat))
    return math.hypot(dx, dy)


_BARRIER_RANK = {"full": 4, "double_half": 3, "half": 3, "yes": 3, "no": 2}


def cluster_crossings(raw: List[dict], radius_m: float = CLUSTER_M) -> List[dict]:
    """One real-world gate often appears as several OSM nodes (one per parallel track; Majestic yard has
    dozens). Merge nodes within radius_m of a cluster's first node. Keeps every member so route matching
    still works on the exact node positions. Barrier = most restrictive KNOWN value among members."""
    def d(a, b):
        kx = 111320.0 * math.cos(math.radians((a["lat"] + b["lat"]) / 2))
        return math.hypot((a["lon"] - b["lon"]) * kx, (a["lat"] - b["lat"]) * 110574.0)

    clusters: List[List[dict]] = []
    for c in sorted(raw, key=lambda c: (c["lat"], c["lon"], str(c.get("id")))):
        for cl in clusters:
            if d(cl[0], c) <= radius_m:
                cl.append(c)
                break
        else:
            clusters.append([c])
    out = []
    for cl in clusters:
        clat = sum(m["lat"] for m in cl) / len(cl)
        clon = sum(m["lon"] for m in cl) / len(cl)
        rep = min(cl, key=lambda m: d(m, {"lat": clat, "lon": clon}))   # a real node, so it sits on track
        known = [m.get("barrier", "unknown") for m in cl if m.get("barrier", "unknown") != "unknown"]
        barrier = max(known, key=lambda b: _BARRIER_RANK.get(b, 1)) if known else "unknown"
        cid = min(cl, key=lambda m: str(m.get("id")))["id"] if len(cl) > 1 else cl[0]["id"]
        named = next((m["name"] for m in cl if m.get("name") and not str(m["name"]).startswith("Level Crossing #")), None)
        out.append({"id": cid, "name": named or f"Level Crossing #{cid}", "lat": rep["lat"], "lon": rep["lon"],
                    "barrier": barrier, "merged": len(cl),
                    "members": [{"id": m["id"], "lat": m["lat"], "lon": m["lon"]} for m in cl]})
    return out


class Route:
    """Polyline in lat/lon. Distances in metres via a local flat projection."""

    def __init__(self, pts: List[Tuple[float, float]]) -> None:
        self.pts = pts
        self.lat0 = sum(p[0] for p in pts) / len(pts)
        self.kx = 111320.0 * math.cos(math.radians(self.lat0))
        self.ky = 110574.0
        self.xy = [self._xy(la, lo) for la, lo in pts]
        self.cum = [0.0]
        for (x1, y1), (x2, y2) in zip(self.xy, self.xy[1:]):
            self.cum.append(self.cum[-1] + math.hypot(x2 - x1, y2 - y1))
        self.length = self.cum[-1]

    def _xy(self, lat: float, lon: float) -> Tuple[float, float]:
        return (lon * self.kx, lat * self.ky)

    def point_at(self, s: float) -> Tuple[float, float]:
        s = max(0.0, min(self.length, s))
        for i in range(1, len(self.cum)):
            if s <= self.cum[i]:
                seg = self.cum[i] - self.cum[i - 1]
                f = 0.0 if seg == 0 else (s - self.cum[i - 1]) / seg
                (a, b), (c, d) = self.pts[i - 1], self.pts[i]
                return (a + (c - a) * f, b + (d - b) * f)
        return self.pts[-1]

    def project(self, lat: float, lon: float) -> Tuple[float, float]:
        """Return (distance_along_route_m, distance_from_route_m)."""
        px, py = self._xy(lat, lon)
        best_s, best_d = 0.0, float("inf")
        for i in range(1, len(self.xy)):
            (x1, y1), (x2, y2) = self.xy[i - 1], self.xy[i]
            dx, dy = x2 - x1, y2 - y1
            seg2 = dx * dx + dy * dy
            t = 0.0 if seg2 == 0 else max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / seg2))
            d = math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))
            if d < best_d:
                best_d, best_s = d, self.cum[i - 1] + t * math.sqrt(seg2)
        return best_s, best_d


class Track:
    """One ordered corridor (station list + optional curve waypoints)."""

    def __init__(self, stations: Dict[str, dict], order: List[str],
                 waypoints: Optional[Dict[str, list]] = None) -> None:
        self.stations = stations
        self.order = [c for c in order if c in stations]
        self.accurate = any(waypoints.values()) if waypoints else False
        self.pts: List[Tuple[float, float]] = []
        self.idx: Dict[str, int] = {}
        for i, code in enumerate(self.order):
            self.idx[code] = len(self.pts)
            self.pts.append((stations[code]["lat"], stations[code]["lon"]))
            if i + 1 < len(self.order):
                for wp in (waypoints or {}).get(f"{code}-{self.order[i + 1]}", []):
                    self.pts.append((float(wp[0]), float(wp[1])))

    def polyline(self) -> List[Tuple[float, float]]:
        return list(self.pts)

    def route(self, a: str, b: str) -> Route:
        if a not in self.stations or b not in self.stations:
            raise KeyError(f"unknown station: {a if a not in self.stations else b}")
        if a in self.idx and b in self.idx:
            i, j = self.idx[a], self.idx[b]
            pts = self.pts[i:j + 1] if i <= j else self.pts[j:i + 1][::-1]
            if len(pts) >= 2:
                return Route(pts)
        sa, sb = self.stations[a], self.stations[b]  # not on corridor: straight line
        return Route([(sa["lat"], sa["lon"]), (sb["lat"], sb["lon"])])


# ----------------------------------------------------------------- loaders
def load_stations(path: Optional[str] = None):
    """Accepts {"stations": {...}}, a flat {code: {...}}, or a list of {code,...}.
    Optional keys: "track": [codes...], "waypoints": {"KGI-GBH": [[lat,lon],...]}."""
    path = path or os.path.join(HERE, "stations.json")
    if not os.path.exists(path):
        return dict(DEFAULT_STATIONS), list(DEFAULT_TRACK), {}
    with open(path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    track, wps = list(DEFAULT_TRACK), {}
    if isinstance(raw, dict):
        track = raw.get("track", track)
        wps = raw.get("waypoints", {})
        raw = raw.get("stations", raw)
    if isinstance(raw, list):
        raw = {s.get("code") or s.get("id"): s for s in raw}
    stations = {}
    for code, s in raw.items():
        if isinstance(s, dict) and "lat" in s and "lon" in s:
            stations[code] = {"name": s.get("name", code), "lat": float(s["lat"]), "lon": float(s["lon"])}
            if s.get("osm_name"):
                stations[code]["osm_name"] = s["osm_name"]
    return stations, track, wps


def load_crossings(path: Optional[str] = None, merge_m: Optional[float] = CLUSTER_M) -> List[dict]:
    """merge_m=None returns the raw OSM nodes; default merges nodes closer than CLUSTER_M into one gate."""
    path = path or os.path.join(HERE, "crossings.json")
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    items = data.get("crossings") if isinstance(data, dict) else data
    raw = [c for c in (items or []) if isinstance(c.get("lat"), (int, float)) and isinstance(c.get("lon"), (int, float))]
    return cluster_crossings(raw, merge_m) if merge_m else raw


# ------------------------------------------------------------------ models
@dataclass
class SchedCrossing:
    id: str
    name: str
    lat: float
    lon: float
    s_m: float                # distance along this train's route
    t5_sent: bool = False
    member_ids: Tuple[str, ...] = ()  # raw OSM node IDs represented by this merged gate


@dataclass
class Train:
    train_id: str
    train_name: str
    from_station: str
    to_station: str
    est_travel_mins: float
    delay_mins: float
    route: Route
    depart_time: datetime
    crossings: Dict[str, SchedCrossing] = field(default_factory=dict)
    last_ping: Optional[datetime] = None
    next_ping: Optional[datetime] = None
    ping_count: int = 0
    periodic_count: int = 0
    # ---- real-data trains (fed by live_provider.LiveFeeder through TrainTracker.apply_fix)
    live: bool = False
    on_corridor: bool = True
    source: str = "sim"
    fix_s: float = 0.0                 # metres along route at fix_time
    fix_time: Optional[datetime] = None
    speed_mps: float = 0.0
    direction: int = 1                 # +1 = KGI -> KJM, -1 = KJM -> KGI
    fix_count: int = 0
    net_route: bool = False            # route came from the full rail network (any line), not the 7-station corridor

    @property
    def start_time(self) -> datetime:
        if self.live:
            return self.depart_time
        return self.depart_time + timedelta(minutes=self.delay_mins)

    def data_age_s(self, now: datetime) -> Optional[float]:
        if self.fix_time is None:
            return None
        return max(0.0, (_as_ist(now) - _as_ist(self.fix_time)).total_seconds())

    def progress(self, now: datetime) -> float:
        if self.live:
            return self.s_now(now) / max(self.route.length, 1.0)
        elapsed = (_as_ist(now) - _as_ist(self.start_time)).total_seconds() / 60.0
        return max(0.0, min(1.0, elapsed / max(self.est_travel_mins, 0.01)))

    def s_now(self, now: datetime) -> float:
        if self.live:  # dead-reckon from the last real fix, capped so a dead feed cannot run away
            dt = min(self.data_age_s(now) or 0.0, LIVE_MAX_EXTRAPOLATE_S)
            return max(0.0, min(self.route.length, self.fix_s + self.speed_mps * dt))
        return self.progress(now) * self.route.length

    def eta(self, s_m: float, now: Optional[datetime] = None) -> datetime:
        if self.live:
            cur = _as_ist(now) if now is not None else datetime.now(IST)
            v = self.speed_mps if self.speed_mps > 1.0 else LIVE_DEFAULT_SPEED_MPS
            return cur + timedelta(seconds=max(0.0, s_m - self.s_now(cur)) / v)
        frac = 0.0 if self.route.length == 0 else s_m / self.route.length
        return _as_ist(self.start_time) + timedelta(minutes=self.est_travel_mins * frac)


# ------------------------------------------------------------------ engine
class TrainTracker:
    def __init__(self, track: Track, crossings: List[dict], clock: Optional[Clock] = None,
                 network=None) -> None:
        self.track = track
        self.network = network                # rail_network.RailNetwork or None (corridor-only mode)
        self.all_crossings = crossings
        self.clock = clock or Clock()
        self.trains: Dict[str, Train] = {}
        self.pending: List[dict] = []
        self.stopped_log: List[dict] = []
        self.lock = threading.RLock()
        pts = track.polyline()
        self.fwd = Route(pts)                 # KGI -> KJM, used to place real GPS fixes
        self.rev = Route(pts[::-1])
        self.refresh_requests: set = set()    # live trains the feeder should re-poll NOW (T-5 confirmation)

    # -- lifecycle
    def depart(self, train_id: str, train_name: str, a: str, b: str,
               est_travel_mins: float, delay_mins: float) -> Train:
        with self.lock:
            now = self.clock.now()
            t = Train(train_id, train_name or f"Train {train_id}", a, b,
                      est_travel_mins, delay_mins, self.track.route(a, b), now)
            self._auto_schedule(t)
            self._api_ping(t, now, "departure")
            self.trains[train_id] = t
            return t

    def _auto_schedule(self, t: Train, tol: Optional[float] = None) -> None:
        """Server-side: attach every known crossing that lies on this train's route. A merged crossing
        matches if ANY of its OSM nodes is on the route (parallel-track nodes are not on this track)."""
        tol = tol or (AUTO_TOL_ACCURATE_M if self.track.accurate else AUTO_TOL_M)
        for c in self.all_crossings:
            best = None
            members = c.get("members") or [c]
            for m in members:
                s, d = t.route.project(m["lat"], m["lon"])
                if d <= tol and (best is None or s < best):
                    best = s
            if best is not None:
                m_ids = tuple(str(m["id"]) for m in members if "id" in m)
                self._add_crossing(
                    t, str(c["id"]), c.get("name") or f"LC #{c['id']}", c["lat"], c["lon"], best, m_ids
                )

    # -- REAL data: one GPS-ish fix for one train (from live_provider, or POST /live/fix)
    def apply_fix(self, f: dict) -> str:
        """f: train_no, lat, lon [, name, speed_kmh, delay_min, ts (aware datetime), direction (+1/-1),
        next_lat/next_lon (where it is heading), prev_name/next_name, source].
        Returns: 'tracking' | 'position_only' | 'approaching' | 'outside_geofence'."""
        with self.lock:
            now = self.clock.now()
            no = str(f["train_no"])
            lat, lon = float(f["lat"]), float(f["lon"])
            ahead = [(float(a[0]), float(a[1])) for a in (f.get("ahead") or [])]
            if not in_bbox(lat, lon):
                self.stop(no, "left_geofence")
                # still outside but about to come in? (its next stops are inside the box)
                return "approaching" if any(in_bbox(a, b) for a, b in ahead) else "outside_geofence"
            ts = _as_ist(f["ts"]) if f.get("ts") is not None else now
            ts = min(ts, now)                                  # clock skew: a fix cannot be from the future
            speed = max(0.0, float(f.get("speed_kmh") or 0.0)) / 3.6
            t = self.trains.get(no)
            if self.network is not None and ahead:
                r = self._apply_fix_network(no, f, lat, lon, ts, speed, now, ahead, t)
                if r:
                    return r                                   # placed on real track, gates armed
            s_fwd, dist = self.fwd.project(lat, lon)
            if dist > OFF_CORRIDOR_M:                          # another corridor: show it, no crossing logic
                route, s, direction, status = Route([(lat, lon), (lat, lon)]), 0.0, 1, "position_only"
            else:
                direction = f.get("direction")
                if direction not in (1, -1) and f.get("next_lat") is not None and f.get("next_lon") is not None:
                    s_next, d_next = self.fwd.project(float(f["next_lat"]), float(f["next_lon"]))
                    if d_next <= OFF_CORRIDOR_M and abs(s_next - s_fwd) > 20:
                        direction = 1 if s_next > s_fwd else -1
                if direction not in (1, -1):
                    prev_s_fwd = None
                    if t and t.live and t.on_corridor and not t.net_route:
                        prev_s_fwd = t.fix_s if t.direction == 1 else (t.route.length - t.fix_s)
                    if prev_s_fwd is not None and abs(s_fwd - prev_s_fwd) > 30:
                        direction = 1 if s_fwd > prev_s_fwd else -1
                    else:
                        direction = t.direction if (t and t.direction in (1, -1)) else 1
                route = self.fwd if direction == 1 else self.rev
                s = s_fwd if direction == 1 else route.length - s_fwd
                status = "tracking"
            rebuild = (t is None or not t.live or t.on_corridor != (status == "tracking")
                       or t.direction != direction or (status == "position_only"))
            if rebuild:
                t = Train(no, f.get("name") or f"Train {no}", str(f.get("prev_name") or "—"),
                          str(f.get("next_name") or "—"), 0.0, float(f.get("delay_min") or 0.0),
                          route, now, live=True, on_corridor=(status == "tracking"),
                          source=str(f.get("source") or "live"), direction=direction)
                if status == "tracking":
                    self._auto_schedule(t)
                self.trains[no] = t
            t.fix_s, t.fix_time, t.speed_mps = s, ts, speed
            t.delay_mins = float(f.get("delay_min") or 0.0)
            t.train_name = f.get("name") or t.train_name
            t.from_station = str(f.get("prev_name") or t.from_station)
            t.to_station = str(f.get("next_name") or t.to_station)
            t.fix_count += 1
            t.last_ping = now
            return status

    def _apply_fix_network(self, no, f, lat, lon, ts, speed, now, ahead, t) -> Optional[str]:
        """Any line in Bengaluru: route = real OSM track from here through the train's next stops."""
        if t is not None and t.live and t.net_route:
            s, d = t.route.project(lat, lon)
            if d <= NET_REUSE_TOL_M and t.route.length - s > NET_REBUILD_REMAINING_M:
                t.fix_s, t.fix_time, t.speed_mps = s, ts, speed        # same route: keep crossing/T-5 state
                self._touch(t, f, now)
                return "tracking"
        pts = self.network.route_through([(lat, lon)] + ahead)
        if not pts:
            return None
        route = Route(pts)
        nt = Train(no, f.get("name") or f"Train {no}", str(f.get("prev_name") or "—"), str(f.get("next_name") or "—"),
                   0.0, float(f.get("delay_min") or 0.0), route, now, live=True, on_corridor=True,
                   source=str(f.get("source") or "live"), direction=1, net_route=True)
        self._auto_schedule(nt, NET_TOL_M)
        if t is not None:                                              # re-route must not re-fire T-5 alerts
            for cid, c in nt.crossings.items():
                if cid in t.crossings and t.crossings[cid].t5_sent:
                    c.t5_sent = True
        nt.fix_s, nt.fix_time, nt.speed_mps = route.project(lat, lon)[0], ts, speed
        nt.fix_count = t.fix_count if t else 0
        self.trains[no] = nt
        self._touch(nt, f, now)
        return "tracking"

    @staticmethod
    def _touch(t: Train, f: dict, now: datetime) -> None:
        t.delay_mins = float(f.get("delay_min") or 0.0)
        t.train_name = f.get("name") or t.train_name
        t.from_station = str(f.get("prev_name") or t.from_station)
        t.to_station = str(f.get("next_name") or t.to_station)
        t.fix_count += 1
        t.last_ping = now

    def schedule(self, train_id: str, targets: List[dict]) -> Optional[int]:
        with self.lock:
            t = self.trains.get(train_id)
            if t is None:
                return None
            for c in targets:
                s, d = t.route.project(c["lat"], c["lon"])
                if d <= MANUAL_TOL_M:
                    self._add_crossing(t, str(c["crossing_id"]), c.get("name") or f"LC #{c['crossing_id']}",
                                       c["lat"], c["lon"], s, (str(c["crossing_id"]),))
            return len(t.crossings)

    @staticmethod
    def _add_crossing(t: Train, cid: str, name: str, lat: float, lon: float, s: float,
                      member_ids: Tuple[str, ...] = ()) -> None:
        if cid not in t.crossings:
            t.crossings[cid] = SchedCrossing(cid, name, lat, lon, s, member_ids=member_ids)

    def stop(self, train_id: str, reason: str = "manual") -> bool:
        with self.lock:
            t = self.trains.pop(train_id, None)
            if t:
                self.stopped_log.append({"train_id": train_id, "reason": reason})
            return t is not None

    def reset(self) -> None:
        with self.lock:
            self.trains.clear()
            self.pending.clear()
            self.stopped_log.clear()
            self.refresh_requests.clear()

    # -- pings (this is where the real API call would go)
    def _api_ping(self, t: Train, now: datetime, kind: str) -> None:
        """One external-API call. Batches: one call can serve several alerts."""
        # TODO: real status API call goes here, e.g. refresh t.delay_mins from live data.
        t.ping_count += 1
        if kind == "periodic":
            t.periodic_count += 1
        t.last_ping = now
        t.next_ping = now + timedelta(minutes=ping_interval_mins(now))

    def _emit(self, t: Train, now: datetime, reason: str, c: SchedCrossing) -> None:
        mins = round(max(0.0, (t.eta(c.s_m, now) - now).total_seconds() / 60.0), 1)
        self.pending.append({"train_id": t.train_id, "crossing_id": c.id, "name": c.name,
                             "reason": reason, "mins_to_crossing": mins})

    def _periodic(self, t: Train, now: datetime) -> None:
        self._api_ping(t, now, "periodic")
        s = t.s_now(now)
        ahead = [c for c in t.crossings.values() if c.s_m >= s - CLEAR_BEHIND_M]
        if ahead:
            c = min(ahead, key=lambda c: c.s_m)
            if (t.eta(c.s_m, now) - now).total_seconds() / 60 <= 2 * ping_interval_mins(now):
                self._emit(t, now, "periodic_guard", c)

    # -- the heartbeat: call from every endpoint (cheap)
    def tick(self) -> None:
        with self.lock:
            now = self.clock.now()
            for t in list(self.trains.values()):
                prog = t.progress(now)
                lat, lon = t.route.point_at(prog * t.route.length)
                if not in_bbox(lat, lon):
                    self.stop(t.train_id, "left_geofence")
                    continue
                if t.live:
                    if (t.data_age_s(now) or 0) > STALE_DROP_MINS * 60:
                        self.stop(t.train_id, "stale_feed")
                        continue
                elif prog >= 1.0:
                    self.stop(t.train_id, "arrived")
                    continue
                if not t.live and t.next_ping and now >= t.next_ping:
                    self._periodic(t, now)
                due = []
                for c in t.crossings.values():
                    mins = (t.eta(c.s_m, now) - now).total_seconds() / 60.0
                    if not c.t5_sent and 0 < mins <= T_MINUS_MINS and prog > 0:
                        c.t5_sent = True
                        due.append(c)
                if due and t.live:
                    self.refresh_requests.add(t.train_id)  # feeder re-polls it now: the T-5 confirmation
                elif due:
                    self._api_ping(t, now, "t5")  # ONE call confirms every crossing due this tick
                    for c in due:
                        self._emit(t, now, "t_minus_5m_confirmation", c)

    # -- read models
    def _closed(self, t: Train, now: datetime) -> List[SchedCrossing]:
        if now < t.start_time:
            return []
        s = t.s_now(now)
        return [c for c in t.crossings.values() if -CLEAR_BEHIND_M <= (c.s_m - s) <= CLOSE_AHEAD_M]

    def live(self) -> dict:
        with self.lock:
            self.tick()
            now = self.clock.now()
            trains, closed = [], []
            for t in self.trains.values():
                lat, lon = t.route.point_at(t.s_now(now))
                cl = self._closed(t, now)
                closed += [{"crossing_id": c.id, "name": c.name, "lat": c.lat, "lon": c.lon,
                            "train_id": t.train_id, "member_ids": list(c.member_ids)} for c in cl]
                trains.append({
                    "train_id": t.train_id, "train_name": t.train_name,
                    "from_station": t.from_station, "to_station": t.to_station,
                    "est_travel_mins": t.est_travel_mins, "delay_mins": t.delay_mins,
                    "progress": round(t.progress(now), 4),
                    "current_lat": lat, "current_lon": lon,
                    "secs_since_ping": int((now - t.last_ping).total_seconds()) if t.last_ping else None,
                    "ping_count": t.ping_count, "periodic_pings": t.periodic_count,
                    "crossings_scheduled": len(t.crossings),
                    "held_at_origin": now < t.start_time,
                    "live": t.live, "on_corridor": t.on_corridor, "source": t.source,
                    "speed_kmh": round(t.speed_mps * 3.6, 1) if t.live else None,
                    "data_age_s": int(t.data_age_s(now)) if t.live and t.fix_time else None,
                    "fix_count": t.fix_count,
                    "direction": t.direction,
                })
            return {"trains": trains, "closed_crossings": closed,
                    "sim_speed": self.clock.speed, "sim_time": now.isoformat(timespec="seconds")}

    def drain_refresh_requests(self) -> List[str]:
        with self.lock:
            ids, self.refresh_requests = sorted(self.refresh_requests), set()
            return [i for i in ids if i in self.trains]

    def drain_pings(self) -> dict:
        with self.lock:
            self.tick()
            now = self.clock.now()
            due, self.pending = self.pending, []
            return {"mode": ping_mode(now), "interval_mins": ping_interval_mins(now),
                    "total_tracked": sum(len(t.crossings) for t in self.trains.values()),
                    "due_pings": due}

    def check_crossing(self, crossing_id: Optional[str], lat: Optional[float], lon: Optional[float]) -> dict:
        with self.lock:
            self.tick()
            now = self.clock.now()
            cid_s = str(crossing_id) if crossing_id is not None else None
            best = None  # (wait_mins, status, train_id, train_name)
            for t in self.trains.values():
                c = None
                if cid_s is not None:
                    c = t.crossings.get(cid_s)
                    if c is None:
                        c = next((x for x in t.crossings.values() if cid_s in x.member_ids), None)
                if c is None and lat is not None and lon is not None:
                    c = next((x for x in t.crossings.values()
                              if abs(x.lat - lat) < 0.0015 and abs(x.lon - lon) < 0.0015), None)
                if c is None:
                    continue
                gap = c.s_m - t.s_now(now)
                mins_to = (t.eta(c.s_m, now) - now).total_seconds() / 60.0
                if now >= t.start_time and -CLEAR_BEHIND_M <= gap <= CLOSE_AHEAD_M:
                    cand = (max(0.0, mins_to) + 2.0, "CLOSED", t.train_id, t.train_name)  # +2 min to clear
                elif 0 < mins_to <= 15:
                    cand = (0.0, "APPROACHING", t.train_id, t.train_name)
                else:
                    continue
                if best is None or (cand[1] == "CLOSED" and best[1] != "CLOSED") or \
                        (cand[1] == best[1] and cand[0] < best[0]):
                    best = cand
            if best is None:
                return {"status": "OPEN", "delay_mins": 0, "train_id": None, "train_name": None}
            return {"status": best[1], "delay_mins": round(best[0], 1), "train_id": best[2], "train_name": best[3]}


def build_default_tracker(clock: Optional[Clock] = None) -> TrainTracker:
    stations, order, wps = load_stations()
    network = None
    if os.path.exists(os.path.join(HERE, "rail_raw_v2.json")):
        try:
            from rail_network import RailNetwork   # imported here: rail_network itself imports tracker_core
            network = RailNetwork.from_file()
        except Exception as e:  # noqa: BLE001  never block startup; corridor-only mode still works
            print(f"[ISRI] rail network not loaded ({e}); live trains limited to the 7-station corridor")
    return TrainTracker(Track(stations, order, wps), load_crossings(), clock, network)
