from __future__ import annotations

import html as html_lib
import hashlib
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path

from shapely import affinity
from shapely.geometry import Polygon, box
from shapely.ops import unary_union


PLATE_W = 1500.0
PLATE_L = 13000.0
GAP = 10.0
MARGIN = 0.0
FIT_EPS = 2.0
STEP_X = 20.0
STEP_Y = 20.0
ROTATION_STEP_DEG = 10.0
EXCLUDED_SOURCE_KEYWORDS = [
    # Keep empty by default; add keywords here only when you want to exclude products.
]


def _color_from_source(source: str) -> str:
    # Stable pseudo-random color by source name.
    digest = hashlib.md5(source.encode("utf-8")).hexdigest()
    r = int(digest[0:2], 16)
    g = int(digest[2:4], 16)
    b = int(digest[4:6], 16)
    # Keep colors visible on dark background.
    r = 80 + (r % 140)
    g = 80 + (g % 140)
    b = 80 + (b % 140)
    return f"#{r:02x}{g:02x}{b:02x}"


def _piece_key(source: str, qty_idx: int, slice_idx: int, slice_total: int) -> str:
    return f"{source}|{qty_idx}|{slice_idx}|{slice_total}"


def _mini_svg(vertices: list[tuple[float, float]], color: str = "#38bdf8") -> str:
    if not vertices:
        return "<svg viewBox='0 0 100 100'></svg>"
    xs = [p[0] for p in vertices]
    ys = [p[1] for p in vertices]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    w = max(max_x - min_x, 1.0)
    h = max(max_y - min_y, 1.0)
    scale = min(180.0 / w, 130.0 / h)
    tx = 10.0 - min_x * scale
    ty = 10.0 - min_y * scale
    pts = " ".join(f"{x*scale+tx:.2f},{y*scale+ty:.2f}" for x, y in vertices)
    svg = (
        "<svg viewBox='0 0 200 150' width='200' height='150'>"
        "<rect x='0' y='0' width='200' height='150' fill='#030712'/>"
        f"<polygon points='{pts}' fill='{color}' fill-opacity='0.28' stroke='{color}' stroke-width='1.2'/>"
        "</svg>"
    )
    return svg


