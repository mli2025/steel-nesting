# -*- coding: utf-8 -*-
"""Build closed loops from DXF LINE + ARC in modelspace; export JSON / SVG helpers."""

from __future__ import annotations

import itertools
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import ezdxf
from ezdxf.math import Vec3


def _v2(p: Vec3 | tuple) -> tuple[float, float]:
    if isinstance(p, Vec3):
        return (float(p.x), float(p.y))
    return (float(p[0]), float(p[1]))


def _dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _quantize(p: tuple[float, float], tol: float) -> tuple[float, float]:
    if tol <= 0:
        return p
    return (round(p[0] / tol) * tol, round(p[1] / tol) * tol)


@dataclass
class Segment:
    kind: str  # "LINE" | "ARC"
    p0: tuple[float, float]
    p1: tuple[float, float]
    meta: dict[str, Any] = field(default_factory=dict)

    def oriented(self, reverse: bool) -> tuple[tuple[float, float], tuple[float, float]]:
        if reverse:
            return self.p1, self.p0
        return self.p0, self.p1


def _arc_endpoints(center: Vec3, radius: float, start_deg: float, end_deg: float) -> tuple[tuple[float, float], tuple[float, float]]:
    def pt(deg: float) -> tuple[float, float]:
        r = math.radians(deg)
        return (float(center.x) + radius * math.cos(r), float(center.y) + radius * math.sin(r))

    return pt(start_deg), pt(end_deg)


def segments_from_modelspace(msp, tol: float = 1.0) -> list[Segment]:
    out: list[Segment] = []
    for e in msp:
        t = e.dxftype()
        if t == "LINE":
            p0 = _quantize(_v2(e.dxf.start), tol)
            p1 = _quantize(_v2(e.dxf.end), tol)
            out.append(Segment("LINE", p0, p1, {"handle": e.dxf.handle}))
        elif t == "ARC":
            c = e.dxf.center
            r = float(e.dxf.radius)
            sa = float(e.dxf.start_angle)
            ea = float(e.dxf.end_angle)
            p0, p1 = _arc_endpoints(c, r, sa, ea)
            p0 = _quantize(p0, tol)
            p1 = _quantize(p1, tol)
            out.append(
                Segment(
                    "ARC",
                    p0,
                    p1,
                    {
                        "handle": e.dxf.handle,
                        "center": [float(c.x), float(c.y)],
                        "radius": r,
                        "start_angle_deg": sa,
                        "end_angle_deg": ea,
                    },
                )
            )
    return out


def _polygon_area(pts: list[tuple[float, float]]) -> float:
    if len(pts) < 3:
        return 0.0
    s = 0.0
    for i in range(len(pts)):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % len(pts)]
        s += x1 * y2 - x2 * y1
    return 0.5 * s


def _flatten_arc(
    center: tuple[float, float],
    radius: float,
    start_deg: float,
    end_deg: float,
    segments: int = 32,
) -> list[tuple[float, float]]:
    """CCW arc from start angle to end angle (DXF convention)."""
    pts: list[tuple[float, float]] = []
    cx, cy = center
    span = end_deg - start_deg
    while span <= 0:
        span += 360.0
    while span > 360:
        span -= 360.0
    for i in range(1, segments + 1):
        t = i / segments
        ang = math.radians(start_deg + span * t)
        pts.append((cx + radius * math.cos(ang), cy + radius * math.sin(ang)))
    return pts


def _loop_vertices(segments: list[Segment], orientation: list[tuple[int, bool]], flat_arc_segments: int) -> list[tuple[float, float]]:
    eps = max(0.5, 1e-6)
    verts: list[tuple[float, float]] = []

    def push(p: tuple[float, float]) -> None:
        if not verts or _dist(verts[-1], p) > eps:
            verts.append(p)

    for idx, rev in orientation:
        seg = segments[idx]
        a, b = seg.oriented(rev)
        push(a)
        if seg.kind == "LINE":
            push(b)
        else:
            m = seg.meta
            sa = m["start_angle_deg"]
            ea = m["end_angle_deg"]
            arc_pts = _flatten_arc((m["center"][0], m["center"][1]), m["radius"], sa, ea, segments=flat_arc_segments)
            if rev:
                arc_pts = list(reversed(arc_pts))
            for p in arc_pts:
                push(p)
            push(b)
    return verts


