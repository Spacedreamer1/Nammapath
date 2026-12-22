"""The WHOLE Bengaluru rail network (every line in rail_raw_v2.json), not just the 7-station corridor.

Why: trains reach Bengaluru from Mysuru, Chennai, Tumakuru, Hosur, Hyderabad ... on different lines.
Given a train's current position and the coordinates of its next stops, `route_through` finds the real
track it will take, and the tracker then closes every level crossing along that track.

Needs only rail_raw_v2.json (already produced by build_track.py). Builds in ~0.1 s.
"""
import heapq
import json
import math
import os
from typing import Dict, List, Optional, Tuple

from build_track import bridge_gaps, build_graph, components, dist_m, trim_spurs
from tracker_core import HERE

LatLon = Tuple[float, float]


class RailNetwork:
    CELL = 0.002  # grid cell in degrees (~220 m) for nearest-node lookup

    def __init__(self, elements: list) -> None:
        self.nodes, self.adj, self.stations = build_graph(elements)
        if not self.nodes:
            raise ValueError("no railway lines in the data")
        bridge_gaps(self.nodes, self.adj, 60.0, set())
        comp = components(self.adj)
        sizes: Dict[int, int] = {}
        for c in comp.values():
            sizes[c] = sizes.get(c, 0) + 1
        main = max(sizes, key=sizes.get)
        self.main = {n for n, c in comp.items() if c == main}      # ignore stubs/islands
        self.grid: Dict[Tuple[int, int], List[int]] = {}
        for n in self.main:
            la, lo = self.nodes[n]
            self.grid.setdefault((int(la / self.CELL), int(lo / self.CELL)), []).append(n)

    @classmethod
    def from_file(cls, path: Optional[str] = None) -> "RailNetwork":
        path = path or os.path.join(HERE, "rail_raw_v2.json")
        with open(path, "r", encoding="utf-8") as f:
            return cls(json.load(f).get("elements", []))

    # -- nearest track node
    def snap(self, lat: float, lon: float, max_m: float = 1500.0) -> Optional[Tuple[int, float]]:
        gx, gy = int(lat / self.CELL), int(lon / self.CELL)
        rings = int(max_m / 220.0) + 2
        best, best_d = None, max_m
        for r in range(rings + 1):
            for dx in range(-r, r + 1):
                for dy in range(-r, r + 1):
                    if max(abs(dx), abs(dy)) != r:
                        continue
                    for n in self.grid.get((gx + dx, gy + dy), ()):
                        d = dist_m(self.nodes[n], (lat, lon))
                        if d < best_d:
                            best, best_d = n, d
            if best is not None and r >= 1:   # one extra ring is enough: cells are bigger than the best hit
                break
        return (best, best_d) if best is not None else None

    # -- shortest track path between two nodes (yard/siding tracks cost extra, set in build_graph)
    def path(self, src: int, dst: int) -> Optional[List[int]]:
        if src == dst:
            return [src]
        dist, prev, heap = {src: 0.0}, {}, [(0.0, src)]
        while heap:
            d, u = heapq.heappop(heap)
            if u == dst:
                out = [u]
                while u in prev:
                    u = prev[u]
                    out.append(u)
                return out[::-1]
            if d > dist.get(u, 1e18):
                continue
            for v, w in self.adj.get(u, ()):
                nd = d + w
                if nd < dist.get(v, 1e18):
                    dist[v], prev[v] = nd, u
                    heapq.heappush(heap, (nd, v))
        return None

    def route_through(self, points: List[LatLon], max_snap_m: float = 1500.0) -> Optional[List[LatLon]]:
        """Track polyline passing (near) each point in order. None if any point is off the network
        or two consecutive points are not connected."""
        ids: List[int] = []
        for la, lo in points:
            s = self.snap(la, lo, max_snap_m)
            if s is None:
                return None
            if not ids or ids[-1] != s[0]:
                ids.append(s[0])
        if len(ids) < 2:
            return None
        full: List[int] = []
        for a, b in zip(ids, ids[1:]):
            p = self.path(a, b)
            if p is None:
                return None
            full += p if not full else p[1:]
        pts = trim_spurs([self.nodes[i] for i in full])
        return pts if len(pts) >= 2 else None
