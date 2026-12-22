"""ISRI core: predictive railway crossing router + 5-jolt pothole/speed-bump consensus state machine.

All timestamps and daily privacy-salted driver tokens use IST (UTC+05:30) consistently
with tracker_core.py and uturn_engine.py.
"""
import hashlib
import json
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Callable, Dict, List, Optional, Tuple

IST = timezone(timedelta(hours=5, minutes=30))
HERE = os.path.dirname(os.path.abspath(__file__))


def _ensure_ist(dt: Optional[datetime], default: Optional[Callable[[], datetime]] = None) -> datetime:
    """Normalize naive or UTC/other aware datetimes into IST."""
    if dt is None:
        return (default() if default else datetime.now(IST)).astimezone(IST)
    return dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)


# ==============================================================================
# PART 1: "TRACK TRAINS, NOT GATES" — PREDICTIVE RAILWAY CROSSING ENGINE
# ==============================================================================

@dataclass
class TrainTelemetry:
    train_no: str
    station_a_dep: datetime          # When the train departed the upstream station
    distance_from_a_km: float        # Crossing distance from Station A
    avg_speed_kmph: float            # Live speed (fallback to scheduled speed)
    live_delay_mins: float = 0.0     # Shift window forward if running late
    is_goods_train: bool = False     # Goods trains get a longer clearance buffer
    data_stale: bool = False         # True if live GPS update > 10 mins old
    is_cancelled: bool = False


class CrossingRouter:
    def __init__(self, crossing_name: str, detour_extra_mins: float = 1.5):
        self.crossing_name = crossing_name
        self.detour_extra_mins = detour_extra_mins

    def _get_queue_buffer_mins(self, arrival_time: datetime) -> float:
        """Peak-hour queue clearance buffer (Bengaluru IST heuristic)."""
        hour = _ensure_ist(arrival_time).hour
        if 8 <= hour < 11 or 17 <= hour < 21:
            return 4.0  # Peak hours (IST)
        if 22 <= hour or hour < 7:
            return 1.0  # Off-peak night (IST)
        return 2.0      # Normal hours (IST)

    def _build_closure_windows(
        self, trains: List[TrainTelemetry]
    ) -> List[Tuple[datetime, datetime, str]]:
        """Computes and merges overlapping [close_time, open_time] windows."""
        raw_windows: List[Tuple[datetime, datetime, str]] = []

        for t in trains:
            if t.is_cancelled or t.avg_speed_kmph <= 0:
                continue

            dep_ist = _ensure_ist(t.station_a_dep)
            travel_hours = t.distance_from_a_km / t.avg_speed_kmph
            eta = dep_ist + timedelta(hours=travel_hours, minutes=t.live_delay_mins)

            # Adjust margins for stale telemetry or slower goods trains
            pre_close_mins = 6.0 if t.data_stale else 4.0
            post_open_mins = 5.0 if t.is_goods_train else (4.0 if t.data_stale else 2.0)

            close_time = eta - timedelta(minutes=pre_close_mins)
            open_time = eta + timedelta(minutes=post_open_mins)
            raw_windows.append((close_time, open_time, t.train_no))

        if not raw_windows:
            return []

        # Sort and merge overlapping closure windows
        raw_windows.sort(key=lambda w: w[0])
        merged = [raw_windows[0]]
        for close_t, open_t, label in raw_windows[1:]:
            last_close, last_open, last_label = merged[-1]
            if close_t <= last_open:
                merged[-1] = (last_close, max(last_open, open_t), f"{last_label}+{label}")
            else:
                merged.append((close_t, open_t, label))

        return merged

    def evaluate_route(
        self,
        base_drive_mins: float,
        current_time: datetime,
        trains: List[TrainTelemetry],
    ) -> Dict:
        now_ist = _ensure_ist(current_time)
        user_eta = now_ist + timedelta(minutes=base_drive_mins)
        windows = self._build_closure_windows(trains)
        queue_buffer = self._get_queue_buffer_mins(user_eta)

        penalty_mins = 0.0
        status = "GREEN"
        reason = "No approaching trains"

        for close_t, open_t, train_label in windows:
            # Case A: Arriving while gate is closed
            if close_t <= user_eta <= open_t:
                wait_left = (open_t - user_eta).total_seconds() / 60.0
                penalty_mins = wait_left + queue_buffer
                status = "RED"
                reason = f"Gate closed for train {train_label} (+{wait_left:.1f}m wait, +{queue_buffer:.1f}m queue)"
                break

            # Case B: Arriving within 2 mins before gate drops (don't race the gate)
            mins_to_close = (close_t - user_eta).total_seconds() / 60.0
            if 0 < mins_to_close <= 2.0:
                wait_left = (open_t - close_t).total_seconds() / 60.0
                penalty_mins = wait_left + queue_buffer
                status = "YELLOW"
                reason = f"Gate closing in {mins_to_close:.1f}m for train {train_label}"
                break

            # Case C: Arriving within 3 mins after gate opens (fading queue jam)
            mins_since_open = (user_eta - open_t).total_seconds() / 60.0
            if 0 < mins_since_open <= 3.0:
                penalty_mins = queue_buffer * (1.0 - mins_since_open / 3.0)
                status = "YELLOW"
                reason = f"Residual queue clearing after train {train_label}"
                break

        crossing_total = base_drive_mins + penalty_mins
        underpass_total = base_drive_mins + self.detour_extra_mins
        recommend_underpass = crossing_total > underpass_total

        return {
            "crossing": self.crossing_name,
            "status": status,
            "queue_buffer_mins": queue_buffer,
            "crossing_total_mins": round(crossing_total, 1),
            "underpass_total_mins": round(underpass_total, 1),
            "recommendation": "TAKE_UNDERPASS" if recommend_underpass else "TAKE_CROSSING",
            "time_saved_mins": round(max(0.0, crossing_total - underpass_total), 1),
            "reason": reason,
        }