def _edge_subset_components(segments: list[Segment], eids: set[int], tol: float) -> list[set[int]]:
    adj: dict[tuple[float, float], list[tuple[tuple[float, float], int, bool]]] = {}
    for si in eids:
        seg = segments[si]
        p0q = _quantize(seg.p0, tol)
        p1q = _quantize(seg.p1, tol)
        adj.setdefault(p0q, []).append((p1q, si, False))
        adj.setdefault(p1q, []).append((p0q, si, True))

    seen_k: set[tuple[float, float]] = set()
    out: list[set[int]] = []
    keys = sorted(adj.keys(), key=lambda t: (t[0], t[1]))
    for start in keys:
        if start in seen_k:
            continue
        stack = [start]
        seen_k.add(start)
        comp_e: set[int] = set()
        while stack:
            u = stack.pop()
            for v, si, _ in adj[u]:
                comp_e.add(si)
                if v not in seen_k:
                    seen_k.add(v)
                    stack.append(v)
        out.append(comp_e)
    return out


def _component_edge_sets(segments: list[Segment], tol: float) -> list[set[int]]:
    return _edge_subset_components(segments, set(range(len(segments))), tol)


def _walk_simple_cycle(
    segments: list[Segment],
    eids: set[int],
    tol: float,
) -> list[tuple[int, bool]] | None:
    """One Eulerian cycle on a 2-regular subgraph; deterministic start / first turn."""
    deg: dict[tuple[float, float], int] = {}
    sub_adj: dict[tuple[float, float], list[tuple[tuple[float, float], int, bool]]] = {}
    for si in eids:
        seg = segments[si]
        a = _quantize(seg.p0, tol)
        b = _quantize(seg.p1, tol)
        deg[a] = deg.get(a, 0) + 1
        deg[b] = deg.get(b, 0) + 1
    if not deg or any(d != 2 for d in deg.values()):
        return None
    for si in eids:
        seg = segments[si]
        a = _quantize(seg.p0, tol)
        b = _quantize(seg.p1, tol)
        sub_adj.setdefault(a, []).append((b, si, False))
        sub_adj.setdefault(b, []).append((a, si, True))

    start = min(deg.keys())
    n = len(eids)

    def walk_from_first(first_step: tuple[tuple[float, float], int, bool]) -> list[tuple[int, bool]] | None:
        o0, si0, rv0 = first_step
        path: list[tuple[int, bool]] = [(si0, rv0)]
        curr, prev = o0, start
        for _ in range(n - 1):
            opts = [(o, si, rv) for o, si, rv in sub_adj[curr] if o != prev]
            if len(opts) != 1:
                return None
            o, si, rv = opts[0]
            path.append((si, rv))
            prev, curr = curr, o
        if curr != start:
            return None
        return path

    starters = [(o, si, rv) for o, si, rv in sub_adj[start]]
    starters.sort(key=lambda t: (t[0][0], t[0][1]))
    for first in starters:
        got = walk_from_first(first)
        if got is not None:
            return got
    return None


def _collect_cycles_from_subset(segments: list[Segment], eids: set[int], tol: float) -> list[list[tuple[int, bool]]]:
    out: list[list[tuple[int, bool]]] = []
    for comp in _edge_subset_components(segments, eids, tol):
        if len(comp) < 3:
            continue
        cyc = _walk_simple_cycle(segments, comp, tol)
        if cyc:
            out.append(cyc)
    return out


def best_loops(segments: list[Segment], tol: float = 1.0, flat_arc_segments: int = 48) -> list[dict[str, Any]]:
    """Closed loops from LINE+ARC; drop up to 2 chord edges so the rest form 2-regular cycles."""
    n = len(segments)
    if n < 3:
        return []

    dropout_sets: list[set[int]] = [set(range(n))]
    for i in range(n):
        dropout_sets.append(set(range(n)) - {i})
    for i, j in itertools.combinations(range(n), 2):
        dropout_sets.append(set(range(n)) - {i, j})

    cycles: list[list[tuple[int, bool]]] = []
    seen_edge_sets: set[frozenset[int]] = set()
    for eids in dropout_sets:
        for cyc in _collect_cycles_from_subset(segments, eids, tol):
            fs = frozenset(si for si, _ in cyc)
            if fs in seen_edge_sets:
                continue
            seen_edge_sets.add(fs)
            cycles.append(cyc)

    xs: list[float] = []
    ys: list[float] = []
    for s in segments:
        xs.extend((s.p0[0], s.p1[0]))
        ys.extend((s.p0[1], s.p1[1]))
    bbox_area = (max(xs) - min(xs)) * (max(ys) - min(ys)) if xs else 0.0
    max_plausible = max(bbox_area * 1.25, 1.0)

    scored: list[tuple[float, list[tuple[int, bool]]]] = []
    for cyc in cycles:
        verts = _loop_vertices(segments, cyc, flat_arc_segments=flat_arc_segments)
        area = abs(_polygon_area(verts))
        if area < 1e-3 or area > max_plausible:
            continue
        scored.append((area, cyc))
    scored.sort(key=lambda x: -x[0])
    if not scored:
        return []

    max_edges = max(len(c) for _, c in scored)
    if max_edges >= 6:
        scored = [(a, c) for a, c in scored if len(c) >= 6]

    best_area = scored[0][0]
    out: list[dict[str, Any]] = []
    for area, cyc in scored:
        if area < best_area * 0.02 and len(out) >= 1:
            break
        verts = _loop_vertices(segments, cyc, flat_arc_segments=flat_arc_segments)
        segs_json: list[dict[str, Any]] = []
        for idx, rev in cyc:
            seg = segments[idx]
            item: dict[str, Any] = {"type": seg.kind, "reverse": rev}
            if seg.kind == "LINE":
                a, b = seg.oriented(rev)
                item["start"] = list(a)
                item["end"] = list(b)
            else:
                m = seg.meta
                item["center"] = list(m["center"])
                item["radius"] = m["radius"]
                item["start_angle_deg"] = m["start_angle_deg"]
                item["end_angle_deg"] = m["end_angle_deg"]
                item["traverse_reverse"] = rev
                a, b = seg.oriented(rev)
                item["start"] = list(a)
                item["end"] = list(b)
            segs_json.append(item)
        out.append(
            {
                "area_mm2": round(area, 4),
                "vertices_flat": [[round(x, 4), round(y, 4)] for x, y in verts],
                "segments": segs_json,
            }
        )
        if len(out) >= 3:
            break
    return out


