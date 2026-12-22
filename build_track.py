"""Build REAL track geometry from OpenStreetMap and snap your stations onto it.

Run once (needs internet):   python build_track.py
Offline (saved JSON):        python build_track.py --raw rail_raw.json

What it does
 1. Downloads every railway=rail line in the Bengaluru bounding box (cached in rail_raw.json).
 2. Snaps each station in stations.json onto the nearest track node.
 3. Finds the shortest rail path between consecutive stations (KGI -> GBH -> ... -> KJM).
 4. Writes stations.json with snapped coordinates + "waypoints" (the curve), after backing
    the old file up to stations.json.bak.
"""
import argparse
import heapq
import json
import math
import os
import shutil
import sys
import urllib.parse
import urllib.request

from tracker_core import BBOX, HERE, load_stations

MIRRORS = [
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass-api.de/api/interpreter",
]


def overpass_query() -> str:
    s, w, n, e = BBOX
    box = f"({s},{w},{n},{e})"
    return (f'[out:json][timeout:90];(way["railway"="rail"]{box};'
            f'node["railway"~"^(station|halt)$"]{box};);out geom;')


def download() -> dict:
    q = urllib.parse.quote(overpass_query())
    last = None
    for base in MIRRORS:
        try:
            req = urllib.request.Request(f"{base}?data={q}", headers={"User-Agent": "ISRI-MVP/1.0"})
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = r.read().decode("utf-8", "replace").strip()
            if raw.startswith("{"):
                return json.loads(raw)
            last = f"{base}: non-JSON reply"
        except Exception as ex:  # noqa: BLE001
            last = f"{base}: {ex}"
    raise SystemExit(f"Could not download rail data ({last}).\n"
                     "Fallback: run the query on overpass-turbo.eu, export raw JSON as rail_raw.json, "
                     "then: python build_track.py --raw rail_raw.json")


def dist_m(a, b) -> float:
    kx = 111320.0 * math.cos(math.radians((a[0] + b[0]) / 2))
    return math.hypot((a[1] - b[1]) * kx, (a[0] - b[0]) * 110574.0)


SERVICE_PENALTY = 3.0  # yard/siding tracks are allowed (needed near big stations) but disliked
METRO = {"subway", "light_rail", "monorail", "tram"}


def build_graph(elements):
    nodes, adj, osm_stations = {}, {}, []
    for el in elements:
        tags = el.get("tags", {})
        if el.get("type") == "way" and el.get("geometry") and el.get("nodes"):
            ids = el["nodes"]
            pen = SERVICE_PENALTY if tags.get("service") else 1.0
            for nid, g in zip(ids, el["geometry"]):
                if g:  # geometry entries can be null outside the query box
                    nodes[nid] = (g["lat"], g["lon"])
            for x, y in zip(ids, ids[1:]):
                if x in nodes and y in nodes:
                    w = dist_m(nodes[x], nodes[y]) * pen
                    adj.setdefault(x, []).append((y, w))
                    adj.setdefault(y, []).append((x, w))
        elif el.get("type") == "node" and "lat" in el:
            if tags.get("station") in METRO or tags.get("subway") == "yes" or tags.get("light_rail") == "yes":
                continue  # Namma Metro stations are not mainline stations
            osm_stations.append((tags.get("name", "?"), el["lat"], el["lon"]))
    return nodes, adj, osm_stations


def components(adj):
    """node -> component id."""
    comp, cid = {}, 0
    for start in adj:
        if start in comp:
            continue
        comp[start], stack = cid, [start]
        while stack:
            u = stack.pop()
            for v, _ in adj[u]:
                if v not in comp:
                    comp[v] = cid
                    stack.append(v)
        cid += 1
    return comp


def largest_component(adj):
    comp = components(adj)
    sizes = {}
    for c in comp.values():
        sizes[c] = sizes.get(c, 0) + 1
    if not sizes:
        return set()
    top = max(sizes, key=sizes.get)
    return {n for n, c in comp.items() if c == top}


BRIDGE_PENALTY = 5.0


def bridge_gaps(nodes, adj, radius_m, bridged=None):
    """OSM often leaves tracks unconnected (missing shared node). Join each node to the
    nearest node of a DIFFERENT component within radius_m, with a heavy cost so real
    track is always preferred. Returns number of links added."""
    comp = components(adj)
    cell = radius_m / 100000.0
    grid = {}
    for n, (la, lo) in nodes.items():
        if n in comp:
            grid.setdefault((int(la / cell), int(lo / cell)), []).append(n)
    added, seen = 0, set()
    for n, (la, lo) in nodes.items():
        if n not in comp:
            continue
        gx, gy = int(la / cell), int(lo / cell)
        best, best_d = None, radius_m
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for m in grid.get((gx + dx, gy + dy), []):
                    if comp[m] != comp[n]:
                        d = dist_m(nodes[n], nodes[m])
                        if d < best_d:
                            best, best_d = m, d
        if best is not None and (min(n, best), max(n, best)) not in seen:
            seen.add((min(n, best), max(n, best)))
            w = max(best_d, 1.0) * BRIDGE_PENALTY
            adj[n].append((best, w))
            adj[best].append((n, w))
            added += 1
            if bridged is not None:
                bridged.add((min(n, best), max(n, best)))
    return added


