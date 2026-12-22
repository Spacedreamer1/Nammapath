"""Real-time train feed for ISRI.  No FastAPI imports; stdlib only (urllib), so nothing new to pip install.

Pieces
------
LiveFix            one normalised position report for one train
RailRadarProvider  https://railradar.in/docs  (GET /v1/trains/{n}/live, GET /v1/stations/{c}/live)
MockProvider       offline: moves fake trains along YOUR track so you can test everything with no key
QuotaGuard         counts every HTTP call, persists to quota_state.json, refuses calls past the monthly cap
LiveFeeder         background thread: polls on the 10/15-min ping schedule, plus an immediate re-poll when the
                   tracker raises a T-5 confirmation. Discovery of which trains to watch is cheap and optional.

Environment variables (all optional)
------------------------------------
ISRI_LIVE=off|mock|railradar     default off  (nothing starts, tests/dev unaffected)
RAILRADAR_API_KEY=...            needed for railradar
ISRI_WATCH=16536,12608           train numbers to always follow
ISRI_DISCOVER=SBC,YPR,KJM        stations whose live board is scanned for trains to follow ("" = never).
                                 Pick one per entry line (Majestic, Yesvantpur, KR Puram ...) - each scan = 1 call
ISRI_DISCOVER_EVERY_MINS=60      how often to scan
ISRI_MONTHLY_QUOTA=500           free plan = 500 requests / month
"""
import json
import math
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from tracker_core import HERE, IST, bbox_distance_m, in_bbox, ping_interval_mins

RR_BASE = "https://api.railradar.in"


class ProviderError(Exception):
    pass


class QuotaExceeded(ProviderError):
    pass


# ---------------------------------------------------------------- data model
@dataclass
class LiveFix:
    train_no: str
    lat: float
    lon: float
    name: str = ""
    speed_kmh: float = 0.0
    delay_min: float = 0.0
    ts: Optional[datetime] = None
    next_lat: Optional[float] = None
    next_lon: Optional[float] = None
    prev_name: str = ""
    next_name: str = ""
    source: str = "live"
    ahead: Optional[list] = None       # [[lat, lon], ...] the train's next stops: tells us WHICH line it is on
    direction: Optional[int] = None    # +1 or -1 when known explicitly (prevents bounce stalls at endpoints)
    loop: bool = False                 # True for looping mock trains so the feeder does not retire them for 4 h

    def as_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v is not None and k != "loop"}


def _parse_ts(s) -> Optional[datetime]:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)
    except ValueError:
        return None


def _stop_xy(stop: dict):
    """RailRadar names the coordinate fields lat/lng on stations; accept a few spellings."""
    if not isinstance(stop, dict):
        return None
    lat = stop.get("lat", stop.get("latitude"))
    lon = stop.get("lng", stop.get("lon", stop.get("longitude")))
    if lat is None and isinstance(stop.get("coordinates"), dict):
        lat, lon = stop["coordinates"].get("lat"), stop["coordinates"].get("lng", stop["coordinates"].get("lon"))
    if lat is None and isinstance(stop.get("coordinates"), (list, tuple)) and len(stop["coordinates"]) == 2:
        lon, lat = stop["coordinates"]  # GeoJSON order
    return (float(lat), float(lon)) if lat is not None and lon is not None else None


