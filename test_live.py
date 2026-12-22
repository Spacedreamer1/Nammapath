"""Run: python test_live.py (or pytest).  Offline: uses MockProvider + hand-built fixes."""
from datetime import datetime, timedelta
from tracker_core import *
from tracker_core import cluster_crossings
from live_provider import LiveFeeder, MockProvider, QuotaGuard, QuotaExceeded, RailRadarProvider, ProviderError
import os, tempfile


def make(hour=14):
    clk = Clock(); clk.set_time(datetime(2026, 12, 20, hour, 0, tzinfo=IST)); clk.speed = 1.0
    return TrainTracker(build_default_tracker().track, load_crossings(), clk), clk


def at(tr, frac):
    """lat/lon at `frac` along the KGI->KJM corridor."""
    return tr.fwd.point_at(tr.fwd.length * frac)


def test_fix_on_corridor_is_tracked_with_crossings():
    tr, clk = make()
    la, lo = at(tr, 0.30)
    assert tr.apply_fix({"train_no": "X1", "lat": la, "lon": lo, "speed_kmh": 40, "direction": 1}) == "tracking"
    t = tr.trains["X1"]
    assert t.live and t.on_corridor and len(t.crossings) > 0
    assert abs(t.s_now(clk.now()) - tr.fwd.length * 0.30) < 5


def test_dead_reckoning_between_fixes():
    tr, clk = make()
    la, lo = at(tr, 0.30)
    tr.apply_fix({"train_no": "X1", "lat": la, "lon": lo, "speed_kmh": 36, "direction": 1})  # 10 m/s
    s0 = tr.trains["X1"].s_now(clk.now())
    clk.jump(2)  # 2 min = 120 s
    assert abs(tr.trains["X1"].s_now(clk.now()) - s0 - 1200) < 5


def test_extrapolation_is_capped_when_feed_dies():
    tr, clk = make()
    la, lo = at(tr, 0.10)
    tr.apply_fix({"train_no": "X1", "lat": la, "lon": lo, "speed_kmh": 36, "direction": 1})
    s0 = tr.trains["X1"].s_now(clk.now())
    clk.jump(25)
    assert tr.trains["X1"].s_now(clk.now()) - s0 <= 10 * LIVE_MAX_EXTRAPOLATE_S + 1
    tr.tick()  # 25 min old is under the 30 min drop...
    assert "X1" in tr.trains
    clk.jump(10)
    tr.tick()
    assert "X1" not in tr.trains and tr.stopped_log[-1]["reason"] == "stale_feed"


def test_reverse_direction_from_next_stop_hint():
    tr, clk = make()
    la, lo = at(tr, 0.60)
    nla, nlo = at(tr, 0.55)  # heading back towards Kengeri
    tr.apply_fix({"train_no": "X2", "lat": la, "lon": lo, "speed_kmh": 30, "next_lat": nla, "next_lon": nlo})
    t = tr.trains["X2"]
    assert t.direction == -1
    assert abs(t.s_now(clk.now()) - tr.fwd.length * 0.40) < 5   # 40% done on the reversed route


def test_closure_follows_real_fix():
    tr, clk = make()
    la, lo = at(tr, 0.05)
    tr.apply_fix({"train_no": "X1", "lat": la, "lon": lo, "speed_kmh": 40, "direction": 1})
    t = tr.trains["X1"]
    c = min((c for c in t.crossings.values() if c.s_m > t.s_now(clk.now()) + 2000), key=lambda c: c.s_m)
    assert c.id not in {x["crossing_id"] for x in tr.live()["closed_crossings"]}
    # a fresh fix puts the train 300 m before that crossing -> it must be shown closed
    la, lo = tr.fwd.point_at(c.s_m - 300)
    tr.apply_fix({"train_no": "X1", "lat": la, "lon": lo, "speed_kmh": 40, "direction": 1})
    assert c.id in {x["crossing_id"] for x in tr.live()["closed_crossings"]}