def build_piece_library(parts: list[Part], placements: list[Placement]) -> list[dict]:
    placed_keys = {pl.part.piece_id for pl in placements}
    source_total_qty: dict[str, int] = {}
    for p in parts:
        source_total_qty[p.source] = source_total_qty.get(p.source, 0) + 1
    rows: list[dict] = []
    for p in parts:
        poly = Polygon(p.vertices)
        mrr = poly.minimum_rotated_rectangle
        mrr_pts = list(mrr.exterior.coords)[:-1]
        edge_lens: list[float] = []
        for i in range(4):
            x1, y1 = mrr_pts[i]
            x2, y2 = mrr_pts[(i + 1) % 4]
            edge_lens.append(((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5)
        edge_lens.sort()
        min_w = edge_lens[0]
        min_h = edge_lens[2]
        rows.append(
            {
                "source": p.source,
                "piece_id": p.piece_id,
                "qty_index": p.qty_index,
                "slice_index": p.slice_index,
                "slice_total": p.slice_total,
                "cut_angle_deg": p.cut_angle_deg,
                "source_qty_total": source_total_qty.get(p.source, 1),
                "is_placed": p.piece_id in placed_keys,
                "w_mm": p.w,
                "h_mm": p.h,
                "min_w_mm": min_w,
                "min_h_mm": min_h,
                "area_mm2": p.area_mm2,
                "color": _color_from_source(p.source),
                "thumb_svg": _mini_svg(p.vertices, _color_from_source(p.source)),
            }
        )
    rows.sort(key=lambda r: (r["source"], r["qty_index"]))
    return rows


def write_layout_preview(report: dict, out_dir: Path, piece_library: list[dict], svg_inline: str) -> Path:
    stats = report["stats"]
    placements = report["placements"]
    unplaced = report["unplaced"]
    def piece_key(source: str, qty_idx: int, slice_idx: int, slice_total: int) -> str:
        raw = f"{source}|{qty_idx}|{slice_idx}|{slice_total}"
        return html_lib.escape(raw, quote=True)

    placed_rows = "\n".join(
        [
            (
                f"<tr class='piece-row' data-piece-key='{html_lib.escape(p.get('piece_id', _piece_key(p['source'], p['qty_index'], p.get('slice_index',1), p.get('slice_total',1))), quote=True)}'><td>{i+1}</td><td>{p['source']}</td><td>{p['qty_index']}-{p.get('slice_index',1)}/{p.get('slice_total',1)}</td>"
                f"<td>{p['x_mm']},{p['y_mm']}</td><td>{p['w_mm']} x {p['h_mm']}</td>"
                f"<td>{'Yes' if p['rotated_90'] else 'No'}</td></tr>"
            )
            for i, p in enumerate(placements)
        ]
    ) or "<tr><td colspan='6'>No placed parts</td></tr>"

    unplaced_rows = "\n".join(
        [
            (
                f"<tr class='piece-row' data-piece-key='{html_lib.escape(p.get('piece_id', _piece_key(p['source'], p['qty_index'], p.get('slice_index',1), p.get('slice_total',1))), quote=True)}'><td>{i+1}</td><td>{p['source']}</td><td>{p['qty_index']}-{p.get('slice_index',1)}/{p.get('slice_total',1)}</td>"
                f"<td>{p['w_mm']} x {p['h_mm']}</td><td>Exceeds width or no collision-free slot</td></tr>"
            )
            for i, p in enumerate(unplaced)
        ]
    ) or "<tr><td colspan='5'>All parts placed</td></tr>"

    lib_cards = "\n".join(
        [
            (
                f"<article class='lib-card piece-card' data-piece-key='{html_lib.escape(item.get('piece_id', _piece_key(item['source'], item['qty_index'], item['slice_index'], item['slice_total'])), quote=True)}'>"
                f"<div class='lib-svg'>{item['thumb_svg']}</div>"
                f"<h4 title='{html_lib.escape(item['source'])}'>{html_lib.escape(item['source'])}</h4>"
                f"<div class='meta'>Color: <span class='swatch' style='background:{item['color']}'></span> {item['color']}</div>"
                f"<div class='meta'>Source Qty: {item['source_qty_total']}</div>"
                f"<div class='meta'>Piece: #{item['qty_index']}-{item['slice_index']}/{item['slice_total']} | Status: {'Placed' if item['is_placed'] else 'Unplaced'}</div>"
                f"<div class='meta'>Cut Angle: {item.get('cut_angle_deg', 0):.0f}°</div>"
                f"<div class='meta'>AABB: {item['w_mm']:.2f} x {item['h_mm']:.2f} mm</div>"
                f"<div class='meta'>MinRect: {item['min_w_mm']:.2f} x {item['min_h_mm']:.2f} mm</div>"
                f"<div class='meta'>Area: {item['area_mm2']:.2f} mm²</div>"
                "</article>"
            )
            for item in piece_library
        ]
    ) or "<div>No piece library data</div>"

    html = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Layout Preview 1500x13000</title>
  <style>
    body {{ margin: 0; font-family: "Segoe UI","Microsoft YaHei",sans-serif; background:#0b1220; color:#dbeafe; }}
    .wrap {{ max-width: 1800px; margin: 0 auto; padding: 18px; }}
    h1 {{ margin: 0 0 8px; font-size: 24px; }}
    .kpis {{ display:grid; grid-template-columns: repeat(4,minmax(0,1fr)); gap:10px; margin: 12px 0 16px; }}
    .kpi {{ background:#111827; border:1px solid #334155; border-radius:8px; padding:10px; }}
    .kpi b {{ display:block; font-size:20px; color:#22d3ee; }}
    .panel {{ background:#111827; border:1px solid #334155; border-radius:10px; padding:12px; margin-bottom:14px; }}
    .toolbar {{ display:flex; gap:8px; margin-bottom:10px; align-items:center; flex-wrap:wrap; }}
    .btn {{ background:#0f172a; color:#dbeafe; border:1px solid #334155; border-radius:6px; padding:6px 12px; cursor:pointer; }}
    .btn.active {{ border-color:#22d3ee; color:#22d3ee; }}
    .canvas {{ height:760px; display:grid; place-items:center; background:#020617; border:1px solid #334155; border-radius:8px; overflow:auto; }}
    .main-svg-wrap {{ width:100%; max-height:740px; display:grid; place-items:center; transform-origin:center center; transition:transform .2s ease; }}
    .main-svg-wrap svg {{ width:100%; max-height:740px; height:auto; }}
    .rot-90 {{ transform: rotate(90deg); width:auto; max-width:740px; max-height:none; height:100%; }}
    .main-piece {{ transition: opacity .12s ease, stroke-width .12s ease, filter .12s ease; }}
    .draggable-piece {{ cursor: grab; }}
    .draggable-piece.dragging {{ cursor: grabbing; }}
    #layoutSvg.dimmed .main-piece {{ opacity:0.18; }}
    #layoutSvg .main-piece.selected {{
      opacity:1 !important;
      stroke:#fde047 !important;
      stroke-width:5.2 !important;
      fill-opacity:0.72 !important;
      filter: drop-shadow(0 0 3px #fde047) drop-shadow(0 0 8px rgba(253,224,71,.95));
    }}
    .lib-grid {{ display:grid; grid-template-columns: repeat(auto-fill,minmax(260px,1fr)); gap:10px; }}
    .lib-card {{ background:#0b1325; border:1px solid #334155; border-radius:8px; padding:8px; }}
    .lib-card.selected {{ border-color:#22d3ee; box-shadow:0 0 0 2px rgba(34,211,238,.25) inset; }}
    .piece-row {{ cursor:pointer; }}
    .piece-row.selected td {{ background:rgba(34,211,238,.14); }}
    .lib-card h4 {{ margin:6px 0; font-size:12px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }}
    .meta {{ font-size:12px; color:#bfdbfe; line-height:1.5; }}
    .swatch {{ display:inline-block; width:10px; height:10px; border-radius:2px; vertical-align:middle; margin-right:5px; border:1px solid #94a3b8; }}
    .lib-svg {{ border:1px solid #334155; border-radius:6px; overflow:hidden; }}
    .meta .ok {{ color:#22c55e; }}
    .hint {{ color:#93c5fd; font-size:12px; }}
    table {{ width:100%; border-collapse:collapse; font-size:12px; }}
    th, td {{ border-bottom:1px solid #334155; padding:6px; text-align:left; vertical-align:top; }}
    th {{ color:#93c5fd; }}
  </style>
</head>
<body>
  <div class="wrap">
    <h1>排样结果预览（1500 x 13000）</h1>
    <div class="kpis">
      <div class="kpi"><small>Placed / Total</small><b>{stats['placed_parts']} / {stats['total_requested_parts']}</b></div>
      <div class="kpi"><small>Utilization</small><b>{stats['utilization_percent']}%</b></div>
      <div class="kpi"><small>Used Length</small><b>{stats['used_length_mm']} mm</b></div>
      <div class="kpi"><small>Remaining Length</small><b>{stats['remaining_length_mm']} mm</b></div>
    </div>

    <div class="panel">
      <h3>Layout SVG</h3>
      <div class="toolbar">
        <button id="btnVertical" class="btn active" type="button">竖向</button>
        <button id="btnHorizontal" class="btn" type="button">横向</button>
        <button id="btnResetDrag" class="btn" type="button">重置拖动</button>
        <span class="hint">可拖动主图中的零件（含右侧未放入片）手工试摆</span>
      </div>
      <div class="canvas">
        <div id="layoutSvgWrap" class="main-svg-wrap">
          {svg_inline}
        </div>
      </div>
    </div>

    <div class="panel">
      <h3>Placed Parts</h3>
      <table>
        <thead><tr><th>#</th><th>Source</th><th>Qty Index</th><th>Position (mm)</th><th>Size (mm)</th><th>Rot90</th></tr></thead>
        <tbody>{placed_rows}</tbody>
      </table>
    </div>

    <div class="panel">
      <h3>Unplaced Parts</h3>
      <table>
        <thead><tr><th>#</th><th>Source</th><th>Qty Index</th><th>Size (mm)</th><th>Reason</th></tr></thead>
        <tbody>{unplaced_rows}</tbody>
      </table>
    </div>

    <div class="panel">
      <h3>Part Library（按数量展开的拆片实例）</h3>
      <div class="lib-grid">
        {lib_cards}
      </div>
    </div>
  </div>
  <script>
    (function () {{
      const svgWrap = document.getElementById("layoutSvgWrap");
      const btnV = document.getElementById("btnVertical");
      const btnH = document.getElementById("btnHorizontal");
      const btnReset = document.getElementById("btnResetDrag");
      const layoutSvg = document.getElementById("layoutSvg");
      if (!svgWrap || !btnV || !btnH || !layoutSvg) return;

      function setMode(horizontal) {{
        if (horizontal) {{
          svgWrap.classList.add("rot-90");
          btnH.classList.add("active");
          btnV.classList.remove("active");
        }} else {{
          svgWrap.classList.remove("rot-90");
          btnV.classList.add("active");
          btnH.classList.remove("active");
        }}
      }}

      btnV.addEventListener("click", function () {{ setMode(false); }});
      btnH.addEventListener("click", function () {{ setMode(true); }});

      const rows = Array.from(document.querySelectorAll(".piece-row"));
      const cards = Array.from(document.querySelectorAll(".piece-card"));
      const svgPieces = Array.from(document.querySelectorAll(".main-piece"));
      function clearSelection() {{
        rows.forEach(r => r.classList.remove("selected"));
        cards.forEach(c => c.classList.remove("selected"));
        svgPieces.forEach(s => s.classList.remove("selected"));
        if (layoutSvg) layoutSvg.classList.remove("dimmed");
      }}
      function selectByKey(key) {{
        if (!key) return;
        clearSelection();
        rows.filter(r => r.dataset.pieceKey === key).forEach(r => r.classList.add("selected"));
        const matchedSvg = svgPieces.filter(s => s.dataset.pieceKey === key);
        matchedSvg.forEach(s => s.classList.add("selected"));
        if (layoutSvg && matchedSvg.length) layoutSvg.classList.add("dimmed");
        const card = cards.find(c => c.dataset.pieceKey === key);
        if (card) {{
          card.classList.add("selected");
          card.scrollIntoView({{ behavior: "smooth", block: "nearest", inline: "nearest" }});
        }}
      }}
      rows.forEach(r => {{
        r.addEventListener("click", function () {{
          selectByKey(r.dataset.pieceKey);
        }});
      }});
      cards.forEach(c => {{
        c.addEventListener("click", function () {{
          selectByKey(c.dataset.pieceKey);
        }});
      }});

      function toSvgPoint(evt) {{
        const pt = layoutSvg.createSVGPoint();
        pt.x = evt.clientX;
        pt.y = evt.clientY;
        return pt.matrixTransform(layoutSvg.getScreenCTM().inverse());
      }}
      function parsePoints(el) {{
        return (el.getAttribute("points") || "")
          .trim()
          .split(/\\s+/)
          .map(s => s.split(",").map(Number))
          .filter(p => p.length === 2 && Number.isFinite(p[0]) && Number.isFinite(p[1]));
      }}
      function writePoints(el, pts) {{
        el.setAttribute("points", pts.map(p => `${{p[0].toFixed(2)}},${{p[1].toFixed(2)}}`).join(" "));
      }}
      function translatePoints(pts, dx, dy) {{
        return pts.map(p => [p[0] + dx, p[1] + dy]);
      }}

      let drag = null;
      svgPieces.forEach(piece => {{
        piece.addEventListener("pointerdown", function (evt) {{
          const p = toSvgPoint(evt);
          drag = {{
            el: piece,
            start: p,
            basePts: parsePoints(piece),
          }};
          piece.classList.add("dragging");
          piece.setPointerCapture(evt.pointerId);
          selectByKey(piece.dataset.pieceKey);
          evt.preventDefault();
        }});
        piece.addEventListener("pointermove", function (evt) {{
          if (!drag || drag.el !== piece) return;
          const p = toSvgPoint(evt);
          const dx = p.x - drag.start.x;
          const dy = p.y - drag.start.y;
          writePoints(piece, translatePoints(drag.basePts, dx, dy));
        }});
        piece.addEventListener("pointerup", function (evt) {{
          if (!drag || drag.el !== piece) return;
          piece.classList.remove("dragging");
          drag = null;
          piece.releasePointerCapture(evt.pointerId);
        }});
      }});

      if (btnReset) {{
        btnReset.addEventListener("click", function () {{
          svgPieces.forEach(piece => {{
            const orig = piece.getAttribute("data-orig-points");
            if (orig) piece.setAttribute("points", orig);
          }});
          clearSelection();
        }});
      }}
    }})();
  </script>
</body>
</html>
"""
    out = out_dir / "layout_preview.html"
    out.write_text(html, encoding="utf-8")
    return out


def parse_qty_from_name(name: str) -> int:
    hits = re.findall(r"(\d+)\s*个", name)
    if not hits:
        return 1
    try:
        q = int(hits[-1])
    except ValueError:
        return 1
    return q if q > 0 else 1


def rotate_vertices(vertices: list[tuple[float, float]], angle_deg: float) -> list[tuple[float, float]]:
    if abs(angle_deg) < 1e-9:
        return list(vertices)
    ang = math.radians(angle_deg)
    ca, sa = math.cos(ang), math.sin(ang)
    return [(x * ca - y * sa, x * sa + y * ca) for x, y in vertices]


def _slice_poly_by_bands(poly: Polygon, max_width: float) -> list[list[tuple[float, float]]]:
    if not poly.is_valid:
        poly = poly.buffer(0)
    if poly.is_empty:
        return []
    min_x, min_y, max_x, max_y = poly.bounds
    span = max_x - min_x
    if span <= max_width + FIT_EPS:
        vv = [(float(x), float(y)) for x, y in list(poly.exterior.coords)[:-1]]
        return [normalize_vertices(vv)]
    n = max(2, math.ceil(span / max_width))
    pieces: list[list[tuple[float, float]]] = []
    for i in range(n):
        left = min_x + i * max_width
        if left >= max_x - 1e-6:
            break
        right = min(max_x, left + max_width)
        cutter = box(left - 1e-6, min_y - 1.0, right + 1e-6, max_y + 1.0)
        inter = poly.intersection(cutter)
        geoms = []
        if inter.geom_type == "Polygon":
            geoms = [inter]
        elif hasattr(inter, "geoms"):
            geoms = [g for g in inter.geoms if g.geom_type == "Polygon"]
        for g in geoms:
            if g.area < 1.0:
                continue
            vv = [(float(x), float(y)) for x, y in list(g.exterior.coords)[:-1]]
            vv = normalize_vertices(vv)
            pieces.append(vv)
    pieces.sort(key=lambda vv: min(x for x, _ in vv))
    return pieces


def split_polygon_if_needed(vertices: list[tuple[float, float]], max_width: float) -> tuple[list[list[tuple[float, float]]], float]:
    best_score = None
    best_pieces: list[list[tuple[float, float]]] = []
    best_angle = 0.0
    step = int(ROTATION_STEP_DEG)
    for a in range(0, 360, step):
        rv = normalize_vertices(rotate_vertices(vertices, float(a)))
        poly = Polygon(rv)
        pieces = _slice_poly_by_bands(poly, max_width=max_width)
        if not pieces:
            continue
        areas = [float(Polygon(p).area) for p in pieces if len(p) >= 3]
        if not areas:
            continue
        total_area = sum(areas)
        piece_count = len(pieces)
        min_area = min(areas)
        score = (total_area, -piece_count, min_area)
        if best_score is None or score > best_score:
            best_score = score
            best_pieces = pieces
            best_angle = float(a)
    if not best_pieces:
        base = normalize_vertices(vertices)
        return [base], 0.0
    return best_pieces, best_angle


@dataclass
class Part:
    piece_id: str
    source: str
    qty_index: int
    slice_index: int
    slice_total: int
    cut_angle_deg: float
    vertices: list[tuple[float, float]]
    area_mm2: float
    w: float
    h: float


@dataclass
class Placement:
    part: Part
    x: float
    y: float
    rotated: bool
    polygon: Polygon


def rotate_vertices_90(vertices: list[tuple[float, float]]) -> list[tuple[float, float]]:
    return [(-y, x) for x, y in vertices]


def normalize_vertices(vertices: list[tuple[float, float]]) -> list[tuple[float, float]]:
    xs = [p[0] for p in vertices]
    ys = [p[1] for p in vertices]
    min_x, min_y = min(xs), min(ys)
    return [(x - min_x, y - min_y) for x, y in vertices]


def bbox(vertices: list[tuple[float, float]]) -> tuple[float, float]:
    xs = [p[0] for p in vertices]
    ys = [p[1] for p in vertices]
    return max(xs) - min(xs), max(ys) - min(ys)


def load_parts(contour_dir: Path) -> list[Part]:
    parts: list[Part] = []
    max_width = PLATE_W - 2 * MARGIN
    for fp in sorted(contour_dir.glob("*.contour.json")):
        data = json.loads(fp.read_text(encoding="utf-8"))
        source_name = str(data.get("source", fp.name))
        if any(k in source_name for k in EXCLUDED_SOURCE_KEYWORDS):
            continue
        loops = data.get("loops") or []
        if not loops:
            continue
        idx = data.get("primary_loop_index")
        if not isinstance(idx, int) or idx < 0 or idx >= len(loops):
            idx = 0
        loop = loops[idx]
        verts_raw = loop.get("vertices_flat") or []
        if len(verts_raw) < 3:
            continue
        verts = [(float(x), float(y)) for x, y in verts_raw]
        qty = parse_qty_from_name(source_name)
        split_pieces, chosen_angle = split_polygon_if_needed(verts, max_width=max_width)
        for i in range(qty):
            for s_idx, pverts in enumerate(split_pieces, start=1):
                w, h = bbox(pverts)
                area = float(Polygon(pverts).area)
                piece_id = f"{source_name}|q{i+1}|s{s_idx}/{len(split_pieces)}"
                parts.append(
                    Part(
                        piece_id=piece_id,
                        source=source_name,
                        qty_index=i + 1,
                        slice_index=s_idx,
                        slice_total=len(split_pieces),
                        cut_angle_deg=chosen_angle,
                        vertices=pverts,
                        area_mm2=area,
                        w=w,
                        h=h,
                    )
                )
    return parts


def place_parts(parts: list[Part]) -> tuple[list[Placement], list[Part], float]:
    # Rule: anchor the largest part first, then place remaining parts by free-space search.
    queue = sorted(parts, key=lambda p: p.area_mm2, reverse=True)
    placements: list[Placement] = []
    unplaced: list[Part] = []
    used_len = 0.0

    max_width = PLATE_W - 2 * MARGIN + FIT_EPS
    plate_poly = Polygon(
        [
            (MARGIN, MARGIN),
            (PLATE_W - MARGIN, MARGIN),
            (PLATE_W - MARGIN, PLATE_L - MARGIN),
            (MARGIN, PLATE_L - MARGIN),
        ]
    )
    plate_poly_tol = plate_poly.buffer(FIT_EPS)

    def build_options(p: Part) -> list[tuple[bool, float, float, list[tuple[float, float]], Polygon]]:
        # 仅考虑 0/90 两种
        options: list[tuple[bool, float, float, list[tuple[float, float]], Polygon]] = []
        v0 = p.vertices
        w0, h0 = p.w, p.h
        poly0 = Polygon(v0)
        options.append((False, w0, h0, v0, poly0))
        v1 = normalize_vertices(rotate_vertices_90(p.vertices))
        w1, h1 = bbox(v1)
        poly1 = Polygon(v1)
        options.append((True, w1, h1, v1, poly1))
        return options

    def intersects_existing(moved: Polygon) -> bool:
        enlarged = moved.buffer(GAP / 2.0, join_style="mitre")
        for old in placements:
            if enlarged.intersects(old.polygon.buffer(GAP / 2.0, join_style="mitre")):
                return True
        return False

    def free_space_geometry():
        if not placements:
            return plate_poly
        occ = unary_union([p.polygon.buffer(GAP / 2.0, join_style="mitre") for p in placements])
        return plate_poly.difference(occ)

    def iter_candidates_in_free(free_geom, pw: float, ph: float):
        geoms = [free_geom]
        if hasattr(free_geom, "geoms"):
            geoms = list(free_geom.geoms)
        for g in geoms:
            if g.is_empty:
                continue
            min_x, min_y, max_x, max_y = g.bounds
            if max_x - min_x + FIT_EPS < pw or max_y - min_y + FIT_EPS < ph:
                continue
            y = max(MARGIN, min_y)
            y_max = min(PLATE_L - MARGIN - ph + FIT_EPS, max_y - ph + FIT_EPS)
            while y <= y_max:
                x = max(MARGIN, min_x)
                x_max = min(PLATE_W - MARGIN - pw + FIT_EPS, max_x - pw + FIT_EPS)
                while x <= x_max:
                    yield x, y
                    x += STEP_X
                y += STEP_Y

    for idx, p in enumerate(queue):
        options = build_options(p)

        fit_options = [o for o in options if o[1] <= max_width]
        if not fit_options:
            unplaced.append(p)
            continue

        # Largest part: anchor at origin first.
        if idx == 0:
            fit_options.sort(key=lambda x: (-x[1], x[2]))
            anchored = None
            for rotated, pw, ph, pverts, ppoly in fit_options:
                moved = affinity.translate(ppoly, xoff=MARGIN, yoff=MARGIN)
                if plate_poly_tol.contains(moved):
                    anchored = Placement(
                        part=Part(
                            piece_id=p.piece_id,
                            source=p.source,
                            qty_index=p.qty_index,
                            slice_index=p.slice_index,
                            slice_total=p.slice_total,
                            cut_angle_deg=p.cut_angle_deg,
                            vertices=pverts,
                            area_mm2=p.area_mm2,
                            w=pw,
                            h=ph,
                        ),
                        x=MARGIN,
                        y=MARGIN,
                        rotated=rotated,
                        polygon=moved,
                    )
                    used_len = max(used_len, MARGIN + ph + MARGIN)
                    break
            if anchored is None:
                unplaced.append(p)
            else:
                placements.append(anchored)
            continue

        found: Placement | None = None
        best_key = None
        free_geom = free_space_geometry()
        fit_options.sort(key=lambda x: x[2])
        for rotated, pw, ph, pverts, ppoly in fit_options:
            for x, y in iter_candidates_in_free(free_geom, pw, ph):
                moved = affinity.translate(ppoly, xoff=x, yoff=y)
                if not plate_poly_tol.contains(moved):
                    continue
                if intersects_existing(moved):
                    continue
                cand_used = max(used_len, y + ph + MARGIN)
                key = (cand_used, y, x, ph, pw)
                if best_key is None or key < best_key:
                    best_key = key
                    found = Placement(
                        part=Part(
                            piece_id=p.piece_id,
                            source=p.source,
                            qty_index=p.qty_index,
                            slice_index=p.slice_index,
                            slice_total=p.slice_total,
                            cut_angle_deg=p.cut_angle_deg,
                            vertices=pverts,
                            area_mm2=p.area_mm2,
                            w=pw,
                            h=ph,
                        ),
                        x=x,
                        y=y,
                        rotated=rotated,
                        polygon=moved,
                    )

        if found is None:
            unplaced.append(p)
        else:
            placements.append(found)
            used_len = max(used_len, found.y + found.part.h + MARGIN)

    return placements, unplaced, min(used_len, PLATE_L)


def make_svg(placements: list[Placement], unplaced: list[Part], used_len: float, out_svg: Path) -> str:
    pad = 40.0
    max_unplaced_w = max((p.w for p in unplaced), default=300.0)
    right_pool_w = max(520.0, max_unplaced_w + 220.0)
    vb_w = PLATE_W + right_pool_w + 2 * pad
    vb_h = PLATE_L + 2 * pad
    lines: list[str] = []
    lines.append(
        f'<svg id="layoutSvg" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {vb_w:.2f} {vb_h:.2f}" width="900" height="1200">'
    )
    lines.append('<rect x="0" y="0" width="100%" height="100%" fill="#0b1220"/>')
    lines.append(
        f'<rect id="plateRect" x="{pad:.2f}" y="{pad:.2f}" width="{PLATE_W:.2f}" height="{PLATE_L:.2f}" fill="#111827" stroke="#94a3b8" stroke-width="2"/>'
    )
    pool_x = pad + PLATE_W + 80.0
    lines.append(
        f'<rect x="{pool_x-20:.2f}" y="{pad:.2f}" width="{right_pool_w-60:.2f}" height="{PLATE_L:.2f}" fill="#0f172a" stroke="#334155" stroke-width="1.2" rx="8"/>'
    )
    lines.append(
        f'<text x="{pool_x:.2f}" y="{pad + 28:.2f}" fill="#93c5fd" font-size="20" font-family="Segoe UI, Microsoft YaHei">Unplaced Pool (Draggable)</text>'
    )
    if used_len > 0:
        lines.append(
            f'<line x1="{pad:.2f}" y1="{pad + used_len:.2f}" x2="{pad + PLATE_W:.2f}" y2="{pad + used_len:.2f}" stroke="#22d3ee" stroke-dasharray="8 6" stroke-width="2"/>'
        )
    for pl in placements:
        color = _color_from_source(pl.part.source)
        piece_key = html_lib.escape(pl.part.piece_id, quote=True)
        pts = []
        for x, y in pl.part.vertices:
            sx = pad + pl.x + x
            sy = pad + pl.y + y
            pts.append(f"{sx:.2f},{sy:.2f}")
        lines.append(
            f'<polygon class="main-piece draggable-piece placed-piece" data-piece-key="{piece_key}" points="{" ".join(pts)}" data-orig-points="{" ".join(pts)}" fill="{color}" fill-opacity="0.28" stroke="{color}" stroke-width="1.2"/>'
        )

    pool_cursor_y = pad + 60.0
    pool_gap = 24.0
    for p in unplaced:
        color = _color_from_source(p.source)
        piece_key = html_lib.escape(p.piece_id, quote=True)
        pts = []
        for x, y in p.vertices:
            sx = pool_x + x
            sy = pool_cursor_y + y
            pts.append(f"{sx:.2f},{sy:.2f}")
        lines.append(
            f'<polygon class="main-piece draggable-piece unplaced-piece" data-piece-key="{piece_key}" points="{" ".join(pts)}" data-orig-points="{" ".join(pts)}" fill="{color}" fill-opacity="0.22" stroke="{color}" stroke-dasharray="6 4" stroke-width="1.4"/>'
        )
        lines.append(
            f'<text x="{pool_x:.2f}" y="{pool_cursor_y + p.h + 16:.2f}" fill="#93c5fd" font-size="12" font-family="Segoe UI, Microsoft YaHei">#{p.qty_index}-{p.slice_index}/{p.slice_total}</text>'
        )
        pool_cursor_y += p.h + pool_gap + 24.0
    lines.append("</svg>")
    svg_text = "\n".join(lines)
    out_svg.write_text(svg_text, encoding="utf-8")
    return svg_text


def main() -> int:
    root = Path(__file__).resolve().parent
    contour_dir = root / "用户数据" / "contour_out"
    out_dir = contour_dir / "layout_out"
    out_dir.mkdir(parents=True, exist_ok=True)

    parts = load_parts(contour_dir)
    if not parts:
        print("No contour parts found.")
        return 1

    placements, unplaced, used_len = place_parts(parts)
    placed_area = sum(p.part.area_mm2 for p in placements)
    plate_area = PLATE_W * PLATE_L
    utilization = (placed_area / plate_area * 100.0) if plate_area > 0 else 0.0

    out_svg = out_dir / "plate_1500x13000_layout.svg"
    svg_inline = make_svg(placements, unplaced, used_len, out_svg)

    report = {
        "plate": {"width_mm": PLATE_W, "length_mm": PLATE_L, "gap_mm": GAP, "margin_mm": MARGIN},
        "method": "polygon_collision_area_desc_skip_rot36",
        "stats": {
            "total_requested_parts": len(parts),
            "placed_parts": len(placements),
            "unplaced_parts": len(unplaced),
            "used_length_mm": round(used_len, 2),
            "remaining_length_mm": round(max(0.0, PLATE_L - used_len), 2),
            "placed_area_mm2": round(placed_area, 2),
            "plate_area_mm2": round(plate_area, 2),
            "utilization_percent": round(utilization, 2),
        },
        "placements": [
            {
                "source": p.part.source,
                "piece_id": p.part.piece_id,
                "qty_index": p.part.qty_index,
                "slice_index": p.part.slice_index,
                "slice_total": p.part.slice_total,
                "cut_angle_deg": p.part.cut_angle_deg,
                "x_mm": round(p.x, 2),
                "y_mm": round(p.y, 2),
                "w_mm": round(p.part.w, 2),
                "h_mm": round(p.part.h, 2),
                "rotated_90": p.rotated,
            }
            for p in placements
        ],
        "unplaced": [
            {
                "source": p.source,
                "piece_id": p.piece_id,
                "qty_index": p.qty_index,
                "slice_index": p.slice_index,
                "slice_total": p.slice_total,
                "cut_angle_deg": p.cut_angle_deg,
                "w_mm": round(p.w, 2),
                "h_mm": round(p.h, 2),
            }
            for p in unplaced
        ],
        "preview_svg": str(out_svg.name),
    }
    out_json = out_dir / "plate_1500x13000_layout.json"
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    piece_library = build_piece_library(parts, placements)
    out_html = write_layout_preview(report, out_dir, piece_library, svg_inline)

    print("Layout generated.")
    print("JSON:", out_json)
    print("SVG:", out_svg)
    print("HTML:", out_html)
    print(
        f"Placed {len(placements)}/{len(parts)} parts, used length {used_len:.2f} mm, utilization {utilization:.2f}%."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

