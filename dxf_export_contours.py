# -*- coding: utf-8 -*-
"""Build contour JSON + SVG for every DXF under 用户数据 -> 用户数据/contour_out/."""

from __future__ import annotations

import html
import json
import re
from pathlib import Path

from dxf_contour import export_pair


def parse_qty_from_name(name: str) -> int:
    # e.g. "... 2个.dxf", "... 1个1.dxf"
    hits = re.findall(r"(\d+)\s*个", name)
    if not hits:
        return 1
    try:
        q = int(hits[-1])
    except ValueError:
        return 1
    return q if q > 0 else 1


def build_dimension_lines(json_path: Path) -> list[str]:
    data = json.loads(json_path.read_text(encoding="utf-8"))
    qty = parse_qty_from_name(data.get("source", json_path.name))
    loops = data.get("loops") or []
    if not loops:
        return [f"Qty: {qty}", "No loop detected"]

    idx = data.get("primary_loop_index")
    if not isinstance(idx, int) or idx < 0 or idx >= len(loops):
        idx = 0
    loop = loops[idx]
    segs = loop.get("segments") or []
    if len(segs) == 1 and segs[0].get("type") == "CIRCLE":
        r = float(segs[0].get("radius", 0.0))
        d = 2.0 * r
        area = float(loop.get("area_mm2", 0.0))
        total_area = area * qty
        return [
            f"Qty: {qty}",
            f"Primary loop: circle",
            f"Diameter: {d:.2f} mm",
            f"Radius: {r:.2f} mm",
            f"Area: {area:.2f} mm²",
            f"Total area: {total_area:.2f} mm²",
        ]

    pts = loop.get("vertices_flat") or []
    if not pts:
        return ["Primary loop has no vertices"]
    xs = [float(p[0]) for p in pts]
    ys = [float(p[1]) for p in pts]
    width = max(xs) - min(xs)
    height = max(ys) - min(ys)
    area = float(loop.get("area_mm2", 0.0))
    total_area = area * qty
    return [
        f"Qty: {qty}",
        "Primary loop: contour",
        f"BBox size: {width:.2f} x {height:.2f} mm",
        f"Area: {area:.2f} mm²",
        f"Total area: {total_area:.2f} mm²",
        f"Vertices: {len(pts)}",
    ]


def write_preview_page(out_dir: Path, pairs: list[tuple[str, str, list[str]]]) -> Path:
    cards: list[str] = []
    for json_name, svg_name, dim_lines in pairs:
        title = svg_name.replace(".contour.svg", "")
        dim_html = "".join(f"<li>{html.escape(line)}</li>" for line in dim_lines)
        cards.append(
            f"""
      <article class="card">
        <h2 title="{html.escape(title)}">{html.escape(title)}</h2>
        <div class="preview">
          <img src="./{html.escape(svg_name)}" alt="{html.escape(title)}" />
        </div>
        <ul class="dims">
          {dim_html}
        </ul>
        <div class="links">
          <a href="./{html.escape(svg_name)}" target="_blank" rel="noopener noreferrer">Open SVG</a>
          <a href="./{html.escape(json_name)}" target="_blank" rel="noopener noreferrer">Open JSON</a>
        </div>
      </article>
"""
        )

    html_text = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>DXF Contour Preview</title>
  <style>
    :root {{
      color-scheme: dark;
      --bg: #0f172a;
      --panel: #111827;
      --line: #374151;
      --text: #e5e7eb;
      --muted: #9ca3af;
      --accent: #22c55e;
    }}
    body {{
      margin: 0;
      font-family: "Segoe UI", "Microsoft YaHei", sans-serif;
      color: var(--text);
      background: radial-gradient(circle at top left, #1f2937, var(--bg));
    }}
    .wrap {{
      max-width: 1400px;
      margin: 0 auto;
      padding: 20px;
    }}
    h1 {{
      margin: 0 0 8px;
      font-size: 24px;
      font-weight: 700;
    }}
    .hint {{
      margin: 0 0 18px;
      color: var(--muted);
      font-size: 14px;
    }}
    .grid {{
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(440px, 1fr));
      gap: 14px;
    }}
    .card {{
      background: linear-gradient(160deg, #111827, #0b1220);
      border: 1px solid var(--line);
      border-radius: 10px;
      padding: 12px;
    }}
    .card h2 {{
      margin: 0 0 10px;
      font-size: 14px;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      color: #d1d5db;
    }}
    .preview {{
      height: 340px;
      background: #000;
      border: 1px solid var(--line);
      border-radius: 8px;
      overflow: hidden;
      display: grid;
      place-items: center;
    }}
    .preview img {{
      width: 100%;
      height: 100%;
      object-fit: contain;
      background: #000;
    }}
    .links {{
      margin-top: 10px;
      display: flex;
      gap: 12px;
    }}
    .dims {{
      margin: 10px 0 0;
      padding: 8px 10px;
      list-style: none;
      border: 1px dashed #3f4a5c;
      border-radius: 8px;
      background: rgba(17, 24, 39, 0.35);
    }}
    .dims li {{
      font-size: 12px;
      color: #c9d2df;
      line-height: 1.5;
    }}
    .links a {{
      color: var(--accent);
      text-decoration: none;
      font-size: 13px;
    }}
    .links a:hover {{
      text-decoration: underline;
    }}
  </style>
</head>
<body>
  <main class="wrap">
    <h1>DXF Contour Preview</h1>
    <p class="hint">Generated from contour_out. Click Open SVG / Open JSON for details.</p>
    <section class="grid">
      {"".join(cards)}
    </section>
  </main>
</body>
</html>
"""
    preview_path = out_dir / "preview.html"
    preview_path.write_text(html_text, encoding="utf-8")
    return preview_path


def main() -> int:
    root = Path(__file__).resolve().parent
    src = root / "用户数据"
    out = src / "contour_out"
    if not src.is_dir():
        print("Folder not found:", src)
        return 1
    files = sorted(src.glob("*.dxf"))
    if not files:
        print("No DXF in", src)
        return 1
    outputs: list[tuple[str, str, list[str]]] = []
    for f in files:
        if f.parent.name == "contour_out":
            continue
        jp, sp = export_pair(f, out, tol=1.0)
        dims = build_dimension_lines(jp)
        outputs.append((jp.name, sp.name, dims))
        print("OK", f.name)
        print(" ", jp.name)
        print(" ", sp.name)
    preview = write_preview_page(out, outputs)
    print("Preview page:", preview)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