# ==============================================================================
# PART 2: POTHOLE & SPEED-BUMP 5-JOLT CONSENSUS STATE MACHINE (ZERO HARDWARE)
# ==============================================================================

class PotholeState(Enum):
    WATCH = "WATCH"                 # 1-4 jolts (silent monitoring)
    ACTIVE = "ACTIVE"               # 5+ unique jolts (calm two-stage alert ON)
    LIKELY_FIXED = "LIKELY_FIXED"   # 7-9 smooth passes or 2 "Yes, Fixed" taps (audio OFF)
    ARCHIVED = "ARCHIVED"           # 10+ smooth passes (removed from active alerts)


def get_daily_driver_token(
    raw_device_id: str,
    secret_salt: str = "isri-demo-salt",
    ts: Optional[datetime] = None,
) -> str:
    """Privacy-safe SHA-256 token rotated daily (IST) for deduplication."""
    day_bucket = _ensure_ist(ts).strftime("%Y-%m-%d")
    payload = f"{raw_device_id}:{day_bucket}:{secret_salt}"
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


@dataclass
class PotholeCell:
    cell_id: str
    lane_heading_deg: float
    state: PotholeState = PotholeState.WATCH
    hazard_type: str = "pothole"   # "pothole" or "speed_bump"
    lat: Optional[float] = None
    lon: Optional[float] = None
    label: str = ""
    # Maps driver_token -> latest event timestamp (IST)
    jolts: Dict[str, datetime] = field(default_factory=dict)
    smooth_passes: Dict[str, datetime] = field(default_factory=dict)
    fixed_taps: Dict[str, datetime] = field(default_factory=dict)

    # Thresholds
    CONFIRM_JOLTS: int = 5
    LIKELY_FIXED_SMOOTH: int = 7
    ARCHIVE_SMOOTH: int = 10
    FIXED_TAPS_OVERRIDE: int = 2
    WINDOW_HOURS: int = 72

    def _prune(self, now: datetime) -> None:
        cutoff = now - timedelta(hours=self.WINDOW_HOURS)
        self.jolts = {k: _ensure_ist(v) for k, v in self.jolts.items() if _ensure_ist(v) >= cutoff}
        self.smooth_passes = {k: _ensure_ist(v) for k, v in self.smooth_passes.items() if _ensure_ist(v) >= cutoff}
        self.fixed_taps = {k: _ensure_ist(v) for k, v in self.fixed_taps.items() if _ensure_ist(v) >= cutoff}

    def _heading_matches(self, heading_deg: float, tolerance: float = 45.0) -> bool:
        diff = abs(heading_deg - self.lane_heading_deg) % 360.0
        return min(diff, 360.0 - diff) <= tolerance

    def record_event(
        self,
        raw_device_id: str,
        event_type: str,  # "jolt", "smooth", or "yes_fixed"
        speed_kmph: float,
        displacement_3s_m: float,
        heading_deg: float,
        timestamp: Optional[datetime] = None,
    ) -> Tuple[bool, str]:
        """Validates motion/heading gates and updates the pothole/speed-bump state machine."""
        now = _ensure_ist(timestamp)

        # Anti-traffic-jam & GPS jitter gates (skip only for explicit parked "yes_fixed" taps)
        if event_type in ("jolt", "smooth"):
            if speed_kmph < 15.0:
                return False, "Ignored: speed < 15 km/h (traffic/crawl filter)"
            if displacement_3s_m < 20.0:
                return False, "Ignored: displacement < 20m (GPS jitter filter)"
            if not self._heading_matches(heading_deg):
                return False, "Ignored: opposite/different lane heading"

        token = get_daily_driver_token(raw_device_id, ts=now)
        self._prune(now)

        if event_type == "jolt":
            self.jolts[token] = now
        elif event_type == "smooth":
            self.smooth_passes[token] = now
        elif event_type == "yes_fixed":
            self.fixed_taps[token] = now
        else:
            return False, f"Unknown event_type: {event_type}"

        self._evaluate_state()
        return True, f"Accepted ({event_type}). Current state: {self.state.value}"

    def _evaluate_state(self) -> None:
        jolt_count = len(self.jolts)
        smooth_count = len(self.smooth_passes)
        fixed_tap_count = len(self.fixed_taps)

        if self.state in (PotholeState.WATCH, PotholeState.ARCHIVED):
            if jolt_count >= self.CONFIRM_JOLTS:
                self.state = PotholeState.ACTIVE
                self.smooth_passes.clear()
                self.fixed_taps.clear()

        elif self.state == PotholeState.ACTIVE:
            if smooth_count >= self.LIKELY_FIXED_SMOOTH or fixed_tap_count >= self.FIXED_TAPS_OVERRIDE:
                self.state = PotholeState.LIKELY_FIXED
                self.jolts.clear()  # old jolts must not instantly re-trigger ACTIVE

        elif self.state == PotholeState.LIKELY_FIXED:
            if smooth_count >= self.ARCHIVE_SMOOTH:
                self.state = PotholeState.ARCHIVED
                self.jolts.clear()
            elif jolt_count >= self.CONFIRM_JOLTS:
                # Requires 5 distinct fresh jolts to re-confirm
                self.state = PotholeState.ACTIVE
                self.smooth_passes.clear()
                self.fixed_taps.clear()

    def snapshot(self, now: Optional[datetime] = None) -> dict:
        cur = _ensure_ist(now)
        self._prune(cur)
        return {
            "cell_id": self.cell_id,
            "hazard_type": self.hazard_type,
            "label": self.label or self.cell_id,
            "lat": self.lat,
            "lon": self.lon,
            "lane_heading_deg": self.lane_heading_deg,
            "state": self.state.value,
            "jolt_count": len(self.jolts),
            "smooth_count": len(self.smooth_passes),
            "fixed_tap_count": len(self.fixed_taps),
            "thresholds": {
                "confirm_jolts": self.CONFIRM_JOLTS,
                "likely_fixed_smooth": self.LIKELY_FIXED_SMOOTH,
                "archive_smooth": self.ARCHIVE_SMOOTH,
                "fixed_taps_override": self.FIXED_TAPS_OVERRIDE,
                "window_hours": self.WINDOW_HOURS,
            },
        }

    def to_dict(self) -> dict:
        return {
            "cell_id": self.cell_id,
            "lane_heading_deg": self.lane_heading_deg,
            "state": self.state.value,
            "hazard_type": self.hazard_type,
            "lat": self.lat,
            "lon": self.lon,
            "label": self.label,
            "jolts": {k: _ensure_ist(v).isoformat() for k, v in self.jolts.items()},
            "smooth_passes": {k: _ensure_ist(v).isoformat() for k, v in self.smooth_passes.items()},
            "fixed_taps": {k: _ensure_ist(v).isoformat() for k, v in self.fixed_taps.items()},
        }

    @staticmethod
    def from_dict(d: dict) -> "PotholeCell":
        state_raw = d.get("state", PotholeState.WATCH.value)
        try:
            state = PotholeState(state_raw)
        except ValueError:
            state = PotholeState.WATCH
        return PotholeCell(
            cell_id=str(d["cell_id"]),
            lane_heading_deg=float(d.get("lane_heading_deg", 0.0)),
            state=state,
            hazard_type=str(d.get("hazard_type", "pothole")),
            lat=float(d["lat"]) if d.get("lat") is not None else None,
            lon=float(d["lon"]) if d.get("lon") is not None else None,
            label=str(d.get("label", "")),
            jolts={k: _ensure_ist(datetime.fromisoformat(v)) for k, v in (d.get("jolts") or {}).items()},
            smooth_passes={k: _ensure_ist(datetime.fromisoformat(v)) for k, v in (d.get("smooth_passes") or {}).items()},
            fixed_taps={k: _ensure_ist(datetime.fromisoformat(v)) for k, v in (d.get("fixed_taps") or {}).items()},
        )