def test_off_corridor_position_only_and_outside_bbox():
    tr, clk = make()
    assert tr.apply_fix({"train_no": "Y", "lat": 13.0238, "lon": 77.5508}) == "position_only"  # Yesvantpur side
    t = tr.trains["Y"]
    assert not t.on_corridor and not t.crossings
    d = [x for x in tr.live()["trains"] if x["train_id"] == "Y"][0]
    assert abs(d["current_lat"] - 13.0238) < 1e-6 and d["on_corridor"] is False
    assert tr.apply_fix({"train_no": "Y", "lat": 13.5, "lon": 77.5}) == "outside_geofence"
    assert "Y" not in tr.trains


def test_t5_requests_immediate_refresh_for_live_train():
    tr, clk = make()
    la, lo = at(tr, 0.02)
    tr.apply_fix({"train_no": "X1", "lat": la, "lon": lo, "speed_kmh": 36, "direction": 1})
    seen = False
    for _ in range(120):
        clk.jump(0.2); tr.tick()
        if tr.refresh_requests:
            seen = True; break
    assert seen
    assert tr.trains["X1"].ping_count == 0            # live trains never spend the simulated ping counter
    assert tr.drain_refresh_requests() == ["X1"]


def test_quota_guard_blocks_and_persists():
    p = os.path.join(tempfile.mkdtemp(), "q.json")
    clk = Clock(); clk.set_time(datetime(2026, 12, 20, 12, 0, tzinfo=IST))
    q = QuotaGuard(60, p, clk)            # daily cap = ceil(60/30*2) = 4
    for _ in range(4): q.spend()
    try:
        q.spend(); assert False, "daily cap should block"
    except QuotaExceeded: pass
    assert QuotaGuard(60, p, clk).used == 4              # survives a restart
    clk.jump(24 * 60)
    q.spend()                                            # new day: allowed again
    assert q.status()["used"] == 5


def test_feeder_with_mock_provider_end_to_end():
    tr, clk = make()
    prov = MockProvider(tr.track, clk)
    q = QuotaGuard(10 ** 9, os.path.join(tempfile.mkdtemp(), "q.json"), clk)
    fd = LiveFeeder(tr, prov, q, ["MOCK1", "MOCK2"], [])
    fd.step()
    assert {"MOCK1", "MOCK2"} <= set(tr.trains) and fd.polls == 2
    n = fd.polls
    clk.jump(5); fd.step()
    assert fd.polls == n                               # cadence: off-peak polls are 15 min apart, not every tick
    clk.jump(11); fd.step()
    assert fd.polls == n + 2
    m1, m2 = tr.trains["MOCK1"], tr.trains["MOCK2"]
    assert m1.direction == 1 and m2.direction == -1


def test_parse_railradar_payload_interpolates_between_stops():
    d = {"trainNumber": "16536", "trainName": "Test Exp", "lastUpdatedAt": "2026-12-20T14:00:00+05:30",
         "status": "running", "isLive": True, "delayMinutes": 7,
         "previousHalt": {"stationName": "A"}, "nextHalt": {"stationName": "B"},
         "currentLocation": {"stationCode": "A", "distanceFromOriginKm": 5.0, "speedKmh": 45},
         "route": [{"stationCode": "A", "distance": 0, "lat": 12.90, "lng": 77.50},
                   {"stationCode": "B", "distance": 10, "lat": 13.00, "lng": 77.60}]}
    f = RailRadarProvider.parse_live(d)
    assert abs(f.lat - 12.95) < 1e-9 and abs(f.lon - 77.55) < 1e-9
    assert f.delay_min == 7 and f.speed_kmh == 45 and f.next_lat == 13.00
    d["route"][0].pop("lat")
    d["route"][1].pop("lat")
    try:
        RailRadarProvider.parse_live(d); assert False
    except ProviderError: pass