# ---------------------------------------------------------------- quota
class QuotaGuard:
    """Hard stop on API calls. State survives restarts (quota_state.json next to the code)."""

    def __init__(self, monthly_limit: int = 500, path: Optional[str] = None, clock=None) -> None:
        self.limit = int(monthly_limit)
        self.path = path or os.path.join(HERE, "quota_state.json")
        self.clock = clock
        self.lock = threading.Lock()
        self.month, self.used, self.today, self.used_today = "", 0, "", 0
        self._load()

    def _now(self) -> datetime:
        return self.clock.now() if self.clock else datetime.now(IST)

    def _roll(self) -> None:
        n = self._now()
        m, d = n.strftime("%Y-%m"), n.strftime("%Y-%m-%d")
        if m != self.month:
            self.month, self.used = m, 0
        if d != self.today:
            self.today, self.used_today = d, 0

    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                d = json.load(f)
            self.month, self.used = d.get("month", ""), int(d.get("used", 0))
            self.today, self.used_today = d.get("today", ""), int(d.get("used_today", 0))
        except (OSError, ValueError):
            pass
        self._roll()

    def _save(self) -> None:
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"month": self.month, "used": self.used, "today": self.today,
                           "used_today": self.used_today}, f)
            os.replace(tmp, self.path)
        except OSError:
            pass

    @property
    def daily_cap(self) -> int:
        # an even spread would be limit/30; allow 2x so one busy day does not starve the rest
        return max(1, math.ceil(self.limit / 30 * 2))

    def spend(self, n: int = 1) -> None:
        with self.lock:
            self._roll()
            if self.used + n > self.limit:
                raise QuotaExceeded(f"monthly quota {self.limit} reached")
            if self.used_today + n > self.daily_cap:
                raise QuotaExceeded(f"daily budget {self.daily_cap} reached (keeps the month from running dry)")
            self.used += n
            self.used_today += n
            self._save()

    def status(self) -> dict:
        with self.lock:
            self._roll()
            return {"month": self.month, "used": self.used, "limit": self.limit,
                    "used_today": self.used_today, "daily_cap": self.daily_cap}


# ---------------------------------------------------------------- providers
class RailRadarProvider:
    name = "railradar"

    def __init__(self, api_key: str, quota: QuotaGuard, timeout: float = 15.0, clock=None) -> None:
        if not api_key:
            raise ProviderError("RAILRADAR_API_KEY is not set")
        self.key, self.quota, self.timeout, self.clock = api_key, quota, timeout, clock

    def _now(self) -> datetime:
        return self.clock.now() if self.clock else datetime.now(IST)

    def _get(self, path: str, params: Optional[dict] = None) -> dict:
        self.quota.spend(1)  # count BEFORE the call: a failed call still burns server-side quota
        url = RR_BASE + path + ("?" + urllib.parse.urlencode(params) if params else "")
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.key}",
                                                   "Accept": "application/json",
                                                   "User-Agent": "ISRI-MVP/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                body = json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            raise ProviderError(f"HTTP {e.code} for {path}") from e
        except (urllib.error.URLError, ValueError, TimeoutError) as e:
            raise ProviderError(f"{path}: {e}") from e
        if not body.get("success"):
            raise ProviderError(f"{path}: {body.get('error')}")
        return body["data"]

    # one request -> one position
    def fetch_train(self, train_no: str) -> Optional[LiveFix]:
        d = self._get(f"/v1/trains/{urllib.parse.quote(str(train_no))}/live", {"includeCoordinates": "true"})
        return self.parse_live(d)

    @staticmethod
    def parse_live(d: dict) -> Optional[LiveFix]:
        """Turn the documented /live payload into a LiveFix.

        The API gives the previous/next stop and how far past the last stop the train is
        (currentLocation.distanceFromOriginKm); we interpolate between the two surrounding route stops."""
        if d.get("status") not in ("running", "at-station", None) and not d.get("isLive", True):
            return None
        loc = d.get("currentLocation") or {}
        route = [s for s in (d.get("route") or []) if _stop_xy(s)]
        if not route:
            raise ProviderError("no station coordinates in reply (includeCoordinates not honoured?)")
        dist = loc.get("distanceFromOriginKm")
        pos, nxt, ahead_from = None, None, None
        if dist is not None:
            for i, (a, b) in enumerate(zip(route, route[1:])):
                da, db = a.get("distance"), b.get("distance")
                if da is None or db is None:
                    continue
                if da <= dist <= db:
                    f = 0.0 if db == da else (dist - da) / (db - da)
                    (la, oa), (lb, ob) = _stop_xy(a), _stop_xy(b)
                    pos = (la + (lb - la) * f, oa + (ob - oa) * f)
                    nxt, ahead_from = (lb, ob), i + 1
                    break
        if pos is None:  # fall back to the station it is at / last left
            code = loc.get("stationCode")
            idx = next((i for i, s in enumerate(route) if s.get("stationCode") == code), None)
            if idx is None:
                return None
            pos, ahead_from = _stop_xy(route[idx]), idx + 1
        ahead = []                      # upcoming stops, up to and including the first one outside Bengaluru
        for s in route[ahead_from:ahead_from + 25]:
            xy = _stop_xy(s)
            ahead.append([xy[0], xy[1]])
            if not in_bbox(*xy):
                break
        ts = _parse_ts(d.get("lastUpdatedAt"))
        return LiveFix(
            train_no=str(d.get("trainNumber")), name=d.get("trainName") or "",
            lat=pos[0], lon=pos[1], speed_kmh=float(loc.get("speedKmh") or 0.0),
            delay_min=float(d.get("delayMinutes") or loc.get("delayMinutes") or 0.0), ts=ts,
            next_lat=nxt[0] if nxt else None, next_lon=nxt[1] if nxt else None,
            prev_name=(d.get("previousHalt") or {}).get("stationName", ""),
            next_name=(d.get("nextHalt") or {}).get("stationName", ""), source="railradar", ahead=ahead or None)

    # one request -> several train numbers worth following
    def discover(self, station_code: str, hours: int = 2, horizon_mins: float = 90.0,
                 now: Optional[datetime] = None) -> List[str]:
        cur = now.astimezone(IST) if now is not None else self._now()
        d = self._get(f"/v1/stations/{urllib.parse.quote(station_code)}/live",
                      {"hours": str(hours), "includeIntermediate": "true"})
        out = []
        for row in d.get("trains", []):
            live = row.get("live") or {}
            if live.get("type") in ("cancelled", "not-started", "scheduled"):
                continue
            t = _parse_ts(live.get("expectedArrivalTime") or live.get("expectedDepartureTime"))
            if t and abs((t - cur).total_seconds()) > horizon_mins * 60:
                continue
            n = (row.get("train") or {}).get("number")
            if n:
                out.append(str(n))
        return out


