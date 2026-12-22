"""Run: python test_tracker_core.py   (or pytest). No server needed."""
from datetime import datetime, timedelta
from tracker_core import *
from build_track import dist_m

def make(hour=14):
    clk = Clock(); clk.set_time(datetime(2026, 12, 19, hour, 0, tzinfo=IST)); clk.speed = 1.0
    return TrainTracker(build_default_tracker().track, load_crossings(), clk), clk

def advance(clk, mins):  # deterministic: no real waiting
    clk.jump(mins)

def test_ping_intervals():
    assert ping_interval_mins(datetime(2026,12,19,9,0,tzinfo=IST)) == 10
    assert ping_interval_mins(datetime(2026,12,19,17,30,tzinfo=IST)) == 10
    assert ping_interval_mins(datetime(2026,12,19,21,0,tzinfo=IST)) == 15
    assert ping_interval_mins(datetime(2026,12,19,14,0,tzinfo=IST)) == 15

def test_route_and_crossings_found():
    tr, _ = make()
    t = tr.depart("T1", "Test", "KGI", "SBC", 20, 0)
    assert t.route.length > 5000
    assert len(t.crossings) > 0, "no crossings matched the KGI->SBC polyline"

def test_progress_and_delay_hold():
    tr, clk = make()
    t = tr.depart("T1", "Test", "KGI", "SBC", 20, 5)
    assert t.progress(clk.now()) == 0
    advance(clk, 15)  # 5 min hold + 10 min moving of 20
    assert abs(t.progress(clk.now()) - 0.5) < 0.02

def test_closure_opens_and_reopens():
    tr, clk = make()
    t = tr.depart("T1", "Test", "KGI", "SBC", 20, 0)
    c = min(t.crossings.values(), key=lambda c: c.s_m)
    seen_closed = seen_reopen = False
    for _ in range(40):
        live = tr.live()
        closed_ids = {x["crossing_id"] for x in live["closed_crossings"]}
        s = t.s_now(clk.now())
        if c.id in closed_ids:
            seen_closed = True
            assert -CLEAR_BEHIND_M <= c.s_m - s <= CLOSE_AHEAD_M
        elif seen_closed:
            seen_reopen = True; assert s - c.s_m > CLEAR_BEHIND_M or t.train_id not in tr.trains; break
        advance(clk, 0.25)
    assert seen_closed and seen_reopen

def test_t_minus_5_fires_once_per_crossing():
    tr, clk = make()
    t = tr.depart("T1", "Test", "KGI", "SBC", 20, 0)
    reasons = []
    for _ in range(100):
        advance(clk, 0.2); reasons += [p for p in tr.drain_pings()["due_pings"]]
    t5 = [p for p in reasons if p["reason"] == "t_minus_5m_confirmation"]
    ids = [p["crossing_id"] for p in t5]
    assert len(ids) == len(set(ids)) and len(ids) > 0

def test_periodic_ping_budget():
    tr, clk = make(hour=14)  # off-peak = 15 min
    t = tr.depart("T1", "Test", "KGI", "KJM", 60, 0)
    for _ in range(60):
        advance(clk, 1); tr.tick()
    assert t.periodic_count <= 4, t.periodic_count  # 60 min / 15 min
    assert t.ping_count < 60, t.ping_count  # naive 1/sec would be 3600

def test_arrival_auto_stops():
    tr, clk = make()
    tr.depart("T1", "Test", "KGI", "SBC", 10, 0)
    advance(clk, 11); tr.tick()
    assert "T1" not in tr.trains and tr.stopped_log[-1]["reason"] == "arrived"

def test_reverse_direction():
    tr, clk = make()
    a = tr.depart("A", "a", "KGI", "SBC", 20, 0).route
    b = tr.depart("B", "b", "SBC", "KGI", 20, 0).route
    assert abs(a.length - b.length) < 1 and a.pts[0] == b.pts[-1]

def test_check_crossing_status():
    tr, clk = make()
    t = tr.depart("T1", "Test", "KGI", "SBC", 20, 0)
    c = min(t.crossings.values(), key=lambda c: c.s_m)
    states = set()
    for _ in range(60):
        states.add(tr.check_crossing(c.id, None, None)["status"]); advance(clk, 0.25)
    assert {"APPROACHING", "CLOSED"} <= states, states

def test_pothole_no_flapping():
    from isri_mvp import PotholeCell, PotholeState
    cell = PotholeCell("c", 90.0)
    for i in range(5): cell.record_event(f"j{i}", "jolt", 35, 28, 90)
    assert cell.state == PotholeState.ACTIVE
    for i in range(7): cell.record_event(f"s{i}", "smooth", 40, 33, 90)
    assert cell.state == PotholeState.LIKELY_FIXED
    cell.record_event("s7", "smooth", 40, 33, 90)  # 8th pass must NOT flip back to ACTIVE
    assert cell.state == PotholeState.LIKELY_FIXED, cell.state

