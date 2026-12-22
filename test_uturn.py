"""Run: python test_uturn.py (or pytest).  Pure logic, no server, no internet."""
import os, tempfile
from datetime import datetime, timedelta
from uturn_engine import *

MON_9AM = datetime(2026, 12, 21, 9, 0, tzinfo=IST)      # a Monday, peak
MON_2PM = datetime(2026, 12, 21, 14, 0, tzinfo=IST)     # off-peak
SUN_9AM = datetime(2026, 12, 20, 9, 0, tzinfo=IST)      # weekend


def eng(**kw):
    e = UTurnEngine(**kw)
    g, created = e.add_gap("Hosur Rd median gap", 12.9, 77.6, 90.0)
    assert created
    return e, g.id


def test_classify_uturn_skip_and_ignored():
    gap_h = 90.0
    assert classify(92, 268, gap_h, 60, 12, True)[0] == "uturn"
    assert classify(92, 88, gap_h, 5, 30, True)[0] == "skip"            # routed here, drove straight on
    assert classify(92, 88, gap_h, 5, 30, False)[0] == "ignored"        # was never going to turn
    assert classify(92, 88, gap_h, 5, 2, True)[0] == "ignored"          # stuck in the queue
    assert classify(270, 90, gap_h, 5, 30, True)[0] == "ignored"        # other carriageway
    assert classify(92, 180, gap_h, 5, 30, True)[0] == "ignored"        # turned off into a side road
    assert classify(92, 268, gap_h, 0.5, 12, True)[0] == "ignored"      # 0.5 s dwell = GPS glitch
    assert classify(92, 268, gap_h, 4000, 12, True)[0] == "ignored"     # ~1 h dwell = parked


def test_heading_wraps_around_north():
    assert heading_diff(359, 1) == 2 and heading_diff(10, 350) == 20
    assert classify(358, 182, 2.0, 30, 10, True)[0] == "uturn"


def test_prior_then_learning_then_learned():
    e, gid = eng()
    p = e.penalty(gid, MON_9AM)
    assert p["confidence"] == "prior" and p["dwell_s"] == PRIOR_DWELL_PEAK_S and p["status"] == "OPEN"
    assert e.penalty(gid, MON_2PM)["dwell_s"] == PRIOR_DWELL_OFF_S
    e.record(gid, "d1", "uturn", 100, MON_9AM)
    assert e.penalty(gid, MON_9AM)["confidence"] == "learning"
    for i in range(2, 5): e.record(gid, f"d{i}", "uturn", 100, MON_9AM)
    p = e.penalty(gid, MON_9AM)
    assert p["confidence"] == "learned" and p["dwell_s"] == 100 and p["data_points"] == 4
    assert p["penalty_mins"] == round((100 + BASE_UTURN_S) / 60, 1)


def test_peak_hour_costs_more_than_off_peak_and_weekend_is_separate():
    e, gid = eng()
    for i in range(4): e.record(gid, f"p{i}", "uturn", 240, MON_9AM)
    for i in range(4): e.record(gid, f"o{i}", "uturn", 30, MON_2PM)
    assert e.penalty(gid, MON_9AM)["status"] == "CONGESTED"
    assert e.penalty(gid, MON_2PM)["status"] == "OPEN"
    assert e.penalty(gid, MON_9AM)["penalty_mins"] > 3 * e.penalty(gid, MON_2PM)["penalty_mins"]
    assert e.penalty(gid, SUN_9AM)["confidence"] == "prior"        # Monday data does not leak to Sunday


def test_neighbour_hours_beat_the_fixed_prior():
    e, gid = eng()
    for i in range(3): e.record(gid, f"d{i}", "uturn", 200, MON_9AM)
    ten = MON_9AM + timedelta(hours=1)                              # 10:00 has no data of its own
    p = e.penalty(gid, ten)
    assert p["confidence"] == "learning" and p["dwell_s"] == 200