def net_tracker():
    clk = Clock(); clk.set_time(datetime(2026, 12, 20, 14, 0, tzinfo=IST)); clk.speed = 1.0
    t = build_default_tracker(clk)
    assert t.network is not None, "rail_raw_v2.json missing"
    return t, clk


def test_cluster_merges_parallel_track_nodes():
    raw = load_crossings(merge_m=None)
    merged = load_crossings()
    inyard = lambda cs: [c for c in cs if 12.972 <= c["lat"] <= 12.981 and 77.566 <= c["lon"] <= 77.571]
    assert len(inyard(raw)) >= 25 and len(inyard(merged)) <= len(inyard(raw)) // 2   # Majestic yard blob
    a = {"id": 1, "name": "", "lat": 12.9, "lon": 77.5, "barrier": "unknown"}
    b = {"id": 2, "name": "LC 7", "lat": 12.90020, "lon": 77.5, "barrier": "full"}      # 22 m away
    c = {"id": 3, "name": "", "lat": 12.9100, "lon": 77.5, "barrier": "no"}             # 1 km away
    out = cluster_crossings([a, b, c])
    assert len(out) == 2
    m = next(x for x in out if x["merged"] == 2)
    assert m["barrier"] == "full" and m["name"] == "LC 7" and m["id"] == 1 and len(m["members"]) == 2


def test_network_routes_a_line_outside_the_corridor():
    tr, clk = net_tracker()
    # Yesvantpur -> Majestic is NOT on the 7-station corridor
    r = tr.apply_fix({"train_no": "N1", "lat": 13.0238, "lon": 77.5508, "speed_kmh": 50, "ahead": [[12.9782, 77.5696]]})
    t = tr.trains["N1"]
    assert r == "tracking" and t.net_route and 5000 < t.route.length < 9000 and len(t.crossings) > 0
    # same coordinates with no `ahead` info and no network fall back to position-only
    tr2, _ = net_tracker(); tr2.network = None
    assert tr2.apply_fix({"train_no": "N1", "lat": 13.0238, "lon": 77.5508}) == "position_only"


def test_train_outside_bengaluru_is_approaching_then_tracked():
    tr, clk = net_tracker()
    r = tr.apply_fix({"train_no": "IN1", "lat": 13.3332, "lon": 77.5445, "speed_kmh": 60,
                      "ahead": [[13.105, 77.5919], [12.9782, 77.5696]]})
    assert r == "approaching" and "IN1" not in tr.trains
    r = tr.apply_fix({"train_no": "IN1", "lat": 13.105, "lon": 77.5919, "speed_kmh": 60,
                      "ahead": [[13.0425, 77.5862], [12.9782, 77.5696]]})
    assert r == "tracking" and len(tr.trains["IN1"].crossings) > 0
    # leaving: outside and nothing ahead inside
    assert tr.apply_fix({"train_no": "IN1", "lat": 13.3332, "lon": 77.5445, "ahead": [[13.5, 77.5]]}) == "outside_geofence"
    assert "IN1" not in tr.trains