class PotholeStore:
    """Thread-safe, atomically persisted store for 5-jolt pothole & speed-bump cells."""

    def __init__(self, path: Optional[str] = None, clock: Optional[Callable[[], datetime]] = None) -> None:
        self.path = path
        self.clock = clock or (lambda: datetime.now(IST))
        self.cells: Dict[str, PotholeCell] = {}
        self.lock = threading.RLock()
        self._sim_seq = 0
        if path:
            self.load()

    def load(self) -> None:
        with self.lock:
            if not self.path or not os.path.exists(self.path):
                self.cells = {}
                return
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.cells = {c["cell_id"]: PotholeCell.from_dict(c) for c in data.get("cells", [])}
                self._sim_seq = int(data.get("sim_seq", 0))
            except (OSError, ValueError, TypeError, KeyError):
                self.cells = {}

    def save(self) -> None:
        if not self.path:
            return
        with self.lock:
            tmp = self.path + ".tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(
                        {"sim_seq": self._sim_seq, "cells": [c.to_dict() for c in self.cells.values()]},
                        f,
                        indent=1,
                    )
                os.replace(tmp, self.path)
            except OSError:
                pass

    def record_event(
        self,
        cell_id: str,
        lane_heading_deg: float,
        raw_device_id: str,
        event_type: str,
        speed_kmph: float,
        displacement_3s_m: float,
        heading_deg: float,
        hazard_type: str = "pothole",
        lat: Optional[float] = None,
        lon: Optional[float] = None,
        label: str = "",
        timestamp: Optional[datetime] = None,
    ) -> dict:
        norm_type = "speed_bump" if hazard_type in ("bump", "speed_bump") else "pothole"
        with self.lock:
            now = _ensure_ist(timestamp, self.clock)
            cell = self.cells.get(cell_id)
            if cell is None:
                cell = PotholeCell(
                    cell_id=cell_id,
                    lane_heading_deg=lane_heading_deg % 360.0,
                    hazard_type=norm_type,
                    lat=lat,
                    lon=lon,
                    label=label,
                )
                self.cells[cell_id] = cell
            else:
                if cell.lat is None and lat is not None:
                    cell.lat = lat
                if cell.lon is None and lon is not None:
                    cell.lon = lon
                if not cell.label and label:
                    cell.label = label
            accepted, message = cell.record_event(
                raw_device_id=raw_device_id,
                event_type=event_type,
                speed_kmph=speed_kmph,
                displacement_3s_m=displacement_3s_m,
                heading_deg=heading_deg,
                timestamp=now,
            )
            snap = cell.snapshot(now)
            self.save()
            return {"accepted": accepted, "message": message, "cell": snap}

    def simulate(self, cell_id: str, kind: str, timestamp: Optional[datetime] = None) -> dict:
        with self.lock:
            cell = self.cells.get(cell_id)
            if cell is None:
                return {"accepted": False, "message": f"Unknown cell {cell_id}", "cell": None}
            now = _ensure_ist(timestamp, self.clock)
            h = cell.lane_heading_deg
            plans = {
                "jolt": [("jolt", 35.0, 28.0, h)],
                "smooth": [("smooth", 40.0, 32.0, h)],
                "confirm": [("jolt", 35.0, 28.0, h)] * cell.CONFIRM_JOLTS,
                "likely_fixed": [("smooth", 42.0, 34.0, h)] * cell.LIKELY_FIXED_SMOOTH,
                "archive": [("smooth", 42.0, 34.0, h)] * cell.ARCHIVE_SMOOTH,
                "yes_fixed": [("yes_fixed", 0.0, 0.0, h)] * cell.FIXED_TAPS_OVERRIDE,
                "crawl_ignored": [("jolt", 6.0, 4.0, h)],
            }
            plan = plans.get(kind)
            if plan is None:
                return {"accepted": False, "message": f"Unknown simulation kind: {kind}", "cell": cell.snapshot(now)}
            accepted_n = 0
            last_msg = ""
            for ev, spd, disp, hd in plan:
                self._sim_seq += 1
                ok, last_msg = cell.record_event(
                    raw_device_id=f"sim-pothole-{self._sim_seq}",
                    event_type=ev,
                    speed_kmph=spd,
                    displacement_3s_m=disp,
                    heading_deg=hd,
                    timestamp=now,
                )
                if ok:
                    accepted_n += 1
            snap = cell.snapshot(now)
            self.save()
            return {
                "accepted": accepted_n > 0,
                "simulated_events": len(plan),
                "accepted_events": accepted_n,
                "message": last_msg,
                "cell": snap,
            }

    def snapshot(self, now: Optional[datetime] = None) -> List[dict]:
        with self.lock:
            cur = _ensure_ist(now, self.clock)
            return [c.snapshot(cur) for c in self.cells.values()]

    def delete_cell(self, cell_id: str) -> bool:
        with self.lock:
            removed = self.cells.pop(cell_id, None) is not None
            if removed:
                self.save()
            return removed

    def clear(self) -> int:
        with self.lock:
            n = len(self.cells)
            self.cells.clear()
            self.save()
            return n