def test_outlier_is_clipped_and_one_device_counts_once_per_day():
    e, gid = eng()
    e.record(gid, "d1", "uturn", 100, MON_9AM)
    e.record(gid, "d2", "uturn", 900, MON_9AM)                      # 15 min breakdown
    ema = e.gaps[gid].buckets["wd09"]["ema"]
    assert ema <= 100 * 0.7 + 600 * 0.3 + 1e-9, ema                 # clipped to 600 s before averaging
    before = e.gaps[gid].buckets["wd09"]["n"]
    ok, msg = e.record(gid, "d1", "uturn", 500, MON_9AM + timedelta(minutes=5))
    assert ok and "already used" in msg and e.gaps[gid].buckets["wd09"]["n"] == before
    # next day the same phone is a new token and counts again
    e.record(gid, "d1", "uturn", 100, MON_9AM + timedelta(days=1))
    assert e.gaps[gid].buckets["wd09"]["n"] == before + 1


def test_barricade_needs_five_unique_drivers():
    e, gid = eng()
    for i in range(4):
        e.record(gid, f"d{i}", "skip", None, MON_9AM + timedelta(minutes=i))
    e.record(gid, "d0", "skip", None, MON_9AM + timedelta(minutes=4))        # same driver again: no 5th
    assert e.penalty(gid, MON_9AM + timedelta(minutes=5))["status"] != "BARRICADED"
    e.record(gid, "d4", "skip", None, MON_9AM + timedelta(minutes=5))
    p = e.penalty(gid, MON_9AM + timedelta(minutes=5))
    assert p["status"] == "BARRICADED" and p["penalty_mins"] is None and "closed" in p["reason"]


def test_skips_must_fall_inside_the_window():
    e, gid = eng()
    for i in range(5):                                              # one every 12 min: never 5 inside 45 min
        e.record(gid, f"d{i}", "skip", None, MON_9AM + timedelta(minutes=12 * i))
    assert e.penalty(gid, MON_9AM + timedelta(minutes=49))["status"] != "BARRICADED"


def test_gap_people_can_still_use_is_not_barricaded():
    e, gid = eng()
    for i in range(2): e.record(gid, f"ok{i}", "uturn", 60, MON_9AM)
    for i in range(6): e.record(gid, f"s{i}", "skip", None, MON_9AM + timedelta(minutes=1))
    assert e.penalty(gid, MON_9AM + timedelta(minutes=2))["status"] != "BARRICADED"


def test_recovery_by_two_successful_turns_and_no_flapping():
    e, gid = eng()
    for i in range(5): e.record(gid, f"s{i}", "skip", None, MON_9AM)
    assert e.penalty(gid, MON_9AM)["status"] == "BARRICADED"
    t = MON_9AM + timedelta(minutes=10)
    e.record(gid, "u1", "uturn", 40, t)
    assert e.penalty(gid, t)["status"] == "BARRICADED"              # one success is not enough
    e.record(gid, "u2", "uturn", 40, t)
    assert e.penalty(gid, t)["status"] in ("OPEN", "CONGESTED")
    e.record(gid, "s9", "skip", None, t + timedelta(minutes=1))     # one straggler must not re-close it
    assert e.penalty(gid, t + timedelta(minutes=1))["status"] != "BARRICADED"


def test_barricade_expires_after_ttl_without_any_report():
    e, gid = eng()
    for i in range(5): e.record(gid, f"s{i}", "skip", None, MON_9AM)
    assert e.penalty(gid, MON_9AM + timedelta(hours=7))["status"] == "BARRICADED"
    assert e.penalty(gid, MON_9AM + timedelta(hours=8, minutes=1))["status"] != "BARRICADED"


def test_record_pass_classifies_then_records():
    e, gid = eng()
    ok, kind, msg = e.record_pass(gid, "a", 92, 268, 75, 10, True, MON_9AM)
    assert ok and kind == "uturn"
    ok, kind, msg = e.record_pass(gid, "b", 92, 88, 3, 30, True, MON_9AM)
    assert ok and kind == "skip"
    ok, kind, msg = e.record_pass(gid, "c", 270, 90, 3, 30, True, MON_9AM)
    assert not ok and kind == "ignored" and "other carriageway" in msg
    assert not e.record_pass("nope", "a", 92, 268, 75, 10, True)[0]