def test_network_route_is_reused_and_keeps_t5_state():
    tr, clk = net_tracker()
    ahead = [[12.9782, 77.5696]]
    tr.apply_fix({"train_no": "N1", "lat": 13.0238, "lon": 77.5508, "speed_kmh": 36, "ahead": ahead})
    t = tr.trains["N1"]; route = t.route
    c = min((c for c in t.crossings.values() if c.s_m > 3000), key=lambda c: c.s_m)
    c.t5_sent = True
    la, lo = route.point_at(500)
    tr.apply_fix({"train_no": "N1", "lat": la, "lon": lo, "speed_kmh": 36, "ahead": ahead})
    assert tr.trains["N1"].route is route and tr.trains["N1"].fix_count == 2        # reused, not rebuilt
    la, lo = route.point_at(route.length - 200)                                      # near the end: must re-route
    tr.apply_fix({"train_no": "N1", "lat": la, "lon": lo, "speed_kmh": 36, "ahead": ahead + [[12.9937, 77.598]]})
    assert tr.trains["N1"].route is not route
    # force a rebuild mid-route: the crossing that already fired its T-5 alert must not fire it again
    tr.apply_fix({"train_no": "N1", "lat": 13.0238, "lon": 77.5508, "speed_kmh": 36, "ahead": ahead})
    t = tr.trains["N1"]; t.net_route = False; c = t.crossings[c.id]; c.t5_sent = True
    la, lo = t.route.point_at(1000)
    tr.apply_fix({"train_no": "N1", "lat": la, "lon": lo, "speed_kmh": 36, "ahead": ahead})
    assert tr.trains["N1"].route is not t.route and tr.trains["N1"].crossings[c.id].t5_sent


def test_closure_on_non_corridor_line_follows_the_train():
    tr, clk = net_tracker()
    tr.apply_fix({"train_no": "N1", "lat": 13.0238, "lon": 77.5508, "speed_kmh": 36, "ahead": [[12.9782, 77.5696]]})
    t = tr.trains["N1"]
    c = min((c for c in t.crossings.values() if c.s_m > 1500), key=lambda c: c.s_m)
    assert c.id not in {x["crossing_id"] for x in tr.live()["closed_crossings"]}
    la, lo = t.route.point_at(c.s_m - 400)
    tr.apply_fix({"train_no": "N1", "lat": la, "lon": lo, "speed_kmh": 36, "ahead": [[12.9782, 77.5696]]})
    assert c.id in {x["crossing_id"] for x in tr.live()["closed_crossings"]}


def test_feeder_sleeps_while_train_is_far_then_tracks_it():
    tr, clk = net_tracker()
    prov = MockProvider(tr.track, clk, network=tr.network)
    q = QuotaGuard(10 ** 9, os.path.join(tempfile.mkdtemp(), "q.json"), clk)
    fd = LiveFeeder(tr, prov, q, ["MOCK3"], [])
    fd.step()
    st = fd.watch["MOCK3"]
    assert st["phase"] == "approaching" and "MOCK3" not in tr.trains
    assert (st["next_poll"] - clk.now()).total_seconds() >= 120           # not polling every tick
    for _ in range(12):
        clk.jump(8); fd.step()
        if "MOCK3" in tr.trains:
            break
    assert "MOCK3" in tr.trains and tr.trains["MOCK3"].net_route and len(tr.trains["MOCK3"].crossings) > 3
    assert fd.polls <= 5                                                  # quota-friendly


def test_parse_includes_upcoming_stops_up_to_first_outside_stop():
    d = {"trainNumber": "1", "trainName": "T", "lastUpdatedAt": "2026-12-20T14:00:00+05:30", "status": "running",
         "currentLocation": {"stationCode": "A", "distanceFromOriginKm": 5.0, "speedKmh": 40},
         "route": [{"stationCode": "A", "distance": 0, "lat": 13.30, "lng": 77.54},
                   {"stationCode": "B", "distance": 10, "lat": 13.10, "lng": 77.59},
                   {"stationCode": "C", "distance": 20, "lat": 13.04, "lng": 77.58},
                   {"stationCode": "D", "distance": 30, "lat": 12.50, "lng": 77.50},   # outside the box: last one kept
                   {"stationCode": "E", "distance": 40, "lat": 12.20, "lng": 77.50}]}
    f = RailRadarProvider.parse_live(d)
    assert f.ahead == [[13.10, 77.59], [13.04, 77.58], [12.50, 77.50]]

if __name__ == "__main__":
    fns = [v for k, v in dict(globals()).items() if k.startswith("test_")]
    for f in fns:
        f(); print("ok  ", f.__name__)
    print(f"{len(fns)} passed")
