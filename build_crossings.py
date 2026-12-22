"""Fill in the 240 'unknown' barrier types in crossings.json from OpenStreetMap tags.   Needs internet.

    python build_crossings.py            # downloads, merges, writes crossings.json (backup: crossings.json.bak)
    python build_crossings.py --dry      # only print how many would change

Rule: only 'unknown' entries are ever changed; barriers you already have are kept.
"""
import argparse, json, math, os, shutil, sys, urllib.parse, urllib.request
from tracker_core import BBOX, HERE
from build_track import MIRRORS, dist_m

CROSSING_BARRIER = {"full": "full", "gate": "full", "yes": "full", "double_half": "double_half",
                    "half": "double_half", "no": "no", "none": "no"}
ROAD_BARRIERS = {"gate", "lift_gate", "swing_gate"}


def classify(tags: dict, barrier_nodes_nearby: int = 0) -> str:
    """OSM tags -> our legend: full | double_half | no | unknown."""
    v = (tags.get("crossing:barrier") or tags.get("crossing_barrier") or "").lower()
    if v in CROSSING_BARRIER:
        return CROSSING_BARRIER[v]
    if tags.get("crossing:light") == "yes" and not v:
        return "unknown"            # lights alone do not tell us about a barrier
    if barrier_nodes_nearby:        # a gate drawn on the road right at the track
        return "full"
    return "unknown"


def download() -> dict:
    s, w, n, e = BBOX
    q = (f'[out:json][timeout:60];(node["railway"="level_crossing"]({s},{w},{n},{e});'
         f'node["barrier"~"^(gate|lift_gate|swing_gate)$"]({s},{w},{n},{e}););out body;')
    last = None
    for base in MIRRORS:
        try:
            req = urllib.request.Request(f"{base}?data={urllib.parse.quote(q)}", headers={"User-Agent": "ISRI-MVP/1.0"})
            with urllib.request.urlopen(req, timeout=90) as r:
                raw = r.read().decode("utf-8", "replace").strip()
            if raw.startswith("{"):
                return json.loads(raw)
            last = f"{base}: non-JSON"
        except Exception as ex:  # noqa: BLE001
            last = f"{base}: {ex}"
    raise SystemExit(f"Overpass failed ({last}). Try again in a minute.")


def merge(crossings: list, elements: list, gate_radius_m: float = 20.0):
    gates = [(e["lat"], e["lon"]) for e in elements if e.get("tags", {}).get("barrier") in ROAD_BARRIERS and "lat" in e]
    by_id = {e["id"]: e for e in elements if e.get("tags", {}).get("railway") == "level_crossing"}
    changed = 0
    for c in crossings:
        if c.get("barrier") != "unknown":
            continue
        el = by_id.get(c["id"])
        near = sum(1 for g in gates if dist_m(g, (c["lat"], c["lon"])) <= gate_radius_m)
        new = classify(el.get("tags", {}) if el else {}, near)
        if new != "unknown":
            c["barrier"], changed = new, changed + 1
        if el and el.get("tags", {}).get("name") and c.get("name", "").startswith("Level Crossing #"):
            c["name"] = el["tags"]["name"]
    return changed


if __name__ == "__main__":
    ap = argparse.ArgumentParser(); ap.add_argument("--dry", action="store_true")
    a = ap.parse_args()
    path = os.path.join(HERE, "crossings.json")
    data = json.load(open(path, encoding="utf-8"))
    before = sum(1 for c in data["crossings"] if c["barrier"] == "unknown")
    n = merge(data["crossings"], download().get("elements", []))
    after = sum(1 for c in data["crossings"] if c["barrier"] == "unknown")
    print(f"unknown barriers: {before} -> {after}  ({n} resolved)")
    if not a.dry:
        shutil.copy(path, path + ".bak")
        data["source"] = "crossings.json + OSM barrier tags"
        json.dump(data, open(path, "w", encoding="utf-8"), indent=1)
        print("written. Restart uvicorn and click 'Reload Crossings'.")
