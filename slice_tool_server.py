from __future__ import annotations

import io
import json
import re
import uuid
import zipfile
from datetime import datetime
from pathlib import Path

import ezdxf
from shapely import affinity
from flask import Flask, jsonify, request, send_file, send_from_directory
from shapely.geometry import Polygon, box

from dxf_contour import export_pair
from layout_1500x13000 import normalize_vertices, rotate_vertices, split_polygon_if_needed

APP = Flask(__name__)
APP_VERSION = "slice-tool-v2.2"
APP_BOOT = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
ROOT = Path(__file__).resolve().parent
SESSION_DIR = ROOT / "用户数据" / "slice_tool_session"
UPLOAD_DIR = SESSION_DIR / "uploads"
CONTOUR_DIR = SESSION_DIR / "contours"
EXPORT_DIR = SESSION_DIR / "exports"


def ensure_dirs() -> None:
    for d in (SESSION_DIR, UPLOAD_DIR, CONTOUR_DIR, EXPORT_DIR):
        d.mkdir(parents=True, exist_ok=True)


ensure_dirs()

STATE: dict = {
    "config": {
        "plate_length_mm": 13000.0,
        "plate_width_mm": 1500.0,
        "base_ref_mm": 1500.0,
        "margin_mm": 10.0,
        "rotate_scan": True,
    },
    "sources": [],
    "pieces": [],
}


def parse_qty_from_name(name: str) -> int:
    hits = re.findall(r"(\d+)\s*个", name)
    if not hits:
        return 1
    q = int(hits[-1])
    return q if q > 0 else 1


def bbox(vertices: list[tuple[float, float]]) -> tuple[float, float]:
    xs = [x for x, _ in vertices]
    ys = [y for _, y in vertices]
    return max(xs) - min(xs), max(ys) - min(ys)


def _translate_vertices(vertices: list[tuple[float, float]], tx: float, ty: float) -> list[tuple[float, float]]:
    return [(x + tx, y + ty) for x, y in vertices]


def _collect_exterior_vertices(geom) -> list[tuple[float, float]]:
    if geom is None or geom.is_empty:
        return []
    gtype = getattr(geom, "geom_type", "")
    if gtype == "Polygon":
        return [(float(x), float(y)) for x, y in list(geom.exterior.coords)[:-1]]
    if gtype in ("MultiPolygon", "GeometryCollection"):
        pts: list[tuple[float, float]] = []
        for sub in getattr(geom, "geoms", []):
            pts.extend(_collect_exterior_vertices(sub))
        return pts
    return []


