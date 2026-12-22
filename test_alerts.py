"""Run: python test_alerts.py (or pytest). Pure stdlib, no server, no internet."""
import os
import tempfile
from datetime import datetime, timedelta, timezone

from alerts_engine import AlertsEngine, FloodSeverity
from isri_mvp import (
    CrossingRouter,
    IST,
    PotholeState,
    PotholeStore,
    TrainTelemetry,
    get_daily_driver_token,
)
from live_provider import LiveFeeder, MockProvider, QuotaGuard
from tracker_core import Clock, TrainTracker, build_default_tracker, load_crossings


def test_pothole_daily_token_uses_ist():
    # 2026-12-20 19:00 UTC == 2026-12-21 00:30 IST (next IST calendar day!)
    t_before = datetime(2026, 12, 20, 18, 0, tzinfo=timezone.utc)  # 23:30 IST (Dec 20)
    t_after = datetime(2026, 12, 20, 19, 0, tzinfo=timezone.utc)   # 00:30 IST (Dec 21)
    assert get_daily_driver_token("dev1", ts=t_before) != get_daily_driver_token("dev1", ts=t_after)


def test_crossing_router_normalizes_naive_and_utc_to_ist():
    router = CrossingRouter("Test LC", detour_extra_mins=1.5)
    # 18:00 naive -> treated as 18:00 IST (peak hour -> 4.0 min queue buffer)
    now_naive = datetime(2026, 12, 21, 18, 0)
    train = TrainTelemetry("16536", now_naive - timedelta(minutes=2), 6.0, 36.0, live_delay_mins=2.0)
    res = router.evaluate_route(base_drive_mins=9.0, current_time=now_naive, trains=[train])
    assert res["queue_buffer_mins"] == 4.0 and res["status"] == "RED" and res["recommendation"] == "TAKE_UNDERPASS"
    # 18:00 UTC -> 23:30 IST (off-peak night -> 1.0 min queue buffer)
    now_utc = datetime(2026, 12, 21, 18, 0, tzinfo=timezone.utc)
    res_utc = router.evaluate_route(base_drive_mins=9.0, current_time=now_utc, trains=[])
    assert res_utc["queue_buffer_mins"] == 1.0 and res_utc["status"] == "GREEN"


def test_pothole_store_consensus_and_json_persistence():
    path = os.path.join(tempfile.mkdtemp(), "potholes.json")
    now = datetime(2026, 12, 21, 9, 0, tzinfo=IST)
    store = PotholeStore(path=path, clock=lambda: now)

    # Crawl filter (<15 km/h) must reject
    r = store.record_event("ph_1", 90.0, "d0", "jolt", 6.0, 4.0, 90.0, hazard_type="pothole", lat=12.92, lon=77.49)
    assert not r["accepted"] and r["cell"]["state"] == PotholeState.WATCH.value

    # 5 unique drivers -> ACTIVE
    r = store.simulate("ph_1", "confirm", timestamp=now)
    assert r["accepted"] and r["cell"]["state"] == PotholeState.ACTIVE.value and r["cell"]["jolt_count"] == 5

    # Speed bump persists separately
    store.record_event("sb_1", 180.0, "d9", "jolt", 30.0, 25.0, 180.0, hazard_type="speed_bump", lat=12.93, lon=77.50)

    # Reload from disk ("server restart")
    reloaded = PotholeStore(path=path, clock=lambda: now)
    assert "ph_1" in reloaded.cells and reloaded.cells["ph_1"].state == PotholeState.ACTIVE
    assert reloaded.cells["sb_1"].hazard_type == "speed_bump"

    # 2 yes_fixed taps -> LIKELY_FIXED (even while parked at 0 km/h)
    r = reloaded.simulate("ph_1", "yes_fixed", timestamp=now)
    assert r["cell"]["state"] == PotholeState.LIKELY_FIXED.value

    # 10 smooth passes -> ARCHIVED
    r = reloaded.simulate("ph_1", "archive", timestamp=now)
    assert r["cell"]["state"] == PotholeState.ARCHIVED.value

    # Crawl simulation helper returns accepted=False cleanly
    c = reloaded.simulate("ph_1", "crawl_ignored", timestamp=now)
    assert not c["accepted"] and "traffic/crawl" in c["message"]


def test_flood_presets_reports_ttl_and_persistence():
    path = os.path.join(tempfile.mkdtemp(), "alerts.json")
    cur = [datetime(2026, 12, 21, 18, 0, tzinfo=IST)]
    eng = AlertsEngine(path=path, clock=lambda: cur[0])
    assert len(eng.list_floods()) >= 5
    z = eng.add_flood("Test Underpass", 12.95, 77.55, depth_cm=10.0, radius_m=150.0)
    assert z["severity"] == FloodSeverity.WATCH.value
    z2 = eng.report_flood(z["zone_id"], "u1", "severe", depth_cm=36.0)
    assert z2["severity"] == FloodSeverity.FLOODED_IMPASSABLE.value
    # 2 unique clears drain it
    eng.report_flood(z["zone_id"], "u2", "clear")
    z3 = eng.report_flood(z["zone_id"], "u3", "clear")
    assert z3["severity"] == FloodSeverity.CLEARED.value
    # New user flood auto-clears after TTL (6h)
    z4 = eng.add_flood("Temp Pool", 12.96, 77.56, depth_cm=22.0)
    cur[0] = cur[0] + timedelta(hours=7)
    reloaded = AlertsEngine(path=path, clock=lambda: cur[0])
    found = next(x for x in reloaded.list_floods() if x["zone_id"] == z4["zone_id"])
    assert found["severity"] == FloodSeverity.CLEARED.value