def test_duplicate_drop_merges_into_the_same_gap():
    e, gid = eng()
    g2, created = e.add_gap("again", 12.90010, 77.6, 100.0)         # ~11 m away, nearly same heading
    assert not created and g2.id == gid
    g3, created = e.add_gap("opposite side", 12.90010, 77.6, 270.0)  # same spot, other carriageway
    assert created and g3.id != gid


def test_rank_excludes_barricaded_and_prefers_cheaper_total():
    e = UTurnEngine()
    a, _ = e.add_gap("A", 12.90, 77.60, 90); b, _ = e.add_gap("B", 12.91, 77.60, 90); c, _ = e.add_gap("C", 12.92, 77.60, 90)
    for i in range(4): e.record(a.id, f"d{i}", "uturn", 300, MON_9AM)           # A: nearest but jammed (5.3 min)
    for i in range(5): e.record(c.id, f"s{i}", "skip", None, MON_9AM)           # C: barricaded
    r = e.rank([{"gap_id": a.id, "base_mins": 10}, {"gap_id": b.id, "base_mins": 13},
                {"gap_id": c.id, "base_mins": 9}, {"gap_id": "ghost", "base_mins": 1}], MON_9AM)
    assert r["recommended"] == b.id                                             # 13+2 beats 10+5.3
    assert [x["gap_id"] for x in r["blocked"]] == [c.id] and r["unknown"] == ["ghost"]
    assert r["options"][0]["total_mins"] < r["options"][1]["total_mins"]
    r2 = e.rank([{"gap_id": a.id, "base_mins": 10}], MON_9AM, fallback_mins=12)
    assert r2["recommended"] == "TAKE_ALTERNATIVE"
    r3 = e.rank([{"gap_id": c.id, "base_mins": 9}], MON_9AM, fallback_mins=20)
    assert r3["recommended"] == "TAKE_ALTERNATIVE" and "barricaded" in r3["reason"]
    assert e.rank([{"gap_id": c.id, "base_mins": 9}], MON_9AM)["recommended"] is None


def test_state_survives_restart():
    path = os.path.join(tempfile.mkdtemp(), "u.json")
    e, gid = eng(path=path)
    for i in range(3): e.record(gid, f"u{i}", "uturn", 120, MON_2PM)              # learned dwell at 14:00
    t = MON_2PM + timedelta(hours=1)
    for i in range(5): e.record(gid, f"s{i}", "skip", None, t)                   # then a barricade at 15:00
    e2 = UTurnEngine(path=path)                                                  # "restart the server"
    assert e2.penalty(gid, t)["status"] == "BARRICADED"
    assert e2.gaps[gid].buckets["wd14"]["n"] == 3
    g, created = e2.add_gap("next", 13.0, 77.7, 0)
    assert created and g.id == "UT002"                                           # ids keep counting
    assert UTurnEngine(path=os.path.join(tempfile.mkdtemp(), "missing.json")).gaps == {}   # no file: starts empty


def test_simulation_buttons_drive_the_state_machine():
    e, gid = eng()
    assert e.simulate(gid, "barricade", MON_9AM)[0] == BARRICADE_SKIPS
    assert e.penalty(gid, MON_9AM)["status"] == "BARRICADED"
    assert e.simulate(gid, "reopen", MON_9AM)[0] == RECOVER_COMPLETED
    assert e.penalty(gid, MON_9AM)["status"] != "BARRICADED"
    e.simulate(gid, "rush", MON_9AM)
    assert e.penalty(gid, MON_9AM)["status"] == "CONGESTED"
    assert e.simulate(gid, "nonsense")[0] == 0


def test_naive_timestamps_are_treated_as_ist():
    e, gid = eng()
    ok, _ = e.record(gid, "d1", "uturn", 100, datetime(2026, 12, 21, 9, 0))      # no tzinfo
    assert ok and "wd09" in e.gaps[gid].buckets


if __name__ == "__main__":
    fns = [v for k, v in dict(globals()).items() if k.startswith("test_")]
    for f in fns:
        f(); print("ok  ", f.__name__)
    print(f"{len(fns)} passed")