def nearest_node(nodes, lat, lon):
    best = min(nodes, key=lambda i: dist_m(nodes[i], (lat, lon)))
    return best, dist_m(nodes[best], (lat, lon))


def shortest_path(adj, src, dst):
    if src == dst:
        return [src]
    dist, prev, heap = {src: 0.0}, {}, [(0.0, src)]
    while heap:
        d, u = heapq.heappop(heap)
        if u == dst:
            path = [u]
            while u in prev:
                u = prev[u]
                path.append(u)
            return path[::-1]
        if d > dist.get(u, 1e18):
            continue
        for v, w in adj.get(u, []):
            nd = d + w
            if nd < dist.get(v, 1e18):
                dist[v], prev[v] = nd, u
                heapq.heappush(heap, (nd, v))
    return None


def trim_spurs(pts, tol_m=25.0, min_loop_m=100.0):
    """Cut out-and-back tails. Terminal/yard stations make the shortest path run PAST the
    station on the main line and come back on a parallel platform track (Majestic, Kengeri).
    If a later point returns within tol_m of an earlier one after >= min_loop_m of travel,
    the loop between them is dropped so the train never drives to the tip and reverses."""
    out, cum = [], []
    for p in pts:
        if out:
            cum.append(cum[-1] + dist_m(out[-1], p))
        else:
            cum.append(0.0)
        out.append(p)
        for i in range(len(out) - 2):
            if cum[-1] - cum[i] >= min_loop_m and dist_m(out[i], p) <= tol_m:
                out, cum = out[: i + 1], cum[: i + 1]
                out.append(p)
                cum.append(cum[-1] + dist_m(out[-2], p))
                break
    return out


def rdp(pts, tol_m=2.0):
    """Douglas-Peucker: drop points that don't change the shape by more than tol_m."""
    n = len(pts)
    if n < 3:
        return pts
    kx, ky = 111320.0 * math.cos(math.radians(pts[0][0])), 110574.0
    xy = [(p[1] * kx, p[0] * ky) for p in pts]
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        i, j = stack.pop()
        (x1, y1), (x2, y2) = xy[i], xy[j]
        dx, dy = x2 - x1, y2 - y1
        L = math.hypot(dx, dy) or 1e-9
        far, far_d = None, tol_m
        for k in range(i + 1, j):
            d = abs(dy * (xy[k][0] - x1) - dx * (xy[k][1] - y1)) / L
            if d > far_d:
                far, far_d = k, d
        if far is not None:
            keep[far] = True
            stack += [(i, far), (far, j)]
    return [p for p, k in zip(pts, keep) if k]