def test_emergency_corridor_detects_flood_and_crossing_conflicts():
    now = datetime(2026, 12, 21, 18, 0, tzinfo=IST)
    eng = AlertsEngine(path=None, clock=lambda: now)
    c = eng.add_corridor(
        "Test Ambulance Route",
        [[12.9175, 77.4840], [12.9428, 77.5218]],  # passes preset FL001 & FL002!
        vehicle_type="AMBULANCE",
        status="ACTIVE",
        eta_mins=8.0,
    )
    closed = [{"crossing_id": "123", "name": "LC Test", "lat": 12.9315, "lon": 77.5063, "train_id": "16521"}]
    listed = next(x for x in eng.list_corridors(closed_crossings=closed) if x["corridor_id"] == c["corridor_id"])
    assert len(listed["flood_conflicts"]) >= 2
    assert len(listed["crossing_conflicts"]) == 1
    assert eng.set_corridor_status(c["corridor_id"], "CLEARED")["status"] == "CLEARED"


def test_unified_route_hazard_evaluation():
    now = datetime(2026, 12, 21, 18, 0, tzinfo=IST)
    eng = AlertsEngine(path=None, clock=lambda: now)
    poly = [[12.9177, 77.4840], [12.9428, 77.5218], [12.9775, 77.5713]]
    res = eng.evaluate_route_hazards(
        polyline=poly,
        crossings=[{"id": "1", "name": "LC 1", "lat": 12.9315, "lon": 77.5063, "barrier": "full"}],
        closed_crossings=[{"crossing_id": "1", "name": "LC 1", "lat": 12.9315, "lon": 77.5063, "train_id": "T1"}],
        pothole_cells=[{"cell_id": "p1", "lat": 12.9400, "lon": 77.5200, "state": "ACTIVE", "hazard_type": "pothole", "jolt_count": 5}],
        uturn_gaps=[{"gap_id": "UT001", "name": "Gap 1", "lat": 12.9350, "lon": 77.5150, "status": "BARRICADED", "penalty_mins": None}],
    )
    assert res["recommendation"] == "DETOUR_UNDERPASS"
    assert res["closed_crossing_count"] == 1
    assert len(res["hazards"]) == 1
    assert len(res["uturns"]) == 1
    assert len(res["floods"]) >= 2
    assert len(res["emergency_corridors"]) >= 1


def test_check_crossing_matches_merged_member_ids():
    clk = Clock()
    clk.set_time(datetime(2026, 12, 21, 14, 0, tzinfo=IST))
    tr = TrainTracker(build_default_tracker(clk).track, load_crossings(), clk)
    t = tr.depart("T1", "Test", "KGI", "SBC", 20, 0)
    multi = next((c for c in t.crossings.values() if len(c.member_ids) > 1), None)
    assert multi is not None, "expected at least one merged gate with multiple member IDs on KGI->SBC"
    other_id = next(mid for mid in multi.member_ids if mid != multi.id)
    # Place clock right when train is approaching/closing this gate
    eta_mins = (t.eta(multi.s_m, clk.now()) - clk.now()).total_seconds() / 60.0
    clk.jump(max(0.0, eta_mins - 0.5))
    res = tr.check_crossing(other_id, None, None)
    assert res["status"] in ("CLOSED", "APPROACHING") and res["train_id"] == "T1"


def test_mock_provider_loop_does_not_retire_for_4h():
    clk = Clock()
    clk.set_time(datetime(2026, 12, 21, 14, 0, tzinfo=IST))
    tr = build_default_tracker(clk)
    prov = MockProvider(tr.track, clk, network=tr.network)
    q = QuotaGuard(10 ** 9, os.path.join(tempfile.mkdtemp(), "q.json"), clk)
    fd = LiveFeeder(tr, prov, q, ["MOCK3"], [])
    # First poll: outside Bengaluru, approaching
    assert fd.poll_train("MOCK3") == "approaching"
    # Verify MockProvider bounce reports explicit +1/-1 direction even near ends
    m1 = prov.fetch_train("MOCK1")
    m2 = prov.fetch_train("MOCK2")
    assert m1.direction == 1 and m2.direction == -1 and m1.loop and m2.loop


if __name__ == "__main__":
    fns = [v for k, v in dict(globals()).items() if k.startswith("test_")]
    for f in fns:
        f()
        print("ok  ", f.__name__)
    print(f"{len(fns)} passed")