def circle_as_loop(msp) -> list[dict[str, Any]] | None:
    circles = [e for e in msp if e.dxftype() == "CIRCLE"]
    if len(circles) != 1:
        return None
    c = circles[0].dxf.center
    r = float(circles[0].dxf.radius)
    cx, cy = float(c.x), float(c.y)
    n = 64
    verts = []
    for i in range(n):
        ang = 2 * math.pi * i / n
        verts.append([round(cx + r * math.cos(ang), 4), round(cy + r * math.sin(ang), 4)])
    area = math.pi * r * r
    return [
        {
            "area_mm2": round(area, 4),
            "vertices_flat": verts,
            "segments": [
                {
                    "type": "CIRCLE",
                    "center": [cx, cy],
                    "radius": r,
                }
            ],
        }
    ]


def build_document_loops(path: str | Path, tol: float = 1.0, flat_arc_segments: int = 48) -> dict[str, Any]:
    doc = ezdxf.readfile(path)
    msp = doc.modelspace()
    loops: list[dict[str, Any]] = []
    segs = segments_from_modelspace(msp, tol=tol)
    if segs:
        loops.extend(best_loops(segs, tol=tol, flat_arc_segments=flat_arc_segments))
    if not loops:
        cl = circle_as_loop(msp)
        if cl:
            loops = cl
    ins = int(doc.header.get("$INSUNITS", 4))
    return {
        "source": str(Path(path).name),
        "insunits": ins,
        "tolerance_mm": tol,
        "primary_loop_index": 0 if loops else None,
        "loops": loops,
    }


def loops_to_svg(data: dict[str, Any], padding: float = 50.0) -> str:
    loops = data.get("loops") or []
    all_pts: list[tuple[float, float]] = []
    for lp in loops:
        for xy in lp.get("vertices_flat") or []:
            all_pts.append((float(xy[0]), float(xy[1])))
    if not all_pts:
        return '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="400"><text x="10" y="20">No loops</text></svg>'
    xs = [p[0] for p in all_pts]
    ys = [p[1] for p in all_pts]
    minx, maxx = min(xs) - padding, max(xs) + padding
    miny, maxy = min(ys) - padding, max(ys) + padding
    w = maxx - minx
    h = maxy - miny

    def svg_y(y_cad: float) -> float:
        return maxy - y_cad

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{minx:.4f} 0 {w:.4f} {h:.4f}" width="800" height="600">',
    ]
    colors = ("#cc3333", "#3366cc", "#33aa33")
    for i, lp in enumerate(loops):
        verts = lp.get("vertices_flat") or []
        if len(verts) < 2:
            continue
        x0, y0 = float(verts[0][0]), float(verts[0][1])
        d = f"M {x0:.4f} {svg_y(y0):.4f}"
        for j in range(1, len(verts)):
            xj, yj = float(verts[j][0]), float(verts[j][1])
            d += f" L {xj:.4f} {svg_y(yj):.4f}"
        d += " Z"
        stroke = colors[i % len(colors)]
        parts.append(
            f'<path d="{d}" fill="{stroke}" fill-opacity="0.15" stroke="{stroke}" stroke-width="2" />'
        )
    parts.append("</svg>")
    return "\n".join(parts)


def export_pair(dxf_path: Path, out_dir: Path, tol: float = 1.0) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    data = build_document_loops(dxf_path, tol=tol)
    stem = dxf_path.stem
    json_path = out_dir / f"{stem}.contour.json"
    svg_path = out_dir / f"{stem}.contour.svg"
    json_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    svg_path.write_text(loops_to_svg(data), encoding="utf-8")
    return json_path, svg_path