# ==============================================================================
# QUICK SIMULATION DEMO
# ==============================================================================

if __name__ == "__main__":
    print("=== 1. RAILWAY CROSSING DEMO (Bengaluru Peak Hour — 18:00 IST) ===")
    now = datetime(2026, 12, 17, 18, 0, 0, tzinfo=IST)
    router = CrossingRouter(crossing_name="Kengeri-Side Level Crossing", detour_extra_mins=1.5)

    trains = [
        TrainTelemetry(
            train_no="16536",
            station_a_dep=now - timedelta(minutes=2),
            distance_from_a_km=6.0,
            avg_speed_kmph=36.0,   # ETA in 10 mins from dep -> 8 mins from now
            live_delay_mins=2.0,   # Runs 2m late -> ETA 10 mins from now
        )
    ]

    result = router.evaluate_route(base_drive_mins=9.0, current_time=now, trains=trains)
    for k, v in result.items():
        print(f"  {k}: {v}")

    print("\n=== 2. POTHOLE CONSENSUS STATE MACHINE DEMO ===")
    cell = PotholeCell(cell_id="h3_kengeri_01", lane_heading_deg=90.0)

    # 1. Traffic jam jolt should be ignored
    _, msg = cell.record_event("dev_0", "jolt", speed_kmph=5.0, displacement_3s_m=4.0, heading_deg=90.0, timestamp=now)
    print(f"  [Traffic Jam Filter] {msg}")

    # 2. 5 distinct drivers hit a jolt -> ACTIVE
    for i in range(1, 6):
        _, msg = cell.record_event(f"dev_{i}", "jolt", speed_kmph=35.0, displacement_3s_m=28.0, heading_deg=92.0, timestamp=now)
    print(f"  [After 5 unique jolts] {msg}")

    # 3. 7 distinct drivers pass smoothly -> LIKELY_FIXED
    for i in range(10, 17):
        _, msg = cell.record_event(f"dev_{i}", "smooth", speed_kmph=40.0, displacement_3s_m=33.0, heading_deg=88.0, timestamp=now)
    print(f"  [After 7 smooth passes] {msg}")

    # 4. 3 more smooth passes (total 10) -> ARCHIVED
    for i in range(17, 20):
        _, msg = cell.record_event(f"dev_{i}", "smooth", speed_kmph=42.0, displacement_3s_m=35.0, heading_deg=90.0, timestamp=now)
    print(f"  [After 10 smooth passes] {msg}")
