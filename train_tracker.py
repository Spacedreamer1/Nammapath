"""FastAPI router for live train tracking. All logic lives in tracker_core.py.

Endpoints:
  GET    /stations
  GET    /track
  POST   /train/depart
  POST   /train/schedule-crossings/{train_id}
  DELETE /train/{train_id}
  GET    /trains/live
  GET    /crossings/pending-pings
  GET    /crossing/check?lat=&lon=&crossing_id=
Real-data trains (set ISRI_LIVE=mock|railradar, see live_provider.py):
  GET    /live-feed/status          provider, API quota used, watched trains, last errors
  POST   /live-feed/watch?train_no=16536     follow a train number
  DELETE /live-feed/watch/{train_no}         stop following it
  POST   /live/fix                  push one position yourself (supports full OSM rail network routing)
Simulation helpers (for testing without waiting):
  GET    /sim
  POST   /sim/speed?x=60      run the clock 60x faster
  POST   /sim/jump?mins=30    skip ahead
  POST   /sim/hour?h=9        set time of day (test rush-hour vs off-peak pings)
  POST   /sim/reset           clear all trains
"""
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from live_provider import ProviderError, build_feeder_from_env
from tracker_core import IST, build_default_tracker, ping_mode

router = APIRouter()
tracker = build_default_tracker()
try:
    feeder = build_feeder_from_env(tracker)   # None unless ISRI_LIVE is mock / railradar
except ProviderError as _e:                   # e.g. key missing: keep the dashboard alive, say why
    print(f"[ISRI] live feed disabled: {_e}")
    feeder = None
if feeder:
    feeder.start()
    print(f"[ISRI] live feed ON ({feeder.provider.name}), watching {feeder.watched_ids()}")


class DepartReq(BaseModel):
    train_id: str
    train_name: str = ""
    from_station: str
    to_station: str
    est_travel_mins: float = 10.0
    delay_mins: float = 0.0


class ScheduleTarget(BaseModel):
    crossing_id: str
    name: str = ""
    lat: float
    lon: float
    progress_along_segment: Optional[float] = None  # ignored: server projects onto the real track


@router.get("/stations")
def stations():
    return {"stations": tracker.track.stations, "track": tracker.track.order}


@router.get("/track")
def track_geometry():
    """The polyline trains run on (draw it on the map to check it matches the rails)."""
    return {"accurate": tracker.track.accurate, "order": tracker.track.order,
            "polyline": [[a, b] for a, b in tracker.track.polyline()]}


@router.post("/train/depart")
def depart(req: DepartReq):
    if req.from_station == req.to_station:
        raise HTTPException(400, "from_station and to_station must differ")
    try:
        t = tracker.depart(req.train_id, req.train_name, req.from_station, req.to_station,
                           req.est_travel_mins, req.delay_mins)
    except KeyError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "train_id": t.train_id, "crossings_scheduled": len(t.crossings),
            "route_km": round(t.route.length / 1000, 2)}


@router.post("/train/schedule-crossings/{train_id}")
def schedule(train_id: str, targets: List[ScheduleTarget]):
    n = tracker.schedule(train_id, [x.model_dump() for x in targets])
    if n is None:
        raise HTTPException(404, f"train {train_id} is not being tracked")
    return {"scheduled_count": n}


@router.delete("/train/{train_id}")
def stop(train_id: str):
    if feeder is not None:
        feeder.remove(train_id)   # thread-safe: removes from watch list AND stops tracking
        return {"stopped": True}
    return {"stopped": tracker.stop(train_id)}


@router.get("/trains/live")
def trains_live():
    return tracker.live()


@router.get("/crossings/pending-pings")
def pending_pings():
    return tracker.drain_pings()


@router.get("/crossing/check")
def crossing_check(lat: Optional[float] = None, lon: Optional[float] = None,
                   crossing_id: Optional[str] = None):
    return tracker.check_crossing(crossing_id, lat, lon)


# ---------------------------------------------------------- simulation
@router.get("/sim")
def sim_state():
    now = tracker.clock.now()
    return {"speed": tracker.clock.speed, "time": now.isoformat(timespec="seconds"),
            "ping_mode": ping_mode(now)}


@router.post("/sim/speed")
def sim_speed(x: float = Query(1.0, gt=0, le=600)):
    tracker.clock.set_speed(x)
    return sim_state()


@router.post("/sim/jump")
def sim_jump(mins: float = Query(..., ge=0, le=1440)):
    tracker.clock.jump(mins)
    return sim_state()


@router.post("/sim/hour")
def sim_hour(h: int = Query(..., ge=0, le=23)):
    tracker.clock.set_time(tracker.clock.now().astimezone(IST).replace(hour=h, minute=0, second=0, microsecond=0))
    return sim_state()


@router.post("/sim/reset")
def sim_reset():
    tracker.reset()
    tracker.clock.set_speed(1.0)
    return {"ok": True}


# ---------------------------------------------------------- real-data trains
class FixReq(BaseModel):
    train_no: str
    lat: float
    lon: float
    name: str = ""
    speed_kmh: float = 0.0
    delay_min: float = 0.0
    direction: Optional[int] = None          # +1 KGI->KJM, -1 KJM->KGI; omit to infer
    next_lat: Optional[float] = None
    next_lon: Optional[float] = None
    prev_name: str = ""
    next_name: str = ""
    ahead: Optional[List[List[float]]] = None  # [[lat, lon], ...] upcoming stops for full OSM rail routing
    ts: Optional[datetime] = None            # when the position was measured (default: now)


@router.post("/live/fix")
def live_fix(req: FixReq):
    d = req.model_dump(exclude_none=True)
    d["source"] = "manual"
    if "ts" in d:
        d["ts"] = d["ts"].astimezone(IST) if d["ts"].tzinfo else d["ts"].replace(tzinfo=IST)
    return {"result": tracker.apply_fix(d)}


@router.get("/live-feed/status")
def live_feed_status():
    if feeder is None:
        return {"enabled": False, "hint": "set ISRI_LIVE=mock (offline demo) or ISRI_LIVE=railradar + RAILRADAR_API_KEY"}
    return {"enabled": True, **feeder.status()}


@router.post("/live-feed/watch")
def live_feed_watch(train_no: str):
    if feeder is None:
        raise HTTPException(409, "live feed is off (ISRI_LIVE)")
    feeder.add(train_no)
    return {"watching": feeder.watched_ids()}


@router.delete("/live-feed/watch/{train_no}")
def live_feed_unwatch(train_no: str):
    if feeder is None:
        raise HTTPException(409, "live feed is off (ISRI_LIVE)")
    feeder.remove(train_no)
    return {"watching": feeder.watched_ids()}