def _fit_piece_into_target(target_poly, piece_vertices: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Place a local piece back into target polygon coordinates."""
    if target_poly.is_empty:
        return list(piece_vertices)
    piece_poly_local = Polygon(piece_vertices)
    if piece_poly_local.is_empty:
        return list(piece_vertices)
    p_area = float(piece_poly_local.area)
    target_vertices = _collect_exterior_vertices(target_poly)
    if not target_vertices:
        return list(piece_vertices)

    piece_pts = list(piece_vertices)

    def sample_points(points: list[tuple[float, float]], limit: int = 80) -> list[tuple[float, float]]:
        if len(points) <= limit:
            return points
        step = max(1, len(points) // limit)
        return points[::step]

    candidate_piece_pts = sample_points(piece_pts, 80)
    candidate_target_pts = sample_points(target_vertices, 120)
    best = None  # (outside_area, -inter_area, fit_penalty, tx, ty)

    def consider(tx: float, ty: float) -> None:
        nonlocal best
        moved = affinity.translate(piece_poly_local, xoff=tx, yoff=ty)
        inter_area = float(moved.intersection(target_poly).area)
        outside = max(0.0, p_area - inter_area)
        fit_penalty = float(moved.symmetric_difference(moved.intersection(target_poly)).area)
        key = (outside, -inter_area, fit_penalty, abs(tx), abs(ty), tx, ty)
        if best is None or key < best:
            best = key

    for px, py in candidate_piece_pts:
        for tx0, ty0 in candidate_target_pts:
            tx = tx0 - px
            ty = ty0 - py
            consider(tx, ty)

    if best is None:
        return list(piece_vertices)

    base_tx = float(best[5])
    base_ty = float(best[6])
    # Fine search around best vertex-align result for sub-mm correction.
    for dx in (-2.0, -1.0, -0.5, 0.0, 0.5, 1.0, 2.0):
        for dy in (-2.0, -1.0, -0.5, 0.0, 0.5, 1.0, 2.0):
            consider(base_tx + dx, base_ty + dy)

    if best is None:
        return list(piece_vertices)
    return _translate_vertices(piece_vertices, float(best[5]), float(best[6]))


def map_slices_to_source(source_vertices: list[tuple[float, float]], slices: list[list[tuple[float, float]]]) -> list[list[tuple[float, float]]]:
    source_poly = Polygon(source_vertices)
    if source_poly.is_empty:
        return [list(s) for s in slices]
    remain = source_poly
    mapped: list[list[tuple[float, float]] | None] = [None] * len(slices)
    # Anchor large pieces first, then place small residual arcs.
    order = sorted(
        range(len(slices)),
        key=lambda i: float(Polygon(slices[i]).area) if len(slices[i]) >= 3 else 0.0,
        reverse=True,
    )
    for pidx in order:
        s = slices[pidx]
        placed = _fit_piece_into_target(remain, s)
        mapped[pidx] = placed
        cut_poly = Polygon(placed)
        if not cut_poly.is_empty:
            remain = remain.difference(cut_poly.buffer(0.05))

    return [m if m is not None else list(slices[i]) for i, m in enumerate(mapped)]


def _slice_direct(vertices: list[tuple[float, float]], max_width: float) -> list[list[tuple[float, float]]]:
    poly = Polygon(normalize_vertices(vertices))
    if poly.is_empty:
        return []
    min_x, min_y, max_x, max_y = poly.bounds
    span = max_x - min_x
    if span <= max_width:
        return [normalize_vertices(vertices)]
    n = max(2, int((span + max_width - 1) // max_width))
    pieces: list[list[tuple[float, float]]] = []
    for i in range(n):
        left = min_x + i * max_width
        right = min(max_x, left + max_width)
        inter = poly.intersection(box(left - 1e-6, min_y - 1.0, right + 1e-6, max_y + 1.0))
        geoms = [inter] if inter.geom_type == "Polygon" else [g for g in getattr(inter, "geoms", []) if g.geom_type == "Polygon"]
        for g in geoms:
            if g.area < 1.0:
                continue
            pieces.append(normalize_vertices([(float(x), float(y)) for x, y in list(g.exterior.coords)[:-1]]))
    return pieces


def clear_folder(folder: Path, glob_pat: str) -> None:
    for f in folder.glob(glob_pat):
        if f.is_file():
            f.unlink(missing_ok=True)


def source_payload(src: dict) -> dict:
    return {
        "id": src["id"],
        "name": src["name"],
        "qty": src["qty"],
        "w_mm": src["w_mm"],
        "h_mm": src["h_mm"],
        "area_mm2": src["area_mm2"],
        "svg_url": f"/session-files/contours/{src['svg_name']}",
        "json_url": f"/session-files/contours/{src['json_name']}",
        "vertices": src["vertices"],
        "display_vertices": src.get("display_vertices", src["vertices"]),
        "cut_angle_deg": src.get("cut_angle_deg", 0.0),
    }


def piece_payload(piece: dict) -> dict:
    return {
        "id": piece["id"],
        "source_id": piece["source_id"],
        "source_name": piece["source_name"],
        "qty_index": piece["qty_index"],
        "slice_index": piece["slice_index"],
        "slice_total": piece["slice_total"],
        "cut_angle_deg": piece["cut_angle_deg"],
        "w_mm": piece["w_mm"],
        "h_mm": piece["h_mm"],
        "area_mm2": piece["area_mm2"],
        "vertices": piece["vertices"],
        "display_vertices": piece.get("display_vertices", piece["vertices"]),
    }


def build_state_payload() -> dict:
    return {
        "config": STATE["config"],
        "sources": [source_payload(s) for s in STATE["sources"]],
        "pieces": [piece_payload(p) for p in STATE["pieces"]],
    }


@APP.get("/")
def home():
    return UI_HTML.replace("__APP_VERSION__", APP_VERSION).replace("__APP_BOOT__", APP_BOOT)


@APP.after_request
def no_cache(resp):
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


@APP.get("/session-files/<path:subpath>")
def session_files(subpath: str):
    return send_from_directory(str(SESSION_DIR), subpath)


@APP.get("/api/state")
def api_state():
    return jsonify(build_state_payload())


@APP.get("/api/logo")
def api_logo():
    logo_path = ROOT / "arbore_logo.png"
    if logo_path.exists():
        return send_file(logo_path)
    return "", 404


def _handle_import(load_only: bool):
    ensure_dirs()
    clear_folder(UPLOAD_DIR, "*.dxf")
    clear_folder(CONTOUR_DIR, "*.contour.*")
    STATE["sources"] = []
    STATE["pieces"] = []

    plate_length = float(request.form.get("plate_length_mm", "13000"))
    plate_width = float(request.form.get("plate_width_mm", "1500"))
    base_ref = float(request.form.get("base_ref_mm", "1500"))
    margin = float(request.form.get("margin_mm", "10"))
    rotate_scan = request.form.get("rotate_scan", "1") == "1"

    STATE["config"] = {
        "plate_length_mm": plate_length,
        "plate_width_mm": plate_width,
        "base_ref_mm": base_ref,
        "margin_mm": margin,
        "rotate_scan": rotate_scan,
    }

    files = request.files.getlist("files")
    if not files:
        return jsonify({"error": "No files uploaded"}), 400

    max_width = max(1.0, base_ref - margin)
    for f in files:
        if not f.filename.lower().endswith(".dxf"):
            continue
        name = Path(f.filename).name
        up_path = UPLOAD_DIR / name
        f.save(up_path)

        jp, sp = export_pair(up_path, CONTOUR_DIR, tol=1.0)
        data = json.loads(jp.read_text(encoding="utf-8"))
        loops = data.get("loops") or []
        if not loops:
            continue
        idx = data.get("primary_loop_index", 0)
        if not isinstance(idx, int) or idx < 0 or idx >= len(loops):
            idx = 0
        vertices = [(float(x), float(y)) for x, y in (loops[idx].get("vertices_flat") or [])]
        if len(vertices) < 3:
            continue
        v = normalize_vertices(vertices)
        sw, sh = bbox(v)
        source_id = str(uuid.uuid4())
        qty = parse_qty_from_name(name)
        if load_only:
            slices_base = [list(v)]
            ang = 0.0
        elif rotate_scan:
            slices_base, ang = split_polygon_if_needed(v, max_width=max_width)
        else:
            slices_base = _slice_direct(v, max_width=max_width)
            ang = 0.0

        display_vertices = normalize_vertices(rotate_vertices(v, ang)) if abs(ang) > 1e-9 else list(v)
        STATE["sources"].append(
            {
                "id": source_id,
                "name": name,
                "qty": qty,
                "w_mm": sw,
                "h_mm": sh,
                "area_mm2": float(Polygon(v).area),
                "svg_name": sp.name,
                "json_name": jp.name,
                "vertices": v,
                "display_vertices": display_vertices,
                "cut_angle_deg": float(ang),
            }
        )

        if not load_only:
            for qidx in range(1, qty + 1):
                slices = [list(sv) for sv in slices_base]
                mapped_slices = map_slices_to_source(display_vertices, slices)
                for sidx, sv in enumerate(slices, start=1):
                    w, h = bbox(sv)
                    STATE["pieces"].append(
                        {
                            "id": str(uuid.uuid4()),
                            "source_id": source_id,
                            "source_name": name,
                            "qty_index": qidx,
                            "slice_index": sidx,
                            "slice_total": len(slices),
                            "cut_angle_deg": float(ang),
                            "vertices": sv,
                            "display_vertices": mapped_slices[sidx - 1] if sidx - 1 < len(mapped_slices) else list(sv),
                            "w_mm": w,
                            "h_mm": h,
                            "area_mm2": float(Polygon(sv).area),
                        }
                    )

    return jsonify(build_state_payload())


@APP.post("/api/load-sources")
def api_load_sources():
    return _handle_import(load_only=True)


@APP.post("/api/import")
def api_import():
    return _handle_import(load_only=False)


def split_piece_with_angle(vertices: list[tuple[float, float]], angle_deg: float, cut_height: float) -> list[list[tuple[float, float]]]:
    rv = normalize_vertices(rotate_vertices(vertices, angle_deg))
    poly = Polygon(rv)
    if poly.is_empty:
        return [vertices]
    min_x, min_y, max_x, max_y = poly.bounds
    cut_y = max(min_y + 1.0, min(max_y - 1.0, min_y + cut_height))
    lower = poly.intersection(box(min_x - 1.0, min_y - 1.0, max_x + 1.0, cut_y))
    upper = poly.intersection(box(min_x - 1.0, cut_y, max_x + 1.0, max_y + 1.0))

    out: list[list[tuple[float, float]]] = []
    for g in (lower, upper):
        geoms = [g] if g.geom_type == "Polygon" else [x for x in getattr(g, "geoms", []) if x.geom_type == "Polygon"]
        for h in geoms:
            if h.area < 1.0:
                continue
            vv = normalize_vertices([(float(x), float(y)) for x, y in list(h.exterior.coords)[:-1]])
            back = normalize_vertices(rotate_vertices(vv, -angle_deg))
            out.append(back)
    return out if len(out) >= 2 else [vertices]


def split_piece_preview_raw(
    vertices: list[tuple[float, float]],
    angle_deg: float,
    cut_height: float,
) -> tuple[list[tuple[float, float]], float, list[list[tuple[float, float]]]]:
    rv = normalize_vertices(rotate_vertices(vertices, angle_deg))
    poly = Polygon(rv)
    if poly.is_empty:
        return rv, 0.0, []
    min_x, min_y, max_x, max_y = poly.bounds
    cut_y = max(min_y + 1.0, min(max_y - 1.0, min_y + cut_height))
    lower = poly.intersection(box(min_x - 1.0, min_y - 1.0, max_x + 1.0, cut_y))
    upper = poly.intersection(box(min_x - 1.0, cut_y, max_x + 1.0, max_y + 1.0))
    out: list[list[tuple[float, float]]] = []
    for g in (lower, upper):
        geoms = [g] if g.geom_type == "Polygon" else [x for x in getattr(g, "geoms", []) if x.geom_type == "Polygon"]
        for h in geoms:
            if h.area < 1.0:
                continue
            out.append([(float(x), float(y)) for x, y in list(h.exterior.coords)[:-1]])
    return rv, cut_y, out


@APP.post("/api/secondary/preview")
def api_secondary_preview():
    data = request.get_json(force=True)
    pid = data.get("piece_id")
    angle = float(data.get("angle_deg", 0))
    cut_height = float(data.get("cut_height_mm", 1500))
    piece = next((p for p in STATE["pieces"] if p["id"] == pid), None)
    if piece is None:
        return jsonify({"error": "Piece not found"}), 404
    base, cut_y, parts = split_piece_preview_raw(piece["vertices"], angle, cut_height)
    return jsonify(
        {
            "base_vertices": base,
            "angle_deg": angle,
            "cut_y_mm": cut_y,
            "parts": [{"vertices": p, "w_mm": bbox(p)[0], "h_mm": bbox(p)[1]} for p in parts],
        }
    )


@APP.post("/api/secondary/apply")
def api_secondary_apply():
    data = request.get_json(force=True)
    pid = data.get("piece_id")
    angle = float(data.get("angle_deg", 0))
    cut_height = float(data.get("cut_height_mm", 1500))
    idx = next((i for i, p in enumerate(STATE["pieces"]) if p["id"] == pid), None)
    if idx is None:
        return jsonify({"error": "Piece not found"}), 404
    piece = STATE["pieces"][idx]
    parts = split_piece_with_angle(piece["vertices"], angle, cut_height)
    if len(parts) < 2:
        return jsonify({"error": "Split failed"}), 400
    parent_display = piece.get("display_vertices", piece["vertices"])
    mapped_parts = map_slices_to_source(parent_display, parts)
    new_items = []
    for i, pv in enumerate(parts, start=1):
        w, h = bbox(pv)
        display_pv = mapped_parts[i - 1] if i - 1 < len(mapped_parts) else list(pv)
        new_items.append(
            {
                **piece,
                "id": str(uuid.uuid4()),
                "slice_index": i,
                "slice_total": len(parts),
                "vertices": pv,
                "display_vertices": display_pv,
                "w_mm": w,
                "h_mm": h,
                "area_mm2": float(Polygon(pv).area),
            }
        )
    STATE["pieces"].pop(idx)
    STATE["pieces"][idx:idx] = new_items
    return jsonify(build_state_payload())


def write_piece_dxf(vertices: list[tuple[float, float]], out_file: Path) -> None:
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    doc.header["$MEASUREMENT"] = 1
    doc.header["$LUNITS"] = 2
    msp = doc.modelspace()
    pts = list(vertices)
    if pts and pts[0] != pts[-1]:
        pts.append(pts[0])
    msp.add_lwpolyline(pts, dxfattribs={"closed": True})
    doc.saveas(out_file)


@APP.post("/api/export")
def api_export():
    clear_folder(EXPORT_DIR, "*.zip")
    piece_dir = EXPORT_DIR / "pieces"
    piece_dir.mkdir(parents=True, exist_ok=True)
    clear_folder(piece_dir, "*.dxf")

    for i, p in enumerate(STATE["pieces"], start=1):
        name = re.sub(r"[^\w\-\.]+", "_", p["source_name"], flags=re.UNICODE).strip("_")
        out = piece_dir / f"{name}_q{p['qty_index']}_s{i}.dxf"
        write_piece_dxf(p["vertices"], out)

    zip_path = EXPORT_DIR / "slices_export.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(piece_dir.glob("*.dxf")):
            zf.write(f, arcname=f.name)
    return send_file(zip_path, as_attachment=True, download_name="slices_export.zip")


UI_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>切片工具 __APP_VERSION__</title>
  <style>
    body { margin:0; background:#0b1220; color:#e5eefb; font-family:"Segoe UI","Microsoft YaHei",sans-serif; }
    .wrap { max-width:1680px; margin:0 auto; padding:12px; }
    .toolbar { display:grid; grid-template-columns:96px 1fr; gap:10px; background:#111827; border:1px solid #334155; padding:10px; border-radius:8px; align-items:start; }
    .logo-box { width:96px; height:96px; border:1px solid #334155; border-radius:8px; background:#020617; display:grid; place-items:center; overflow:hidden; }
    .logo-box img { width:100%; height:100%; object-fit:cover; }
    .logo-fallback { font-size:12px; color:#93a4be; }
    .toolbar-main { display:grid; gap:8px; }
    .toolbar-row { display:flex; gap:8px; flex-wrap:wrap; align-items:center; }
    .toolbar input { background:#0f172a; color:#e5eefb; border:1px solid #334155; border-radius:6px; padding:6px; }
    .btn { background:#0ea5e9; color:#fff; border:none; border-radius:6px; padding:7px 12px; cursor:pointer; }
    .btn.ghost { background:#334155; }
    .btn:disabled { opacity:.6; cursor:not-allowed; }
    .layers { display:grid; gap:10px; margin-top:10px; }
    .panel { background:#111827; border:1px solid #334155; border-radius:8px; padding:10px; }
    .source-grid, .piece-grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(240px,1fr)); gap:8px; }
    .card { border:1px solid #334155; border-radius:8px; padding:6px; background:#0b1325; }
    .thumb { width:100%; aspect-ratio:1 / 1; display:grid; place-items:center; background:#020617; border:1px solid #334155; border-radius:6px; overflow:hidden; }
    .thumb svg, .thumb img { width:100%; height:100%; object-fit:contain; }
    .meta { font-size:12px; color:#bfdbfe; line-height:1.35; }
    .card.sel { outline:2px solid #22d3ee; }
    .modal { position:fixed; inset:0; background:rgba(0,0,0,.45); display:none; align-items:flex-start; justify-content:center; padding:16px; box-sizing:border-box; overflow:auto; }
    .modal.show { display:flex; }
    .modal-box { width:min(1020px,95vw); max-height:calc(100vh - 32px); overflow:auto; background:#111827; border:1px solid #334155; border-radius:10px; padding:12px; }
    .row { display:flex; gap:8px; align-items:center; flex-wrap:wrap; margin-bottom:8px; }
    .hint { font-size:12px; color:#93a4be; }
    #cutPreview.thumb { aspect-ratio:auto; height:320px; }
    .loading-mask { position:fixed; inset:0; background:rgba(2,6,23,.68); display:none; align-items:center; justify-content:center; z-index:9999; }
    .loading-mask.show { display:flex; }
    .loading-box { display:flex; align-items:center; gap:12px; padding:14px 16px; background:#111827; border:1px solid #334155; border-radius:10px; }
    .spinner { width:22px; height:22px; border:3px solid #334155; border-top-color:#22d3ee; border-radius:50%; animation:spin 1s linear infinite; }
    @keyframes spin { from { transform:rotate(0deg);} to { transform:rotate(360deg);} }
  </style>
</head>
<body>
<div class="wrap">
  <div class="toolbar">
    <div class="logo-box">
      <img src="/api/logo" alt="arbore logo" onerror="this.style.display='none'; this.nextElementSibling.style.display='block';" />
      <span class="logo-fallback" style="display:none;">LOGO</span>
    </div>
    <div class="toolbar-main">
      <div class="toolbar-row">
        <span class="hint">版本: __APP_VERSION__</span>
        <span class="hint">启动: __APP_BOOT__</span>
        <input id="files" type="file" multiple accept=".dxf" />
        <button class="btn" id="btnLoad">加载</button>
        <button class="btn" id="btnSlice">开始切片</button>
        <button class="btn" id="btnExport">导出ZIP</button>
      </div>
      <div class="toolbar-row">
        <label>宽(mm)：<input id="plateL" type="number" value="13000" /></label>
        <label>高(mm)：<input id="plateW" type="number" value="1500" /></label>
        <label>基准高度(mm)：<input id="baseRef" type="number" value="1500" /></label>
        <label><input type="radio" name="baseMode" id="baseByW" checked /> 以高为基准</label>
        <label><input type="radio" name="baseMode" id="baseByL" /> 以宽为基准</label>
        <label>边距(mm)：<input id="margin" type="number" value="10" /></label>
        <label><input id="rotScan" type="checkbox" checked /> 智能切片</label>
      </div>
    </div>
  </div>

  <div class="layers">
    <div class="panel">
      <h3>原始图</h3>
      <div id="sources" class="source-grid"></div>
    </div>
    <div class="panel">
      <h3>切片结果</h3>
      <div id="pieces" class="piece-grid"></div>
    </div>
  </div>
</div>
<div id="loadingMask" class="loading-mask">
  <div class="loading-box">
    <span class="spinner"></span>
    <span id="loadingText">Processing...</span>
  </div>
</div>

<div id="modal" class="modal">
  <div class="modal-box">
    <div class="row">
      <button class="btn ghost" id="closeModal" title="关闭窗口">关闭</button>
      <button class="btn" id="rotL">-10°</button>
      <button class="btn" id="rotR">+10°</button>
      <span>高度(mm)</span><input id="cutHeight" type="number" value="1500" />
      <button class="btn" id="previewCut">刷新预览</button>
      <button class="btn" id="applyCut">确认切割</button>
      <button class="btn ghost" id="resetCut">还原</button>
      <button class="btn ghost" id="cancelCut">取消</button>
      <span class="hint" id="cutHint"></span>
    </div>
    <div class="thumb" id="cutPreview"></div>
  </div>
</div>

<script>
let state = {sources:[], pieces:[], config:{}};
let selectedPiece = null;
let modalPiece = null;
let modalAngle = 0;
let modalDefaultHeight = 1500;
let modalPreviewMode = false;

function setBusy(flag, text){
  const ids = ["btnLoad", "btnSlice", "btnExport"];
  ids.forEach(id=>{
    const el = document.getElementById(id);
    if(el) el.disabled = flag;
  });
  const mask = document.getElementById("loadingMask");
  const hint = document.getElementById("loadingText");
  if(hint && text) hint.textContent = text;
  if(mask) mask.classList.toggle("show", !!flag);
}

function closeModal(){
  modalPiece = null;
  modalPreviewMode = false;
  document.getElementById("modal").classList.remove("show");
}

function toViewPolys(polys, pad=10, vw=240, vh=240){
  const all = polys.flat();
  if(!all.length) return {view:[], scale:1};
  const xs=all.map(p=>p[0]), ys=all.map(p=>p[1]);
  const minX=Math.min(...xs), maxX=Math.max(...xs), minY=Math.min(...ys), maxY=Math.max(...ys);
  const w=Math.max(1,maxX-minX), h=Math.max(1,maxY-minY);
  const s=Math.min((vw-2*pad)/w, (vh-2*pad)/h);
  return {
    view: polys.map(poly=>poly.map(p=>[(p[0]-minX)*s+pad,(p[1]-minY)*s+pad])),
    scale:s
  };
}

function sourceSvg(source, selected){
  const base = source.display_vertices || source.vertices || [];
  const overlays = [];
  if(selected && selected.source_id===source.id) overlays.push(selected.display_vertices || selected.vertices || []);
  const mapped = toViewPolys([base, ...overlays]);
  const basePts = (mapped.view[0]||[]).map(p=>`${p[0].toFixed(2)},${p[1].toFixed(2)}`).join(" ");
  let over = "";
  if(mapped.view.length>1){
    const op = mapped.view[1].map(p=>`${p[0].toFixed(2)},${p[1].toFixed(2)}`).join(" ");
    over = `<polygon points="${op}" fill="#fde047" fill-opacity="0.42" stroke="#fde047" stroke-width="2.2"/>`;
  }
  return `<svg viewBox="0 0 240 240"><rect x="0" y="0" width="240" height="240" fill="#020617"/><polygon points="${basePts}" fill="#7c2d12" fill-opacity="0.26" stroke="#ef4444" stroke-width="1.1"/>${over}</svg>`;
}

function polySvg(vertices, color="#34d399"){
  if(!vertices || !vertices.length) return "<svg></svg>";
  const mapped = toViewPolys([vertices]);
  const pts = (mapped.view[0]||[]).map(p=>`${p[0].toFixed(2)},${p[1].toFixed(2)}`).join(" ");
  return `<svg viewBox="0 0 240 240"><rect x="0" y="0" width="240" height="240" fill="#020617"/><polygon points="${pts}" fill="${color}" fill-opacity="0.28" stroke="${color}" stroke-width="1.2"/></svg>`;
}

function render(){
  const sources = document.getElementById("sources");
  const pieces = document.getElementById("pieces");
  sources.innerHTML = state.sources.map(s=>`
    <article class="card ${selectedPiece && selectedPiece.source_id===s.id ? "sel":""}">
      <div class="thumb">${sourceSvg(s, selectedPiece)}</div>
      <div class="meta">${s.name}</div>
      <div class="meta">Qty: ${s.qty} | ${s.w_mm.toFixed(2)} x ${s.h_mm.toFixed(2)} | 角度 ${Number(s.cut_angle_deg||0).toFixed(0)}°</div>
    </article>`).join("");

  pieces.innerHTML = state.pieces.map(p=>`
    <article class="card ${selectedPiece && selectedPiece.id===p.id ? "sel":""}" data-id="${p.id}">
      <div class="thumb">${polySvg(p.vertices, "#34d399")}</div>
      <div class="meta">${p.source_name}</div>
      <div class="meta">#${p.qty_index}-${p.slice_index}/${p.slice_total} | ${p.w_mm.toFixed(1)} x ${p.h_mm.toFixed(1)}</div>
      <div class="meta">角度: ${p.cut_angle_deg.toFixed(0)}°</div>
      <button class="btn recut" data-id="${p.id}">再切一刀</button>
    </article>`).join("");

  document.querySelectorAll("#pieces .card").forEach(el=>{
    el.addEventListener("click", (e)=>{
      if(e.target.classList.contains("recut")) return;
      selectedPiece = state.pieces.find(x=>x.id===el.dataset.id) || null;
      render();
    });
  });
  document.querySelectorAll(".recut").forEach(b=>{
    b.addEventListener("click",(e)=>{
      e.stopPropagation();
      modalPiece = state.pieces.find(x=>x.id===b.dataset.id) || null;
      modalAngle = 0;
      modalDefaultHeight = Math.max(1, Math.round((modalPiece?.h_mm||1500)/2));
      document.getElementById("cutHeight").value = modalDefaultHeight;
      modalPreviewMode = false;
      document.getElementById("modal").classList.add("show");
      drawModalBase();
    });
  });
}

function rotate(vertices, deg){
  const a = deg*Math.PI/180.0, ca=Math.cos(a), sa=Math.sin(a);
  return vertices.map(v=>[v[0]*ca-v[1]*sa, v[0]*sa+v[1]*ca]);
}
function normalize(vertices){
  const xs=vertices.map(v=>v[0]), ys=vertices.map(v=>v[1]);
  const minX=Math.min(...xs), minY=Math.min(...ys);
  return vertices.map(v=>[v[0]-minX, v[1]-minY]);
}

function drawModalBase(){
  if(!modalPiece) return;
  const h = Number(document.getElementById("cutHeight").value || modalDefaultHeight);
  const rv = normalize(rotate(modalPiece.vertices, modalAngle));
  const mapped = toViewPolys([rv]);
  const poly = mapped.view[0] || [];
  const pts = poly.map(p=>`${p[0].toFixed(2)},${p[1].toFixed(2)}`).join(" ");
  const cutY = h * mapped.scale + 10;
  const y = Math.max(10, Math.min(230, cutY));
  document.getElementById("cutHint").textContent = `当前角度 ${modalAngle}°，切割高度 ${h.toFixed(1)}mm`;
  document.getElementById("cutPreview").innerHTML =
    `<svg viewBox="0 0 240 240">
      <rect x="0" y="0" width="240" height="240" fill="#020617"/>
      <polygon points="${pts}" fill="#a78bfa" fill-opacity="0.26" stroke="#a78bfa" stroke-width="1.2"/>
      <line x1="0" y1="${y.toFixed(2)}" x2="240" y2="${y.toFixed(2)}" stroke="#f59e0b" stroke-width="2" stroke-dasharray="6 4"/>
      <text x="10" y="${Math.max(18,y-6).toFixed(2)}" fill="#f59e0b" font-size="10">H=${h.toFixed(1)}mm, A=${modalAngle}°</text>
    </svg>`;
}

async function refreshPreview(){
  if(!modalPiece) return;
  const body = { piece_id: modalPiece.id, angle_deg: modalAngle, cut_height_mm: Number(document.getElementById("cutHeight").value || modalDefaultHeight) };
  const r = await fetch("/api/secondary/preview",{method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)});
  if(!r.ok){ alert("预览失败"); return; }
  const data = await r.json();
  const polys = [data.base_vertices || [], ...(data.parts || []).map(p=>p.vertices || [])];
  const mapped = toViewPolys(polys);
  const basePts = (mapped.view[0]||[]).map(p=>`${p[0].toFixed(2)},${p[1].toFixed(2)}`).join(" ");
  const p1 = (mapped.view[1]||[]).map(p=>`${p[0].toFixed(2)},${p[1].toFixed(2)}`).join(" ");
  const p2 = (mapped.view[2]||[]).map(p=>`${p[0].toFixed(2)},${p[1].toFixed(2)}`).join(" ");
  document.getElementById("cutHint").textContent = `预览角度 ${modalAngle}°，切割高度 ${Number(document.getElementById("cutHeight").value||0).toFixed(1)}mm`;
  document.getElementById("cutPreview").innerHTML =
    `<svg viewBox="0 0 240 240">
      <rect x="0" y="0" width="240" height="240" fill="#020617"/>
      <polygon points="${basePts}" fill="#334155" fill-opacity="0.25" stroke="#64748b" stroke-width="1"/>
      <polygon points="${p1}" fill="#f59e0b" fill-opacity="0.35" stroke="#f59e0b" stroke-width="1.4"/>
      <polygon points="${p2}" fill="#22d3ee" fill-opacity="0.35" stroke="#22d3ee" stroke-width="1.4"/>
    </svg>`;
  modalPreviewMode = true;
}

async function applySecondary(){
  if(!modalPiece) return;
  const body = { piece_id: modalPiece.id, angle_deg: modalAngle, cut_height_mm: Number(document.getElementById("cutHeight").value || modalDefaultHeight) };
  const r = await fetch("/api/secondary/apply",{method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)});
  if(!r.ok){ alert("二次切片失败"); return; }
  state = await r.json();
  closeModal();
  render();
}

async function loadState(){
  const r = await fetch("/api/state");
  state = await r.json();
  render();
}

function buildImportFormData(){
  const files = document.getElementById("files").files;
  if(!files.length) return null;
  const fd = new FormData();
  for(const f of files) fd.append("files", f);
  fd.append("plate_length_mm", document.getElementById("plateL").value);
  fd.append("plate_width_mm", document.getElementById("plateW").value);
  const bw = document.getElementById("baseByW").checked;
  const baseRef = bw ? Number(document.getElementById("plateW").value || 1500) : Number(document.getElementById("plateL").value || 13000);
  document.getElementById("baseRef").value = String(baseRef);
  fd.append("base_ref_mm", String(baseRef));
  fd.append("margin_mm", document.getElementById("margin").value);
  fd.append("rotate_scan", document.getElementById("rotScan").checked ? "1":"0");
  return fd;
}

async function loadSources(){
  const fd = buildImportFormData();
  if(!fd){ alert("请先选择DXF文件"); return; }
  setBusy(true, "Loading source contours...");
  try{
    const r = await fetch("/api/load-sources",{method:"POST", body:fd});
    if(!r.ok){ alert("加载失败"); return; }
    state = await r.json();
    selectedPiece = null;
    render();
  } finally {
    setBusy(false, "");
  }
}

async function startSlice(){
  const fd = buildImportFormData();
  if(!fd){ alert("请先选择DXF文件"); return; }
  setBusy(true, "Slicing in progress...");
  try{
    const r = await fetch("/api/import",{method:"POST", body:fd});
    if(!r.ok){ alert("切片失败"); return; }
    state = await r.json();
    selectedPiece = null;
    render();
  } finally {
    setBusy(false, "");
  }
}

async function exportZip(){
  const r = await fetch("/api/export",{method:"POST"});
  if(!r.ok){ alert("导出失败"); return; }
  const blob = await r.blob();
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "slices_export.zip";
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(a.href);
}

document.getElementById("btnLoad").addEventListener("click", loadSources);
document.getElementById("btnSlice").addEventListener("click", startSlice);
document.getElementById("btnExport").addEventListener("click", exportZip);
document.getElementById("rotL").addEventListener("click", ()=>{ modalAngle -= 10; drawModalBase(); });
document.getElementById("rotR").addEventListener("click", ()=>{ modalAngle += 10; drawModalBase(); });
document.getElementById("previewCut").addEventListener("click", refreshPreview);
document.getElementById("applyCut").addEventListener("click", applySecondary);
document.getElementById("resetCut").addEventListener("click", ()=>{
  if(!modalPiece) return;
  modalAngle = 0;
  document.getElementById("cutHeight").value = modalDefaultHeight;
  modalPreviewMode = false;
  drawModalBase();
});
document.getElementById("cancelCut").addEventListener("click", closeModal);
document.getElementById("closeModal").addEventListener("click", closeModal);
document.getElementById("modal").addEventListener("click", (e)=>{
  if(e.target.id === "modal") closeModal();
});
document.addEventListener("keydown", (e)=>{
  if(e.key === "Escape" && document.getElementById("modal").classList.contains("show")) closeModal();
});

loadState();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    print(f"Slice tool server {APP_VERSION} boot={APP_BOOT} running at http://127.0.0.1:7060")
    APP.run(host="127.0.0.1", port=7060, debug=False)