class MockProvider:
    """Offline stand-in, driven by the tracker clock (so POST /sim/speed?x=60 works).
    MOCK1/MOCK2 bounce along your 7-station corridor. MOCK3 (needs the rail network) starts OUTSIDE
    Bengaluru on the Yelahanka line and runs in to Majestic: the case real trains are mostly in."""
    name = "mock"

    def __init__(self, track, clock, specs: Optional[List[dict]] = None, network=None) -> None:
        from tracker_core import Route
        self.fwd = Route(track.polyline())
        self.clock = clock
        self.t0 = clock.now()
        self.specs = specs or [
            {"train_no": "MOCK1", "name": "Mock Express (KGI→KJM)", "start_s": 0.0, "kmph": 48.0, "dir": 1, "delay": 3},
            {"train_no": "MOCK2", "name": "Mock Passenger (KJM→KGI)", "start_s": 0.0, "kmph": 36.0, "dir": -1, "delay": 0},
        ]
        self.net_routes: Dict[str, tuple] = {}     # train_no -> (Route, [(stop_s, lat, lon), ...])
        if network is not None and specs is None:
            self.specs.append({"train_no": "MOCK3", "name": "Mock Express (inbound via Yelahanka)", "kmph": 60.0,
                               "delay": 5, "loop": True,
                               "stops": [(13.3332, 77.5445), (13.105, 77.5919), (13.0425, 77.5862),
                                         (12.9782, 77.5696)]})
        for sp in self.specs:
            if sp.get("stops") and network is not None:
                pts = network.route_through(sp["stops"])
                if pts:
                    r = Route(pts)
                    self.net_routes[sp["train_no"]] = (r, [(r.project(a, b)[0], a, b) for a, b in sp["stops"]])

    def fetch_train(self, train_no: str) -> Optional[LiveFix]:
        sp = next((s for s in self.specs if s["train_no"] == train_no), None)
        if sp is None:
            return None
        now = self.clock.now()
        el = max(0.0, (now - self.t0).total_seconds())
        if train_no in self.net_routes:
            r, stops = self.net_routes[train_no]
            s = (sp["kmph"] / 3.6 * el) % r.length                 # loops: a new run starts outside again
            lat, lon = r.point_at(s)
            ahead = [[a, b] for ss, a, b in stops if ss > s + 10]
            return LiveFix(train_no=train_no, name=sp["name"], lat=lat, lon=lon, speed_kmh=sp["kmph"],
                           delay_min=float(sp["delay"]), ts=now, prev_name="Yelahanka Line", next_name="Majestic",
                           source="mock", ahead=ahead or None, loop=bool(sp.get("loop", True)))
        L = self.fwd.length
        s = (sp["start_s"] + sp["kmph"] / 3.6 * el) % (2 * L)  # bounce so the demo never ends
        going_fwd = (s <= L) == (sp["dir"] == 1)
        s_on_fwd = s if s <= L else 2 * L - s
        if sp["dir"] == -1:
            s_on_fwd = L - s_on_fwd
        lat, lon = self.fwd.point_at(s_on_fwd)
        step = 400.0
        ahead_s = min(L, s_on_fwd + step) if going_fwd else max(0.0, s_on_fwd - step)
        ahead = self.fwd.point_at(ahead_s)
        return LiveFix(
            train_no=sp["train_no"], name=sp["name"], lat=lat, lon=lon, speed_kmh=sp["kmph"],
            delay_min=float(sp["delay"]), ts=now, next_lat=ahead[0], next_lon=ahead[1],
            prev_name="KGI" if going_fwd else "KJM",
            next_name="KJM" if going_fwd else "KGI",
            source="mock", direction=(1 if going_fwd else -1), loop=True,
        )

    def discover(self, station_code: str, **_) -> List[str]:
        return [s["train_no"] for s in self.specs]