def build(elements, stations, order, snap_warn_m=400.0):
    nodes, adj, osm_st = build_graph(elements)
    if not nodes:
        raise SystemExit("No railway lines found in the data.")
    notes, bridged = [], set()
    n = bridge_gaps(nodes, adj, 60.0, bridged)
    if n:
        notes.append(f"joined {n} small gaps (<=60 m) in the OSM rail data")
    snapped, report, anchor = {}, [], {}

    def snap_all():
        comp = components(adj)
        sizes = {}
        for c in comp.values():
            sizes[c] = sizes.get(c, 0) + 1
        big = {c for c, k in sizes.items() if k >= 15}  # ignore tiny stubs/sidings
        main_nodes = {i: nodes[i] for i, c in comp.items() if c in big} or \
                     {i: nodes[i] for i in largest_component(adj)}
        for code in order:
            st = stations[code]
            lat, lon, used = st["lat"], st["lon"], None
            want = (st.get("osm_name") or "").lower()
            if want:  # you told us which OSM station this is: start from its position
                hit = [x for x in osm_st if want in x[0].lower()]
                if hit:
                    best = min(hit, key=lambda x: dist_m((x[1], x[2]), (lat, lon)))
                    lat, lon, used = best[1], best[2], best[0]
            nid, d = nearest_node(main_nodes, lat, lon)
            anchor[code] = (lat, lon)
            near = min(osm_st, key=lambda x: dist_m((x[1], x[2]), (st["lat"], st["lon"])), default=None)
            snapped[code] = nid
            report.append({"code": code, "moved_m": round(d), "node": nid, "used_osm": used,
                           "osm_station": (near[0], round(dist_m((near[1], near[2]), (st["lat"], st["lon"])))) if near else None})

    def through_resnap():
        """Terminals/yards (Majestic): the platform node is only reachable by running PAST the station on
        the through line and doubling back. For every interior station, compute the through path between
        its neighbours; if the station's node is not on it, move the station to the nearest node ON it
        (within 300 m), so legs continue in one direction with no hairpin."""
        for i in range(1, len(order) - 1):
            code = order[i]
            path = shortest_path(adj, snapped[order[i - 1]], snapped[order[i + 1]])
            if not path or snapped[code] in set(path):
                continue
            best = min(path, key=lambda n: dist_m(nodes[n], anchor[code]))
            d = dist_m(nodes[best], anchor[code])
            if d <= 300.0:
                snapped[code] = best
                for r in report:
                    if r["code"] == code:
                        r["moved_m"] = round(d)
                        r["note"] = "moved onto the through line (station is a platform/terminal off the main track)"

    leg_gaps = {}

    def route_legs():
        waypoints, legs = {}, []
        leg_gaps.clear()
        for a, b in zip(order, order[1:]):
            path = shortest_path(adj, snapped[a], snapped[b])
            if not path:
                legs.append((a, b, None))
                continue
            gap_m = sum(dist_m(nodes[x], nodes[y]) for x, y in zip(path, path[1:])
                        if (min(x, y), max(x, y)) in bridged)
            leg_gaps[f"{a}->{b}"] = gap_m
            pts = rdp(trim_spurs([nodes[i] for i in path]))
            waypoints[f"{a}-{b}"] = [[round(p[0], 6), round(p[1], 6)] for p in pts[1:-1]]
            legs.append((a, b, sum(dist_m(x, y) for x, y in zip(pts, pts[1:]))))
        return waypoints, legs

    snap_all()
    through_resnap()
    waypoints, legs = route_legs()
    for radius in (150.0, 400.0, 1000.0):  # still broken? bridge wider gaps, step by step
        if all(l[2] for l in legs):
            break
        n = bridge_gaps(nodes, adj, radius, bridged)
        notes.append(f"some legs had no path, so joined {n} gaps up to {int(radius)} m")
        report.clear()
        snap_all()
        through_resnap()
        waypoints, legs = route_legs()
    for leg, g in leg_gaps.items():
        if g > 30:
            notes.append(f"{leg}: {g:.0f} m of this leg is a JOINED GAP (drawn straight, not real track). OSM data is missing there.")
    new_stations = {c: {**stations[c], "lat": nodes[snapped[c]][0], "lon": nodes[snapped[c]][1]} for c in order}
    return new_stations, waypoints, report, legs, snap_warn_m, notes


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", help="use a saved Overpass JSON instead of downloading")
    ap.add_argument("--refresh", action="store_true", help="ignore the cache and download again")
    ap.add_argument("--list-stations", action="store_true", help="print every mainline OSM station name and exit")
    args = ap.parse_args()
    cache = os.path.join(HERE, "rail_raw_v2.json")
    path = args.raw or (cache if os.path.exists(cache) and not args.refresh else None)
    if path:
        data = json.load(open(path, encoding="utf-8"))
        print(f"Using {path}")
    else:
        print("Downloading rail lines from OpenStreetMap (can take ~30s)...")
        data = download()
        json.dump(data, open(cache, "w", encoding="utf-8"))

    if args.list_stations:
        _, _, names = build_graph(data.get("elements", []))
        for n, la, lo in sorted(names):
            print(f"  {n:45} {la:.5f}, {lo:.5f}")
        return

    stations, order, _ = load_stations()
    order = [c for c in order if c in stations]
    new_st, wps, report, legs, warn, notes = build(data.get("elements", []), stations, order)

    print("\nStation snap report (moved = how far your coordinate was from the track):")
    for r in report:
        flag = ('  <-- CHECK: coordinate far from track. Find the right name with --list-stations and add '
                '"osm_name" for this station in stations.json') if r["moved_m"] > warn else ""
        if r["used_osm"]:
            flag = f"  (anchored to OSM station '{r['used_osm']}')"
        o = f"nearest OSM station: {r['osm_station'][0]} ({r['osm_station'][1]} m)" if r["osm_station"] else ""
        print(f"  {r['code']:5} moved {r['moved_m']:>5} m   {o}{flag}")
    for n in notes:
        print("NOTE:", n)
    print("\nLegs:")
    for a, b, d in legs:
        print(f"  {a}->{b}: " + (f"{d/1000:.2f} km along track" if d else "NO RAIL PATH FOUND (straight line used)"))
    if any(d is None for _, _, d in legs):
        print("\nSome legs still failed: the rail data has a gap there. Send me this output.")

    out = os.path.join(HERE, "stations.json")
    if os.path.exists(out) and not os.path.exists(out + ".bak"):
        shutil.copy(out, out + ".bak")
    json.dump({"stations": new_st, "track": order, "waypoints": wps}, open(out, "w", encoding="utf-8"), indent=1)
    print(f"\nWrote {out}  (backup: stations.json.bak). Restart uvicorn.")


if __name__ == "__main__":
    main()