def test_build_track_follows_curve():
    import math
    from build_track import build
    # synthetic OSM: a curved line (quarter arc), split into 3 ways sharing end nodes, shuffled
    arc = [(12.92 + 0.05*math.sin(i/30*math.pi/2), 77.48 + 0.09*(1-math.cos(i/30*math.pi/2))) for i in range(31)]
    ids = list(range(100, 131))
    def way(i0, i1, wid): return {"type": "way", "id": wid, "nodes": ids[i0:i1+1],
                                  "geometry": [{"lat": a, "lon": b} for a, b in arc[i0:i1+1]]}
    els = [way(20, 30, 3), way(0, 10, 1), way(10, 20, 2)]
    st = {"A": {"name": "A", "lat": arc[0][0] + 0.001, "lon": arc[0][1] - 0.001},
          "B": {"name": "B", "lat": arc[15][0] + 0.0015, "lon": arc[15][1]},
          "C": {"name": "C", "lat": arc[30][0], "lon": arc[30][1] + 0.001}}
    new_st, wps, rep, legs, _, _n = build(els, st, ["A", "B", "C"])
    tr = Track(new_st, ["A", "B", "C"], wps)
    assert tr.accurate and all(l[2] for l in legs)
    r = tr.route("A", "C")
    straight = Route([(new_st["A"]["lat"], new_st["A"]["lon"]), (new_st["C"]["lat"], new_st["C"]["lon"])]).length
    assert r.length > straight * 1.01            # follows the curve, longer than the chord
    mid = arc[8]                                  # a point ON the real track
    assert r.project(*mid)[1] < 5, r.project(*mid)  # within 5 m of the built route
    assert abs(tr.route("C", "A").length - r.length) < 0.01  # reverse works

def test_build_track_service_tracks_and_stubs_and_metro():
    import math
    from build_track import build, build_graph
    arc = [(12.92 + 0.00045*i, 77.48 + 0.0009*i + 0.00002*i*i) for i in range(41)]
    ids = list(range(500, 541))
    def way(i0, i1, wid, **tags):
        return {"type": "way", "id": wid, "nodes": ids[i0:i1+1], "tags": {"railway": "rail", **tags},
                "geometry": [{"lat": a, "lon": b} for a, b in arc[i0:i1+1]]}
    # B..C approach is ONLY connected through a service=yard way (like Majestic)
    els = [way(0, 20, 1), way(20, 30, 2, service="yard"), way(30, 40, 3)]
    # isolated stub right next to C, not connected to anything
    els.append({"type": "way", "id": 9, "nodes": [900, 901], "tags": {"railway": "rail"},
                "geometry": [{"lat": arc[40][0] + 0.0001, "lon": arc[40][1] + 0.0002},
                             {"lat": arc[40][0] + 0.0001, "lon": arc[40][1] + 0.0004}]})
    # a metro station closer to B than the real station
    els.append({"type": "node", "id": 1, "lat": arc[20][0], "lon": arc[20][1] + 0.0001,
                "tags": {"railway": "station", "station": "subway", "name": "Metro Thing"}})
    els.append({"type": "node", "id": 2, "lat": arc[20][0], "lon": arc[20][1] + 0.0004,
                "tags": {"railway": "station", "name": "Real Mainline Stn"}})
    st = {"A": {"name": "A", "lat": arc[0][0], "lon": arc[0][1]},
          "B": {"name": "B", "lat": arc[20][0], "lon": arc[20][1], "osm_name": "mainline"},
          "C": {"name": "C", "lat": arc[40][0] + 0.00012, "lon": arc[40][1] + 0.0003}}
    _, _, osm = build_graph(els)
    assert [n for n, *_ in osm] == ["Real Mainline Stn"]        # metro filtered out
    new_st, wps, rep, legs, _, _n = build(els, st, ["A", "B", "C"])
    assert all(l[2] for l in legs), legs                          # yard way keeps the network connected
    assert dist_m((new_st["C"]["lat"], new_st["C"]["lon"]), arc[40]) < 50  # snapped to main line, not the stub

def test_build_track_bridges_gaps():
    from build_track import build
    arc = [(12.92 + 0.00045*i, 77.48 + 0.0009*i) for i in range(61)]
    ids = list(range(700, 761))
    def way(i0, i1, wid, off=0):
        return {"type": "way", "id": wid, "nodes": ids[i0:i1+1], "tags": {"railway": "rail"},
                "geometry": [{"lat": a, "lon": b} for a, b in arc[i0:i1+1]]}
    for gap_nodes in (1, 7):          # ~110 m and ~780 m hole with NO shared node
        els = [way(0, 20, 1), way(20 + gap_nodes, 60, 2)]
        st = {"A": {"name": "A", "lat": arc[0][0], "lon": arc[0][1]},
              "B": {"name": "B", "lat": arc[40][0], "lon": arc[40][1]},
              "C": {"name": "C", "lat": arc[60][0], "lon": arc[60][1]}}
        _, _, _, legs, _, notes = build(els, st, ["A", "B", "C"])
        assert all(l[2] for l in legs), (gap_nodes, legs)

