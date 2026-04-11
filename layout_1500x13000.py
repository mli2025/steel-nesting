from __future__ import annotations

import html as html_lib
import hashlib
import json
import math
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path

import ezdxf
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
SIMILAR_AREA_RATIO = 0.22
SECOND_SPLIT_MAX_W = 520.0
SECOND_SPLIT_MIN_H = 1800.0
FAST_EXPORT_ONLY = True
DEEPNEST_COMPAT_SCALE = 72.0 / 25.4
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


def write_layout_preview(
    report: dict,
    out_html: Path,
    piece_library: list[dict],
    svg_inline: str,
    current_variant: str,
    variant_map: dict[str, str],
    export_dxf_name: str,
    export_zip_name: str,
) -> Path:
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

    variant_map_js = json.dumps(variant_map, ensure_ascii=False)
    sf_checked = "checked" if "sf1" in current_variant else ""
    pc_checked = "checked" if "pc1" in current_variant else ""
    op_checked = "checked" if "op1" in current_variant else ""
    sa_checked = "checked" if "sa1" in current_variant else ""

    html = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Layout Preview 1500x13000</title>
  <style>
    body {{ margin: 0; font-family: "Segoe UI","Microsoft YaHei",sans-serif; background:#0b1220; color:#dbeafe; }}
    .wrap {{ max-width: 1400px; margin: 0 auto; padding: 18px; }}
    h1 {{ margin: 0 0 8px; font-size: 24px; }}
    .kpis {{ display:grid; grid-template-columns: repeat(4,minmax(0,1fr)); gap:10px; margin: 12px 0 16px; }}
    .kpi {{ background:#111827; border:1px solid #334155; border-radius:8px; padding:10px; }}
    .kpi b {{ display:block; font-size:20px; color:#22d3ee; }}
    .panel {{ background:#111827; border:1px solid #334155; border-radius:10px; padding:12px; margin-bottom:14px; }}
    .toolbar {{ display:flex; gap:8px; margin-bottom:10px; }}
    .btn {{ background:#0f172a; color:#dbeafe; border:1px solid #334155; border-radius:6px; padding:6px 12px; cursor:pointer; }}
    .btn.active {{ border-color:#22d3ee; color:#22d3ee; }}
    .canvas {{ height:760px; display:grid; place-items:center; background:#020617; border:1px solid #334155; border-radius:8px; overflow:auto; }}
    .main-svg-wrap {{ width:100%; max-height:740px; display:grid; place-items:center; transform-origin:center center; transition:transform .2s ease; }}
    .main-svg-wrap svg {{ width:100%; max-height:740px; height:auto; }}
    .rot-90 {{ transform: rotate(90deg); width:auto; max-width:740px; max-height:none; height:100%; }}
    .main-piece {{ transition: opacity .12s ease, stroke-width .12s ease, filter .12s ease; }}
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
        <label class="meta"><input id="optSkeletonFirst" type="checkbox" {sf_checked}/> 异形优先</label>
        <label class="meta"><input id="optPreferContact" type="checkbox" {pc_checked}/> 贴边优先</label>
        <label class="meta"><input id="optOppositePair" type="checkbox" {op_checked}/> 对向成对</label>
        <label class="meta"><input id="optSimilarArea" type="checkbox" {sa_checked}/> 相近面积优先(未切分)</label>
        <button id="btnRecalc" class="btn" type="button">计算</button>
        <button id="btnExportDxf" class="btn" type="button">导出DXF</button>
        <button id="btnExportZip" class="btn" type="button">导出切片ZIP</button>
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
      const btnRecalc = document.getElementById("btnRecalc");
      const btnExportDxf = document.getElementById("btnExportDxf");
      const btnExportZip = document.getElementById("btnExportZip");
      const optSF = document.getElementById("optSkeletonFirst");
      const optPC = document.getElementById("optPreferContact");
      const optOP = document.getElementById("optOppositePair");
      const optSA = document.getElementById("optSimilarArea");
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
      const variantMap = {variant_map_js};
      function jumpVariant() {{
        if (!optSF || !optPC || !optOP || !optSA) return;
        const k = `sf${{optSF.checked ? 1 : 0}}_pc${{optPC.checked ? 1 : 0}}_op${{optOP.checked ? 1 : 0}}_sa${{optSA.checked ? 1 : 0}}`;
        const f = variantMap[k];
        if (f) window.location.href = f;
      }}
      if (btnRecalc) btnRecalc.addEventListener("click", jumpVariant);
      if (btnExportDxf) {{
        btnExportDxf.addEventListener("click", function () {{
          const a = document.createElement("a");
          a.href = encodeURI("{html_lib.escape(export_dxf_name, quote=True)}");
          a.download = "{html_lib.escape(export_dxf_name, quote=True)}";
          document.body.appendChild(a);
          a.click();
          a.remove();
        }});
      }}
      if (btnExportZip) {{
        btnExportZip.addEventListener("click", function () {{
          const a = document.createElement("a");
          a.href = encodeURI("{html_lib.escape(export_zip_name, quote=True)}");
          a.download = "{html_lib.escape(export_zip_name, quote=True)}";
          document.body.appendChild(a);
          a.click();
          a.remove();
        }});
      }}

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
    }})();
  </script>
</body>
</html>
"""
    out = out_html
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


def _subsplit_by_long_edge(vertices: list[tuple[float, float]], max_dim: float) -> list[list[tuple[float, float]]]:
    """If bbox long edge > max_dim, split equally along long axis."""
    v = normalize_vertices(vertices)
    w, h = bbox(v)
    if max(w, h) <= max_dim + FIT_EPS:
        return [v]

    poly = Polygon(v)
    if not poly.is_valid:
        poly = poly.buffer(0)
    if poly.is_empty:
        return [v]

    min_x, min_y, max_x, max_y = poly.bounds
    pieces: list[list[tuple[float, float]]] = []

    if h >= w:
        n = max(2, math.ceil(h / max_dim))
        step = (max_y - min_y) / n
        for i in range(n):
            b = min_y + i * step
            t = min_y + (i + 1) * step
            cutter = box(min_x - 1.0, b - 1e-6, max_x + 1.0, t + 1e-6)
            inter = poly.intersection(cutter)
            geoms = [inter] if inter.geom_type == "Polygon" else [g for g in getattr(inter, "geoms", []) if g.geom_type == "Polygon"]
            for g in geoms:
                if g.area < 1.0:
                    continue
                vv = [(float(x), float(y)) for x, y in list(g.exterior.coords)[:-1]]
                pieces.append(normalize_vertices(vv))
    else:
        n = max(2, math.ceil(w / max_dim))
        step = (max_x - min_x) / n
        for i in range(n):
            l = min_x + i * step
            r = min_x + (i + 1) * step
            cutter = box(l - 1e-6, min_y - 1.0, r + 1e-6, max_y + 1.0)
            inter = poly.intersection(cutter)
            geoms = [inter] if inter.geom_type == "Polygon" else [g for g in getattr(inter, "geoms", []) if g.geom_type == "Polygon"]
            for g in geoms:
                if g.area < 1.0:
                    continue
                vv = [(float(x), float(y)) for x, y in list(g.exterior.coords)[:-1]]
                pieces.append(normalize_vertices(vv))

    return pieces if pieces else [v]


def split_polygon_if_needed(vertices: list[tuple[float, float]], max_width: float) -> tuple[list[list[tuple[float, float]]], float]:
    step = int(ROTATION_STEP_DEG)

    # 1) Try WITHOUT any cut first.
    # If any rotation fits width<=1.5m, keep whole part uncut.
    best_uncut = None
    for a in range(0, 360, step):
        rv = normalize_vertices(rotate_vertices(vertices, float(a)))
        w, h = bbox(rv)
        if w <= max_width + FIT_EPS:
            # Prefer shorter height to reduce used plate length.
            key = (h, w)
            if best_uncut is None or key < best_uncut[0]:
                best_uncut = (key, rv, float(a))
    if best_uncut is not None:
        return [best_uncut[1]], best_uncut[2]

    # 2) Only for parts that cannot fit width in any rotation, try width-driven cutting.
    best_score = None
    best_pieces: list[list[tuple[float, float]]] = []
    best_angle = 0.0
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
        max_long_edge = max(max(*bbox(p)) for p in pieces)
        score = (total_area, -max_long_edge, -piece_count, min_area)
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


@dataclass
class LayoutOptions:
    skeleton_first: bool
    prefer_contact_fit: bool
    force_opposite_pair: bool
    prefer_similar_area_unsplit: bool


def rotate_vertices_90(vertices: list[tuple[float, float]]) -> list[tuple[float, float]]:
    return [(-y, x) for x, y in vertices]


def mirror_vertices_x(vertices: list[tuple[float, float]]) -> list[tuple[float, float]]:
    return [(-x, y) for x, y in vertices]


def normalize_vertices(vertices: list[tuple[float, float]]) -> list[tuple[float, float]]:
    xs = [p[0] for p in vertices]
    ys = [p[1] for p in vertices]
    min_x, min_y = min(xs), min(ys)
    return [(x - min_x, y - min_y) for x, y in vertices]


def bbox(vertices: list[tuple[float, float]]) -> tuple[float, float]:
    xs = [p[0] for p in vertices]
    ys = [p[1] for p in vertices]
    return max(xs) - min(xs), max(ys) - min(ys)


def is_circle_like_part(p: Part) -> bool:
    # Circle-like: near-square bbox and high fill ratio in bbox.
    mm = max(p.w, p.h, 1.0)
    ratio = abs(p.w - p.h) / mm
    fill = p.area_mm2 / max(1.0, p.w * p.h)
    return ratio <= 0.16 and fill >= 0.70 and p.slice_total == 1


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


def place_parts(parts: list[Part], options: LayoutOptions) -> tuple[list[Placement], list[Part], float]:
    # Strategy aligned to target layout style:
    # 1) place large irregular skeleton parts first
    # 2) fill remaining cavities with circle-like parts
    def pick_similar_unsplit_priority(candidates: list[Part]) -> tuple[list[Part], dict[str, str]]:
        # Pairing rule: same-source unsplit parts first, avoid cross-object pairing.
        source_groups: dict[str, list[Part]] = {}
        for p in candidates:
            if p.slice_total != 1:
                continue
            source_groups.setdefault(p.source, []).append(p)

        chosen: list[Part] = []
        partner_map: dict[str, str] = {}
        for _src, group in source_groups.items():
            if len(group) < 2:
                continue
            group.sort(key=lambda p: p.area_mm2, reverse=True)
            i = 0
            while i + 1 < len(group):
                a = group[i]
                b = group[i + 1]
                rel = abs(a.area_mm2 - b.area_mm2) / max(a.area_mm2, b.area_mm2, 1.0)
                # Same source is required; area-similarity still controls whether it's a valid pair.
                if rel <= SIMILAR_AREA_RATIO:
                    if a.area_mm2 >= b.area_mm2:
                        chosen.extend([a, b])
                    else:
                        chosen.extend([b, a])
                    partner_map[a.piece_id] = b.piece_id
                    partner_map[b.piece_id] = a.piece_id
                i += 2
        return chosen, partner_map

    preferred: list[Part] = []
    preferred_ids: set[str] = set()
    pair_partner: dict[str, str] = {}
    if options.prefer_similar_area_unsplit:
        preferred, pair_partner = pick_similar_unsplit_priority(parts)
        preferred_ids = {p.piece_id for p in preferred}

    remaining = [p for p in parts if p.piece_id not in preferred_ids]
    if options.skeleton_first:
        skeleton = [p for p in remaining if not is_circle_like_part(p)]
        fillers = [p for p in remaining if is_circle_like_part(p)]
        queue = preferred + sorted(skeleton, key=lambda p: p.area_mm2, reverse=True) + sorted(
            fillers, key=lambda p: p.area_mm2, reverse=True
        )
    else:
        queue = preferred + sorted(remaining, key=lambda p: p.area_mm2, reverse=True)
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

    def build_options(p: Part) -> list[tuple[bool, bool, float, float, list[tuple[float, float]], Polygon]]:
        # Allow richer orientations so large concave parts can face each other.
        # (0/90/180/270) + mirrored variants.
        candidates: list[tuple[bool, bool, float, float, list[tuple[float, float]], Polygon]] = []
        seen_sig: set[tuple] = set()

        def add_variant(vv: list[tuple[float, float]], rot90_flag: bool, mirrored_flag: bool) -> None:
            v = normalize_vertices(vv)
            w, h = bbox(v)
            sample_step = max(1, len(v) // 24)
            sampled = tuple((round(x, 2), round(y, 2)) for x, y in v[::sample_step])
            sig = (round(w, 2), round(h, 2), len(v), sampled)
            if sig in seen_sig:
                return
            seen_sig.add(sig)
            poly = Polygon(v)
            candidates.append((rot90_flag, mirrored_flag, w, h, v, poly))

        for ang in (0.0, 90.0, 180.0, 270.0):
            add_variant(rotate_vertices(p.vertices, ang), rot90_flag=ang in (90.0, 270.0), mirrored_flag=False)
            add_variant(
                mirror_vertices_x(rotate_vertices(p.vertices, ang)),
                rot90_flag=ang in (90.0, 270.0),
                mirrored_flag=True,
            )

        return candidates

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

    def dominant_edge_angle_deg(poly: Polygon) -> float:
        # Use the longest boundary segment as a proxy for "facing direction".
        coords = list(poly.exterior.coords)
        if len(coords) < 2:
            return 0.0
        best_len = -1.0
        best_angle = 0.0
        for i in range(len(coords) - 1):
            x1, y1 = coords[i]
            x2, y2 = coords[i + 1]
            dx = x2 - x1
            dy = y2 - y1
            seg_len = math.hypot(dx, dy)
            if seg_len > best_len + 1e-6:
                best_len = seg_len
                best_angle = math.degrees(math.atan2(dy, dx)) % 360.0
        return best_angle

    def opposite_penalty_deg(a1: float, a2: float) -> float:
        # 0 means perfectly opposite (180° apart), larger is worse.
        diff = abs((a1 - a2 + 180.0) % 360.0 - 180.0)
        return abs(diff - 180.0)

    for idx, p in enumerate(queue):
        orient_options = build_options(p)

        fit_options = [o for o in orient_options if o[2] <= max_width]
        if not fit_options:
            unplaced.append(p)
            continue

        # Largest part: anchor at origin first.
        if idx == 0:
            fit_options.sort(key=lambda x: (-x[2], x[3]))
            anchored = None
            for rotated, _mirrored, pw, ph, pverts, ppoly in fit_options:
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
        occ_raw = unary_union([pp.polygon for pp in placements]) if placements else None
        pair_mate = None
        pair_mate_id = pair_partner.get(p.piece_id)
        if pair_mate_id:
            pair_mate = next((old for old in placements if old.part.piece_id == pair_mate_id), None)

        same_source_mate = next(
            (
                old
                for old in placements
                if old.part.source == p.source and not is_circle_like_part(old.part)
            ),
            None,
        )

        if pair_mate is not None:
            fit_options.sort(key=lambda x: x[3])
            pair_cx = pair_mate.x + pair_mate.part.w / 2.0
            pair_cy = pair_mate.y + pair_mate.part.h / 2.0
            y_candidates = (
                pair_mate.y - 120.0,
                pair_mate.y - 60.0,
                pair_mate.y,
                pair_mate.y + 60.0,
                pair_mate.y + 120.0,
            )
            for rotated, _mirrored, pw, ph, pverts, ppoly in fit_options:
                x_candidates = (
                    pair_mate.x + pair_mate.part.w + GAP,
                    pair_mate.x - pw - GAP,
                    pair_mate.x + pair_mate.part.w / 2.0 - pw / 2.0,
                )
                for y in y_candidates:
                    if y < MARGIN or y + ph > PLATE_L - MARGIN + FIT_EPS:
                        continue
                    for x in x_candidates:
                        if x < MARGIN or x + pw > PLATE_W - MARGIN + FIT_EPS:
                            continue
                        moved = affinity.translate(ppoly, xoff=x, yoff=y)
                        if not plate_poly_tol.contains(moved):
                            continue
                        if intersects_existing(moved):
                            continue
                        cand_used = max(used_len, y + ph + MARGIN)
                        cx = x + pw / 2.0
                        cy = y + ph / 2.0
                        near_x = abs(cx - pair_cx)
                        near_y = abs(cy - pair_cy)
                        mate_dist = moved.distance(pair_mate.polygon)
                        key = (cand_used, near_y, mate_dist, near_x)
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

        if found is None and options.force_opposite_pair and same_source_mate is not None:
            fit_options.sort(key=lambda x: (0 if x[1] else 1, x[3], x[2]))
            y_start = max(MARGIN, same_source_mate.y - 500.0)
            y_end = min(PLATE_L - MARGIN, same_source_mate.y + same_source_mate.part.h + 500.0)
            mate_angle = dominant_edge_angle_deg(same_source_mate.polygon)
            for rotated, mirrored, pw, ph, pverts, ppoly in fit_options:
                if not mirrored:
                    continue
                y = y_start
                while y <= y_end:
                    for x in (same_source_mate.x - 140.0, same_source_mate.x - 70.0, same_source_mate.x, same_source_mate.x + 70.0, same_source_mate.x + 140.0):
                        if x < MARGIN or x + pw > PLATE_W - MARGIN + FIT_EPS:
                            continue
                        moved = affinity.translate(ppoly, xoff=x, yoff=y)
                        if not plate_poly_tol.contains(moved):
                            continue
                        if intersects_existing(moved):
                            continue
                        cand_used = max(used_len, y + ph + MARGIN)
                        opp_pen = opposite_penalty_deg(dominant_edge_angle_deg(moved), mate_angle)
                        center_gap = abs((y + ph / 2.0) - (same_source_mate.y + same_source_mate.part.h / 2.0))
                        mate_dist = moved.distance(same_source_mate.polygon)
                        # Hard-prioritize opposite facing by longest edge, then optimize compactness.
                        key = (opp_pen, cand_used, center_gap, mate_dist, abs(x - same_source_mate.x))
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
                    y += 10.0

        if found is None:
            fit_options.sort(key=lambda x: x[3])
        for rotated, _mirrored, pw, ph, pverts, ppoly in fit_options:
            if found is not None:
                break
            for x, y in iter_candidates_in_free(free_geom, pw, ph):
                moved = affinity.translate(ppoly, xoff=x, yoff=y)
                if not plate_poly_tol.contains(moved):
                    continue
                if intersects_existing(moved):
                    continue
                cand_used = max(used_len, y + ph + MARGIN)
                # Prefer compact length first, then top-down placement,
                # then tighter contact with existing geometry (smaller distance).
                contact_dist = moved.distance(occ_raw) if (occ_raw is not None and options.prefer_contact_fit) else 0.0
                key = (cand_used, y, contact_dist, x, ph, pw)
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


def make_svg(placements: list[Placement], used_len: float, out_svg: Path) -> str:
    pad = 40.0
    vb_w = PLATE_W + 2 * pad
    vb_h = PLATE_L + 2 * pad
    lines: list[str] = []
    lines.append(
        f'<svg id="layoutSvg" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {vb_w:.2f} {vb_h:.2f}" width="900" height="1200">'
    )
    lines.append('<rect x="0" y="0" width="100%" height="100%" fill="#0b1220"/>')
    lines.append(
        f'<rect id="plateRect" x="{pad:.2f}" y="{pad:.2f}" width="{PLATE_W:.2f}" height="{PLATE_L:.2f}" fill="#111827" stroke="#94a3b8" stroke-width="2"/>'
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
            f'<polygon class="main-piece placed-piece" data-piece-key="{piece_key}" points="{" ".join(pts)}" fill="{color}" fill-opacity="0.28" stroke="{color}" stroke-width="1.2"/>'
        )
    lines.append("</svg>")
    svg_text = "\n".join(lines)
    out_svg.write_text(svg_text, encoding="utf-8")
    return svg_text


def write_sliced_parts_dxf(parts: list[Part], out_dxf: Path, scale_factor: float = 1.0) -> Path:
    # Export already-split parts to a single DXF for external nesting tools.
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4  # millimeters
    doc.header["$MEASUREMENT"] = 1  # metric
    doc.header["$LUNITS"] = 2  # decimal
    msp = doc.modelspace()

    # Arrange slices in rows to avoid overlap while keeping original geometry.
    gap_x = 120.0
    gap_y = 220.0
    cursor_x = 0.0
    cursor_y = 0.0
    row_h = 0.0
    row_max_w = 12000.0

    for idx, p in enumerate(parts, start=1):
        if cursor_x > 0 and (cursor_x + p.w) > row_max_w:
            cursor_x = 0.0
            cursor_y += row_h + gap_y
            row_h = 0.0

        pts = [((x + cursor_x) * scale_factor, (y + cursor_y) * scale_factor) for x, y in p.vertices]
        if pts and pts[0] != pts[-1]:
            pts.append(pts[0])
        msp.add_lwpolyline(pts, dxfattribs={"closed": True})

        cursor_x += p.w + gap_x
        row_h = max(row_h, p.h)

    out_dxf.parent.mkdir(parents=True, exist_ok=True)
    doc.saveas(str(out_dxf))
    return out_dxf


def _safe_name(name: str) -> str:
    return re.sub(r"[^\w\-\.]+", "_", name, flags=re.UNICODE).strip("_")


def secondary_split_for_export(parts: list[Part]) -> list[Part]:
    # Second-stage split for very slender tall slices to improve external nesting fit.
    out: list[Part] = []
    for p in parts:
        if not (p.w <= SECOND_SPLIT_MAX_W and p.h >= SECOND_SPLIT_MIN_H):
            out.append(p)
            continue

        poly = Polygon(p.vertices)
        min_x, min_y, max_x, max_y = poly.bounds
        mid_y = (min_y + max_y) / 2.0
        clips = [
            box(min_x - 1.0, min_y - 1.0, max_x + 1.0, mid_y),
            box(min_x - 1.0, mid_y, max_x + 1.0, max_y + 1.0),
        ]

        split_polys: list[Polygon] = []
        for clip in clips:
            inter = poly.intersection(clip)
            if inter.is_empty:
                continue
            geoms = [inter]
            if hasattr(inter, "geoms"):
                geoms = list(inter.geoms)
            for g in geoms:
                if isinstance(g, Polygon) and g.area > 1.0:
                    split_polys.append(g)

        if len(split_polys) < 2:
            out.append(p)
            continue

        split_polys.sort(key=lambda g: g.area, reverse=True)
        kept = split_polys[:2]
        for idx, g in enumerate(kept, start=1):
            verts = normalize_vertices(list(g.exterior.coords)[:-1])
            w, h = bbox(verts)
            out.append(
                Part(
                    piece_id=f"{p.piece_id}|ss{idx}/2",
                    source=p.source,
                    qty_index=p.qty_index,
                    slice_index=p.slice_index,
                    slice_total=p.slice_total,
                    cut_angle_deg=p.cut_angle_deg,
                    vertices=verts,
                    area_mm2=float(g.area),
                    w=w,
                    h=h,
                )
            )
    return out


def write_sliced_parts_bundle(
    parts: list[Part],
    out_dir: Path,
    merged_name: str = "sliced_parts_for_nesting.dxf",
    zip_name: str = "sliced_parts_dxf_bundle.zip",
    scale_factor: float = 1.0,
) -> tuple[Path, Path, int]:
    out_dir.mkdir(parents=True, exist_ok=True)
    parts_dir = out_dir / "sliced_parts_dxf"
    parts_dir.mkdir(parents=True, exist_ok=True)

    # Clean old per-part files to avoid stale outputs.
    for old in parts_dir.glob("*.dxf"):
        old.unlink(missing_ok=True)

    export_parts = secondary_split_for_export(parts)

    count = 0
    for i, p in enumerate(export_parts, start=1):
        doc = ezdxf.new("R2010")
        doc.header["$INSUNITS"] = 4  # millimeters
        doc.header["$MEASUREMENT"] = 1  # metric
        doc.header["$LUNITS"] = 2  # decimal
        msp = doc.modelspace()
        pts = [(x * scale_factor, y * scale_factor) for x, y in p.vertices]
        if pts and pts[0] != pts[-1]:
            pts.append(pts[0])
        msp.add_lwpolyline(pts, dxfattribs={"closed": True})
        # Include piece_id + running index to avoid accidental overwrite after secondary split.
        base = _safe_name(f"{p.piece_id}_{p.source}_q{p.qty_index}_s{p.slice_index}-{p.slice_total}_{i}")
        out_file = parts_dir / f"{base}.dxf"
        doc.saveas(str(out_file))
        count += 1

    zip_path = out_dir / zip_name
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(parts_dir.glob("*.dxf")):
            zf.write(f, arcname=f.name)

    merged = write_sliced_parts_dxf(export_parts, out_dir / merged_name, scale_factor=scale_factor)
    return merged, zip_path, count


def main() -> int:
    root = Path(__file__).resolve().parent
    contour_dir = root / "用户数据" / "contour_out"
    out_dir = contour_dir / "layout_out"
    out_dir.mkdir(parents=True, exist_ok=True)

    parts = load_parts(contour_dir)
    if not parts:
        print("No contour parts found.")
        return 1

    export_dxf_name = "sliced_parts_for_deepnest.dxf"
    export_zip_name = "sliced_parts_dxf_bundle_for_deepnest.zip"
    sliced_dxf, sliced_zip, sliced_count = write_sliced_parts_bundle(
        parts,
        out_dir,
        merged_name=export_dxf_name,
        zip_name=export_zip_name,
        scale_factor=DEEPNEST_COMPAT_SCALE,
    )

    if FAST_EXPORT_ONLY:
        print("Export-only mode enabled, layout solving skipped.")
        print("Sliced DXF:", sliced_dxf)
        print("Sliced ZIP:", sliced_zip)
        print("Sliced piece files:", sliced_count)
        return 0

    variants: list[tuple[str, LayoutOptions]] = []
    for sf in (1, 0):
        for pc in (1, 0):
            for op in (1, 0):
                for sa in (1, 0):
                    key = f"sf{sf}_pc{pc}_op{op}_sa{sa}"
                    variants.append(
                        (
                            key,
                            LayoutOptions(
                                skeleton_first=bool(sf),
                                prefer_contact_fit=bool(pc),
                                force_opposite_pair=bool(op),
                                prefer_similar_area_unsplit=bool(sa),
                            ),
                        )
                    )
    variant_map = {k: f"layout_preview_{k}.html" for k, _ in variants}
    default_key = "sf1_pc1_op1_sa1"

    for key, opts in variants:
        placements, unplaced, used_len = place_parts(parts, opts)
        placed_area = sum(p.part.area_mm2 for p in placements)
        plate_area = PLATE_W * PLATE_L
        utilization = (placed_area / plate_area * 100.0) if plate_area > 0 else 0.0

        out_svg = out_dir / f"plate_1500x13000_layout_{key}.svg"
        svg_inline = make_svg(placements, used_len, out_svg)

        report = {
            "plate": {"width_mm": PLATE_W, "length_mm": PLATE_L, "gap_mm": GAP, "margin_mm": MARGIN},
            "method": "polygon_collision_area_desc_skip_rot36",
            "options": {
                "skeleton_first": opts.skeleton_first,
                "prefer_contact_fit": opts.prefer_contact_fit,
                "force_opposite_pair": opts.force_opposite_pair,
                "prefer_similar_area_unsplit": opts.prefer_similar_area_unsplit,
            },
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

        out_json = out_dir / f"plate_1500x13000_layout_{key}.json"
        out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        piece_library = build_piece_library(parts, placements)
        out_html = out_dir / f"layout_preview_{key}.html"
        write_layout_preview(
            report,
            out_html,
            piece_library,
            svg_inline,
            key,
            variant_map,
            export_dxf_name,
            export_zip_name,
        )

        # Keep compatibility names pointing to default variant.
        if key == default_key:
            (out_dir / "plate_1500x13000_layout.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            (out_dir / "plate_1500x13000_layout.svg").write_text(svg_inline, encoding="utf-8")
            write_layout_preview(
                report,
                out_dir / "layout_preview.html",
                piece_library,
                svg_inline,
                key,
                variant_map,
                export_dxf_name,
                export_zip_name,
            )

        print(f"[{key}] Placed {len(placements)}/{len(parts)} parts, used length {used_len:.2f} mm, utilization {utilization:.2f}%.")

    print("Layout generated.")
    print("Default HTML:", out_dir / "layout_preview.html")
    print("Sliced DXF:", sliced_dxf)
    print("Sliced ZIP:", sliced_zip)
    print("Sliced piece files:", sliced_count)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