# ---------------------------------------------------------------- feeder
class LiveFeeder:
    """Polls provider on the same 10 min (rush) / 15 min (off-peak) rhythm as the rest of ISRI."""

    def __init__(self, tracker, provider, quota: QuotaGuard, watch: List[str], discover: List[str],
                 discover_every_mins: float = 30.0, tick_s: float = 2.0) -> None:
        self.tracker, self.provider, self.quota = tracker, provider, quota
        self.lock = threading.RLock()
        self.watch: Dict[str, dict] = {str(n): self._new_state() for n in watch}
        self.discover_codes, self.discover_every = list(discover), discover_every_mins
        self.next_discovery: Optional[datetime] = None
        self.tick_s = tick_s
        self.errors: List[str] = []
        self.polls = 0
        self.stop_evt = threading.Event()
        self.thread: Optional[threading.Thread] = None

    @staticmethod
    def _new_state(discovered: bool = False) -> dict:
        return {"next_poll": None, "retire_until": None, "seen_inside": False, "discovered": discovered,
                "phase": "new"}

    # -- control
    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.stop_evt.clear()
        self.thread = threading.Thread(target=self._run, name="isri-live-feeder", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_evt.set()

    def add(self, train_no: str, discovered: bool = False) -> None:
        with self.lock:
            self.watch.setdefault(str(train_no), self._new_state(discovered))

    def remove(self, train_no: str) -> None:
        with self.lock:
            self.watch.pop(str(train_no), None)
        self.tracker.stop(str(train_no), "unwatched")

    def watched_ids(self) -> List[str]:
        with self.lock:
            return list(self.watch.keys())

    def _err(self, msg: str) -> None:
        stamp = self.tracker.clock.now().strftime("%H:%M:%S")
        with self.lock:
            self.errors = (self.errors + [f"{stamp} {msg}"])[-20:]

    # -- one poll (also used directly by tests)
    def poll_train(self, train_no: str, now: Optional[datetime] = None) -> Optional[str]:
        now = now or self.tracker.clock.now()
        with self.lock:
            st = self.watch.setdefault(train_no, self._new_state())
        try:
            fix = self.provider.fetch_train(train_no)
        except QuotaExceeded as e:
            self._err(str(e))
            with self.lock:
                st["next_poll"] = now + timedelta(minutes=ping_interval_mins(now))
            return "quota"
        except ProviderError as e:
            self._err(f"{train_no}: {e}")
            with self.lock:
                st["next_poll"] = now + timedelta(minutes=ping_interval_mins(now))
            return "error"
        with self.lock:
            self.polls += 1
        if fix is None:  # train not running / not found today
            with self.lock:
                st["next_poll"] = now + timedelta(minutes=30)
            return "not_running"
        result = self.tracker.apply_fix(fix.as_dict())
        with self.lock:
            st["phase"] = result
            if result in ("tracking", "position_only"):
                st["seen_inside"] = True
                st["retire_until"] = None
                st["next_poll"] = now + timedelta(minutes=ping_interval_mins(now))
            elif result == "approaching":
                # still outside Bengaluru but heading in: sleep until ~12 min before it reaches the boundary,
                # so a train 3 h away costs 1-2 calls, not 15
                v = max(fix.speed_kmh, 30.0) / 3.6
                eta_min = bbox_distance_m(fix.lat, fix.lon) / v / 60.0
                wait = max(2.0, min(eta_min - 12.0, 60.0)) if eta_min > 14 else min(ping_interval_mins(now), 5.0)
                st["retire_until"] = None
                st["next_poll"] = now + timedelta(minutes=wait)
            elif fix.loop:
                # looping mock train finished a lap: check back shortly instead of retiring for 4 h
                st["seen_inside"] = False
                st["retire_until"] = None
                st["next_poll"] = now + timedelta(minutes=1)
            else:  # outside_geofence: leaving, or not coming in
                st["retire_until"] = now + timedelta(hours=4 if st["seen_inside"] else 1)
                st["seen_inside"] = False
                st["next_poll"] = st["retire_until"]
        return result

    def discover_once(self, now: Optional[datetime] = None) -> int:
        now = now or self.tracker.clock.now()
        added = 0
        for code in self.discover_codes:
            try:
                for n in self.provider.discover(code):
                    with self.lock:
                        if n not in self.watch:
                            self.watch[str(n)] = self._new_state(discovered=True)
                            added += 1
            except QuotaExceeded as e:
                self._err(str(e))
                break
            except ProviderError as e:
                self._err(f"discover {code}: {e}")
        with self.lock:
            self.next_discovery = now + timedelta(minutes=self.discover_every)
        return added

    def step(self) -> None:
        now = self.tracker.clock.now()
        if self.discover_codes and (self.next_discovery is None or now >= self.next_discovery):
            self.discover_once(now)
        immediate = set(self.tracker.drain_refresh_requests())  # T-5 confirmations
        with self.lock:
            items = list(self.watch.items())
        for n, st in items:
            if st["discovered"] and st["retire_until"] and now >= st["retire_until"] + timedelta(hours=1):
                with self.lock:
                    self.watch.pop(n, None)   # done for today; discovery re-adds it if it is due again
                continue
            due = st["next_poll"] is None or now >= st["next_poll"]
            if n in immediate or due:
                self.poll_train(n, now)

    def _run(self) -> None:
        while not self.stop_evt.is_set():
            try:
                self.step()
            except Exception as e:  # noqa: BLE001  never let the thread die
                self._err(f"feeder crashed once: {e!r}")
            self.stop_evt.wait(self.tick_s)

    def status(self) -> dict:
        now = self.tracker.clock.now()
        with self.lock:
            watching = {
                n: {
                    "next_poll": s["next_poll"].isoformat(timespec="seconds") if s["next_poll"] else None,
                    "phase": s["phase"],
                    "retired": bool(s["retire_until"] and now < s["retire_until"]),
                }
                for n, s in self.watch.items()
            }
            errors = list(self.errors[-5:])
            polls = self.polls
        return {"provider": self.provider.name, "running": bool(self.thread and self.thread.is_alive()),
                "quota": self.quota.status(), "polls": polls,
                "watching": watching,
                "discovering": self.discover_codes, "errors": errors}


def build_feeder_from_env(tracker) -> Optional[LiveFeeder]:
    mode = os.environ.get("ISRI_LIVE", "off").strip().lower()
    if mode in ("", "off", "0", "false"):
        return None
    quota = QuotaGuard(int(os.environ.get("ISRI_MONTHLY_QUOTA", "500")), clock=tracker.clock)
    watch = [x.strip() for x in os.environ.get("ISRI_WATCH", "").split(",") if x.strip()]
    disc = [x.strip() for x in os.environ.get("ISRI_DISCOVER", "").split(",") if x.strip()]
    every = float(os.environ.get("ISRI_DISCOVER_EVERY_MINS", "60"))
    if mode == "mock":
        prov = MockProvider(tracker.track, tracker.clock, network=tracker.network)
        watch = watch or [s["train_no"] for s in prov.specs]
        quota = QuotaGuard(10 ** 9, path=os.path.join(HERE, "quota_state_mock.json"), clock=tracker.clock)
    elif mode == "railradar":
        prov = RailRadarProvider(os.environ.get("RAILRADAR_API_KEY", ""), quota, clock=tracker.clock)
    else:
        raise ProviderError(f"ISRI_LIVE={mode!r}: use off, mock or railradar")
    return LiveFeeder(tracker, prov, quota, watch, disc, discover_every_mins=every)
