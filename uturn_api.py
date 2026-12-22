"""FastAPI router for A.2 U-turn & median-gap penalties. All logic lives in uturn_engine.py.

  GET    /uturn/gaps                    every gap with live status + current queue penalty
  POST   /uturn/gaps                    drop a gap  {name, lat, lon, heading_deg}  (same spot+direction = same gap)
  DELETE /uturn/gaps/{gap_id}
  POST   /uturn/event                   one driver's pass of a gap (see EventReq); counted once per driver per day
  GET    /uturn/penalty/{gap_id}        minutes a U-turn there costs right now, or null if BARRICADED
  POST   /uturn/rank                    best gap among candidates, barricaded ones excluded
  POST   /uturn/sim/{gap_id}?kind=      demo: rush | barricade | reopen  (fake unique drivers)
State is kept in uturn_state.json (env ISRI_UTURN_STATE to move it).
"""
import os
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from tracker_core import HERE, IST, in_bbox
from uturn_engine import UTurnEngine

router = APIRouter()
engine = UTurnEngine(os.environ.get("ISRI_UTURN_STATE") or os.path.join(HERE, "uturn_state.json"))


class GapReq(BaseModel):
    name: str = ""
    lat: float
    lon: float
    heading_deg: float = 0.0          # direction of travel of traffic approaching the gap (0=N, 90=E)


class EventReq(BaseModel):
    gap_id: str
    raw_device_id: str
    event: str = "pass"               # "pass" (we classify it) | "uturn" | "skip"
    # for event="pass": one summarised pass of the gap
    approach_heading_deg: Optional[float] = None
    exit_heading_deg: Optional[float] = None
    dwell_s: Optional[float] = None   # seconds from reaching the gap to leaving it (needed for uturn)
    speed_kmph: float = 20.0
    planned: bool = True              # did ISRI route this driver to turn here?
    ts: Optional[datetime] = None


class Candidate(BaseModel):
    gap_id: str
    base_mins: float                  # whole trip via this gap, queue NOT included


class RankReq(BaseModel):
    candidates: List[Candidate]
    fallback_mins: Optional[float] = None


@router.get("/uturn/gaps")
def list_gaps():
    return {"gaps": engine.snapshot(), "time": engine.clock().astimezone(IST).isoformat(timespec="seconds")}


@router.post("/uturn/gaps")
def add_gap(req: GapReq):
    if not in_bbox(req.lat, req.lon):
        raise HTTPException(400, "gap is outside the Bengaluru box")
    g, created = engine.add_gap(req.name, req.lat, req.lon, req.heading_deg)
    return {"gap_id": g.id, "created": created, "name": g.name, "gap": engine.penalty(g.id)}


@router.delete("/uturn/gaps/{gap_id}")
def delete_gap(gap_id: str):
    return {"removed": engine.remove_gap(gap_id)}


@router.post("/uturn/event")
def event(req: EventReq):
    ts = req.ts
    if ts is not None:
        ts = ts.astimezone(IST) if ts.tzinfo else ts.replace(tzinfo=IST)
    if not engine.has_gap(req.gap_id):
        raise HTTPException(404, f"unknown gap {req.gap_id}")
    if req.event == "pass":
        if req.approach_heading_deg is None or req.exit_heading_deg is None:
            raise HTTPException(400, "event=pass needs approach_heading_deg and exit_heading_deg")
        ok, kind, msg = engine.record_pass(req.gap_id, req.raw_device_id, req.approach_heading_deg,
                                           req.exit_heading_deg, req.dwell_s or 0.0, req.speed_kmph,
                                           req.planned, ts)
        return {"accepted": ok, "kind": kind, "message": msg, "gap": engine.penalty(req.gap_id)}
    ok, msg = engine.record(req.gap_id, req.raw_device_id, req.event, req.dwell_s, ts)
    return {"accepted": ok, "kind": req.event, "message": msg, "gap": engine.penalty(req.gap_id)}


@router.get("/uturn/penalty/{gap_id}")
def penalty(gap_id: str):
    p = engine.penalty(gap_id)
    if p is None:
        raise HTTPException(404, f"unknown gap {gap_id}")
    return p


@router.post("/uturn/rank")
def rank(req: RankReq):
    return engine.rank([c.model_dump() for c in req.candidates], fallback_mins=req.fallback_mins)


@router.post("/uturn/sim/{gap_id}")
def sim(gap_id: str, kind: str = Query("rush")):
    if not engine.has_gap(gap_id):
        raise HTTPException(404, f"unknown gap {gap_id}")
    n, msg = engine.simulate(gap_id, kind)
    if n == 0:
        raise HTTPException(400, msg)
    return {"message": msg, "gap": engine.penalty(gap_id)}
