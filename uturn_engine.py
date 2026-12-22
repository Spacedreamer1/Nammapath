"""A.2  U-turn & median-gap penalties.   Pure Python, no web framework, no hardware.

Two things go wrong at a median gap on a Bengaluru arterial:
  1. DWELL   - at peak hours the queue to turn is minutes long, so the "short" U-turn route is slower
               than the longer one. We learn dwell per gap, per hour of day (weekday / weekend).
  2. BARRICADE - police close a gap with barricades, often without notice. The route app sends drivers
               to the gap, they cannot turn, and drive on. When 5+ UNIQUE drivers skip a gap that the app
               planned a U-turn at (and fewer than 2 manage to turn), the gap is marked BARRICADED and the
               router stops sending people there until 2 unique drivers turn successfully again (or 8 h pass).

Drivers are counted by a daily-salted hash token, so one phone cannot fake a crowd and nothing
identifies a person across days (same idea as isri_mvp.get_daily_driver_token).

Client contract: the phone summarises one pass of a gap as
    approach_heading_deg, exit_heading_deg, dwell_s, speed_kmph, planned
and `classify()` turns that into "uturn" | "skip" | "ignored".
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

# ---- tunables (Bengaluru heuristics: change here, tests read these names)
BASE_UTURN_S = 20.0            # the turn itself with no queue
PRIOR_DWELL_PEAK_S = 90.0      # used until real data exists (08-11 and 17-21 IST)
PRIOR_DWELL_OFF_S = 30.0
CONGESTED_DWELL_S = 180.0      # >= 3 min queue = CONGESTED
DWELL_MIN_S, DWELL_MAX_S = 2.0, 900.0   # outside this a "dwell" is a GPS glitch or a parked car
DWELL_CLIP_S = 600.0           # one 40-minute breakdown must not poison the average
EMA_ALPHA = 0.3
LEARNED_MIN_POINTS = 3
BARRICADE_SKIPS = 5            # unique drivers who skipped a gap they were routed to
BARRICADE_WINDOW_MIN = 45
RECOVER_COMPLETED = 2          # unique successful U-turns that reopen it
BARRICADE_TTL_H = 8            # no skip for this long -> assume the barricade is gone
APPROACH_TOL_DEG = 45.0
SKIP_MIN_SPEED_KMPH = 5.0      # a stopped car is queueing, not skipping
MERGE_RADIUS_M = 30.0          # one drop within this of an existing gap (same direction) is the same gap
SALT = "isri-uturn-demo-salt"


class GapState(Enum):
    OPEN = "OPEN"
    BARRICADED = "BARRICADED"


# ------------------------------------------------------------------ helpers
def _aware(ts: Optional[datetime], default: Callable[[], datetime]) -> datetime:
    if ts is None:
        return default().astimezone(IST)
    return ts.astimezone(IST) if ts.tzinfo else ts.replace(tzinfo=IST)


def _parse_iso_ist(s: str) -> datetime:
    dt = datetime.fromisoformat(s)
    return dt.astimezone(IST) if dt.tzinfo else dt.replace(tzinfo=IST)


def heading_diff(a: float, b: float) -> float:
    d = abs(a - b) % 360.0
    return min(d, 360.0 - d)


def is_peak(hour: int) -> bool:
    return 8 <= hour < 11 or 17 <= hour < 21


def bucket_key(ts: datetime) -> str:
    t = ts.astimezone(IST)
    return f"{'we' if t.weekday() >= 5 else 'wd'}{t.hour:02d}"


def driver_token(raw_device_id: str, ts: datetime) -> str:
    day = ts.astimezone(IST).strftime("%Y-%m-%d")
    return hashlib.sha256(f"{raw_device_id}:{day}:{SALT}".encode()).hexdigest()[:16]


def dist_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    kx = 111320.0 * math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot((lon1 - lon2) * kx, (lat1 - lat2) * 110574.0)


def classify(approach_heading_deg: float, exit_heading_deg: float, gap_heading_deg: float,
             dwell_s: float, speed_kmph: float, planned: bool) -> Tuple[str, str]:
    """One pass of a gap -> ("uturn" | "skip" | "ignored", why)."""
    if heading_diff(approach_heading_deg, gap_heading_deg) > APPROACH_TOL_DEG:
        return "ignored", "approached on the other carriageway"
    if heading_diff(exit_heading_deg, (approach_heading_deg + 180.0) % 360.0) <= APPROACH_TOL_DEG:
        if not (DWELL_MIN_S <= dwell_s <= DWELL_MAX_S):
            return "ignored", f"dwell {dwell_s:.0f}s outside {DWELL_MIN_S:.0f}-{DWELL_MAX_S:.0f}s (GPS glitch or parked)"
        return "uturn", "turned back through the gap"
    if heading_diff(exit_heading_deg, approach_heading_deg) <= APPROACH_TOL_DEG:
        if not planned:
            return "ignored", "just driving past; no U-turn was planned here"
        if speed_kmph < SKIP_MIN_SPEED_KMPH:
            return "ignored", "stationary (queueing), not skipping"
        return "skip", "was routed to turn here but drove straight on"
    return "ignored", "turned off elsewhere"


# ------------------------------------------------------------------ model
@dataclass
class UTurnGap:
    id: str
    name: str
    lat: float
    lon: float
    heading_deg: float                              # direction of travel of traffic approaching the gap
    buckets: Dict[str, dict] = field(default_factory=dict)       # "wd09" -> {"ema": s, "n": count}
    skips: Dict[str, str] = field(default_factory=dict)          # token -> iso ts (inside the window)
    completed: Dict[str, str] = field(default_factory=dict)      # token -> iso ts (inside the window)
    counted: Dict[str, str] = field(default_factory=dict)        # token -> iso ts: dwell already used today
    state: str = GapState.OPEN.value
    barricaded_at: Optional[str] = None
    last_skip_at: Optional[str] = None

    def to_dict(self) -> dict:
        return dict(self.__dict__)

    @staticmethod
    def from_dict(d: dict) -> "UTurnGap":
        return UTurnGap(**d)


# ------------------------------------------------------------------ engine
class UTurnEngine:
    def __init__(self, path: Optional[str] = None, clock: Optional[Callable[[], datetime]] = None) -> None:
        self.path = path
        self.clock = clock or (lambda: datetime.now(IST))
        self.gaps: Dict[str, UTurnGap] = {}
        self.lock = threading.RLock()
        self._seq = 0
        self._sim = 0
        if path:
            self.load()

    # -- persistence (atomic; small file, so save after every write is fine)
    def load(self) -> None:
        with self.lock:
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    d = json.load(f)
                self.gaps = {g["id"]: UTurnGap.from_dict(g) for g in d.get("gaps", [])}
                self._seq = int(d.get("seq", len(self.gaps)))
            except (OSError, ValueError, TypeError, KeyError):
                self.gaps, self._seq = {}, 0

    def save(self) -> None:
        if not self.path:
            return
        with self.lock:
            tmp = self.path + ".tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump({"seq": self._seq, "gaps": [g.to_dict() for g in self.gaps.values()]}, f)
                os.replace(tmp, self.path)
            except OSError:
                pass

    def has_gap(self, gap_id: str) -> bool:
        with self.lock:
            return gap_id in self.gaps

    # -- gaps
    def add_gap(self, name: str, lat: float, lon: float, heading_deg: float) -> Tuple[UTurnGap, bool]:
        """Returns (gap, created). A second drop at the same spot and direction returns the existing gap."""
        with self.lock:
            for g in self.gaps.values():
                if dist_m(g.lat, g.lon, lat, lon) <= MERGE_RADIUS_M and heading_diff(g.heading_deg, heading_deg) <= APPROACH_TOL_DEG:
                    return g, False
            self._seq += 1
            gid = f"UT{self._seq:03d}"
            g = UTurnGap(gid, name or f"U-turn gap {gid}", lat, lon, heading_deg % 360.0)
            self.gaps[gid] = g
            self.save()
            return g, True

    def remove_gap(self, gap_id: str) -> bool:
        with self.lock:
            ok = self.gaps.pop(gap_id, None) is not None
            self.save()
            return ok

    # -- events
    def record(self, gap_id: str, raw_device_id: str, event: str, dwell_s: Optional[float] = None,
               ts: Optional[datetime] = None) -> Tuple[bool, str]:
        """event: "uturn" (needs dwell_s) or "skip". Returns (accepted, message)."""
        with self.lock:
            g = self.gaps.get(gap_id)
            if g is None:
                return False, f"unknown gap {gap_id}"
            now = _aware(ts, self.clock)
            self._prune(g, now)
            tok = driver_token(raw_device_id, now)
            if event == "uturn":
                if dwell_s is None or not (DWELL_MIN_S <= dwell_s <= DWELL_MAX_S):
                    return False, "Ignored: dwell outside the believable range"
                g.completed[tok] = now.isoformat()
                if tok in g.counted:
                    msg = "Accepted (success counted; dwell already used for this device today)"
                else:
                    g.counted[tok] = now.isoformat()
                    b = g.buckets.setdefault(bucket_key(now), {"ema": float(min(dwell_s, DWELL_CLIP_S)), "n": 0})
                    x = float(min(dwell_s, DWELL_CLIP_S))
                    b["ema"] = x if b["n"] == 0 else (1 - EMA_ALPHA) * b["ema"] + EMA_ALPHA * x
                    b["n"] += 1
                    msg = "Accepted (U-turn)"
            elif event == "skip":
                g.skips[tok] = now.isoformat()
                g.last_skip_at = now.isoformat()
                msg = "Accepted (skip)"
            else:
                return False, f"Unknown event: {event}"
            self._evaluate(g, now)
            self.save()
            return True, f"{msg}. State: {self.status(g, now)}"

    def record_pass(self, gap_id: str, raw_device_id: str, approach_heading_deg: float, exit_heading_deg: float,
                    dwell_s: float, speed_kmph: float, planned: bool, ts: Optional[datetime] = None) -> Tuple[bool, str, str]:
        """Phone sends one summarised pass; we classify and record it. Returns (accepted, kind, message)."""
        with self.lock:
            g = self.gaps.get(gap_id)
            if g is None:
                return False, "ignored", f"unknown gap {gap_id}"
            kind, why = classify(approach_heading_deg, exit_heading_deg, g.heading_deg, dwell_s, speed_kmph, planned)
            if kind == "ignored":
                return False, kind, f"Ignored: {why}"
            ok, msg = self.record(gap_id, raw_device_id, kind, dwell_s if kind == "uturn" else None, ts)
            return ok, kind, msg

    # -- state machine
    def _prune(self, g: UTurnGap, now: datetime) -> None:
        cut = now - timedelta(minutes=BARRICADE_WINDOW_MIN)
        g.skips = {k: v for k, v in g.skips.items() if _parse_iso_ist(v) >= cut}
        g.completed = {k: v for k, v in g.completed.items() if _parse_iso_ist(v) >= cut}
        old = now - timedelta(hours=36)
        g.counted = {k: v for k, v in g.counted.items() if _parse_iso_ist(v) >= old}

    def _evaluate(self, g: UTurnGap, now: datetime) -> None:
        if g.state == GapState.BARRICADED.value:
            since = _parse_iso_ist(g.barricaded_at) if g.barricaded_at else now
            fresh_ok = sum(1 for v in g.completed.values() if _parse_iso_ist(v) >= since)
            last = _parse_iso_ist(g.last_skip_at) if g.last_skip_at else since
            if fresh_ok >= RECOVER_COMPLETED or now - last >= timedelta(hours=BARRICADE_TTL_H):
                g.state, g.barricaded_at = GapState.OPEN.value, None
                g.skips.clear()              # old skips must not instantly re-trigger a barricade
        elif len(g.skips) >= BARRICADE_SKIPS and len(g.completed) < RECOVER_COMPLETED:
            g.state, g.barricaded_at = GapState.BARRICADED.value, now.isoformat()

    # -- dwell model
    def dwell_s(self, g: UTurnGap, now: datetime) -> Tuple[float, int, str]:
        """(expected queue seconds, data points behind it, 'learned'|'learning'|'prior')."""
        key = bucket_key(now)
        b = g.buckets.get(key)
        if b and b["n"] > 0:
            return b["ema"], b["n"], "learned" if b["n"] >= LEARNED_MIN_POINTS else "learning"
        t = now.astimezone(IST)
        daytype = key[:2]
        near = [g.buckets[k] for h in (t.hour - 1, t.hour + 1) if 0 <= h < 24
                for k in [f"{daytype}{h:02d}"] if k in g.buckets and g.buckets[k]["n"] > 0]
        if near:   # neighbouring hours are a better guess than a fixed prior
            return sum(x["ema"] for x in near) / len(near), sum(x["n"] for x in near), "learning"
        return (PRIOR_DWELL_PEAK_S if is_peak(t.hour) else PRIOR_DWELL_OFF_S), 0, "prior"

    def status(self, g: UTurnGap, now: datetime) -> str:
        if g.state == GapState.BARRICADED.value:
            return "BARRICADED"
        return "CONGESTED" if self.dwell_s(g, now)[0] >= CONGESTED_DWELL_S else "OPEN"

    # -- answers for the router
    def penalty(self, gap_id: str, now: Optional[datetime] = None) -> Optional[dict]:
        with self.lock:
            g = self.gaps.get(gap_id)
            if g is None:
                return None
            now = _aware(now, self.clock)
            self._prune(g, now)
            self._evaluate(g, now)          # TTL recovery happens even if nobody reports anything
            st = self.status(g, now)
            dwell, n, conf = self.dwell_s(g, now)
            if st == "BARRICADED":
                since = (_parse_iso_ist(g.barricaded_at).strftime("%H:%M")
                         if g.barricaded_at else "")
                return {"gap_id": g.id, "name": g.name, "status": st, "penalty_mins": None, "dwell_s": None,
                        "data_points": n, "confidence": conf,
                        "skips_in_window": len(g.skips), "completed_in_window": len(g.completed),
                        "reason": f"{len(g.skips)} drivers skipped this gap; treat as closed"
                                  f"{' since ' + since + ' IST' if since else ''}"}
            reason = {"OPEN": f"about {dwell:.0f}s queue at this hour", "CONGESTED": f"long queue (~{dwell/60:.1f} min) at this hour"}[st]
            return {"gap_id": g.id, "name": g.name, "status": st,
                    "penalty_mins": round((dwell + BASE_UTURN_S) / 60.0, 1), "dwell_s": round(dwell),
                    "data_points": n, "confidence": conf,
                    "skips_in_window": len(g.skips), "completed_in_window": len(g.completed), "reason": reason}

    def snapshot(self, now: Optional[datetime] = None) -> List[dict]:
        with self.lock:
            now = _aware(now, self.clock)
            out = []
            for g in self.gaps.values():
                p = self.penalty(g.id, now)
                out.append({**p, "lat": g.lat, "lon": g.lon, "heading_deg": g.heading_deg,
                            "barricade_skips_needed": BARRICADE_SKIPS})
            return out

    def rank(self, candidates: List[dict], now: Optional[datetime] = None,
             fallback_mins: Optional[float] = None) -> dict:
        """candidates: [{"gap_id", "base_mins"}]  base_mins = trip time using that gap, queue excluded.
        fallback_mins: trip time with NO U-turn (the long way round), if there is one."""
        with self.lock:
            now = _aware(now, self.clock)
            options, blocked, unknown = [], [], []
            for c in candidates:
                p = self.penalty(c["gap_id"], now)
                if p is None:
                    unknown.append(c["gap_id"])
                elif p["status"] == "BARRICADED":
                    blocked.append({"gap_id": p["gap_id"], "name": p["name"], "reason": p["reason"]})
                else:
                    options.append({"gap_id": p["gap_id"], "name": p["name"], "status": p["status"],
                                    "queue_mins": p["penalty_mins"], "base_mins": c["base_mins"],
                                    "total_mins": round(c["base_mins"] + p["penalty_mins"], 1)})
            options.sort(key=lambda o: o["total_mins"])
            rec, why = None, ""
            if options:
                best = options[0]
                if fallback_mins is not None and best["total_mins"] >= fallback_mins:
                    rec = "TAKE_ALTERNATIVE"
                    why = f"every open gap costs {best['total_mins']}+ min; the long way round is {fallback_mins} min"
                else:
                    rec = best["gap_id"]
                    why = f"{best['name']}: {best['total_mins']} min including ~{best['queue_mins']} min turn"
                    if len(options) > 1:
                        why += f" (saves {round(options[1]['total_mins'] - best['total_mins'], 1)} min vs {options[1]['name']})"
            elif fallback_mins is not None:
                rec, why = "TAKE_ALTERNATIVE", "all candidate gaps are barricaded"
            else:
                why = "no usable gap"
            return {"recommended": rec, "reason": why, "options": options, "blocked": blocked, "unknown": unknown}

    # -- demo helper: pretend N unique drivers did something (the dashboard buttons use this)
    def simulate(self, gap_id: str, kind: str, now: Optional[datetime] = None) -> Tuple[int, str]:
        with self.lock:
            now = _aware(now, self.clock)
            plan = {"rush": [("uturn", 220.0 + 15 * i) for i in range(5)],
                    "barricade": [("skip", None)] * BARRICADE_SKIPS,
                    "reopen": [("uturn", 40.0)] * RECOVER_COMPLETED}.get(kind)
            if plan is None:
                return 0, f"unknown simulation {kind!r}"
            n = 0
            for ev, dwell in plan:
                self._sim += 1
                ok, _ = self.record(gap_id, f"sim-{self._sim}", ev, dwell, now)
                n += ok
            return n, f"{n} simulated drivers ({kind})"