def test_trim_spurs_removes_out_and_back():
    from build_track import trim_spurs
    # straight line east, overshoots to the tip, returns on a parallel track ~8 m north
    out = [(12.95, 77.50 + 0.0001 * i) for i in range(0, 40)]
    back = [(12.95 + 0.00007, 77.50 + 0.0001 * i) for i in range(39, 25, -1)]
    pts = out + back
    r = trim_spurs(pts)
    assert len(r) < len(pts) - 10, (len(pts), len(r))
    assert max(p[1] for p in r) < 77.50 + 0.0001 * 28   # tip beyond the return point is gone
    # a normal curve is left untouched
    arc = [(12.9 + 0.0004 * i, 77.5 + 0.0007 * i) for i in range(60)]
    assert trim_spurs(arc) == arc

def test_default_crossings_file_loaded():
    assert len(load_crossings(merge_m=None)) >= 200, "crossings.json missing or empty"
    assert 80 <= len(load_crossings()) < 200   # merged gates

def test_crossing_barrier_classification():
    from build_crossings import classify, merge
    assert classify({"crossing:barrier": "full"}) == "full"
    assert classify({"crossing:barrier": "half"}) == "double_half"
    assert classify({"crossing:barrier": "no"}) == "no"
    assert classify({}) == "unknown" and classify({"crossing:light": "yes"}) == "unknown"
    assert classify({}, barrier_nodes_nearby=1) == "full"
    cs = [{"id": 1, "name": "Level Crossing #1", "lat": 12.9, "lon": 77.5, "barrier": "unknown"},
          {"id": 2, "name": "x", "lat": 12.95, "lon": 77.5, "barrier": "no"}]
    els = [{"id": 1, "lat": 12.9, "lon": 77.5, "tags": {"railway": "level_crossing", "crossing:barrier": "full", "name": "LC 9"}},
           {"id": 2, "lat": 12.95, "lon": 77.5, "tags": {"railway": "level_crossing", "crossing:barrier": "full"}}]
    assert merge(cs, els) == 1 and cs[0]["barrier"] == "full" and cs[0]["name"] == "LC 9"
    assert cs[1]["barrier"] == "no"        # known values are never overwritten

def test_terminal_platform_does_not_make_a_hairpin():
    from build_track import build
    # through line A..C along lat 12.92 (lon 77.480 -> 77.520); a platform track 67 m north of it that is
    # connected ONLY at the far (east) end, like Majestic: reaching it means running past and doubling back
    ids = list(range(1000, 1041))
    main = [(12.92, 77.480 + 0.001 * i) for i in range(41)]
    plat_ids = list(range(2000, 2013))
    plat = [(12.9206, 77.512 - 0.001 * i) for i in range(13)]                  # lon 77.512 -> 77.500
    els = [
        {"type": "way", "id": 1, "nodes": ids, "tags": {"railway": "rail"},
         "geometry": [{"lat": a, "lon": b} for a, b in main]},
        {"type": "way", "id": 2, "nodes": [ids[32]] + plat_ids, "tags": {"railway": "rail"},
         "geometry": [{"lat": main[32][0], "lon": main[32][1]}] + [{"lat": a, "lon": b} for a, b in plat]},
    ]
    st = {"A": {"name": "A", "lat": 12.92, "lon": 77.480},
          "B": {"name": "B", "lat": 12.9206, "lon": 77.500},                    # on the platform
          "C": {"name": "C", "lat": 12.92, "lon": 77.520}}
    new_st, wps, rep, legs, _, _n = build(els, st, ["A", "B", "C"])
    assert all(l[2] for l in legs)
    pts = [(new_st["A"]["lat"], new_st["A"]["lon"])] + wps["A-B"] + [(new_st["B"]["lat"], new_st["B"]["lon"])] + wps["B-C"] \
          + [(new_st["C"]["lat"], new_st["C"]["lon"])]
    lons = [p[1] for p in pts]
    assert all(b >= a - 1e-9 for a, b in zip(lons, lons[1:])), "route doubles back"       # eastward only
    assert abs(new_st["B"]["lat"] - 12.92) < 1e-6 and 77.49 < new_st["B"]["lon"] < 77.51   # B sits on the through line

if __name__ == "__main__":
    fns = [v for k, v in dict(globals()).items() if k.startswith("test_")]
    for f in fns:
        f(); print("ok  ", f.__name__)
    print(f"{len(fns)} passed")
