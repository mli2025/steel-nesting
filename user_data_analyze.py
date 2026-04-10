# -*- coding: utf-8 -*-
"""Scan 用户数据 DXF: entities, blocks, arcs/circles/polylines for nesting prep."""

from __future__ import annotations

from pathlib import Path

import ezdxf
from ezdxf import bbox

from dxf_reader import read_document, summarize_modelspace


def _fmt_pt(p) -> str:
    return f"({p.x:.4f}, {p.y:.4f}, {p.z:.4f})"


def count_in_layout(doc: ezdxf.Drawing, layout_name: str) -> dict[str, int]:
    layout = doc.layout(layout_name)
    counts: dict[str, int] = {}
    for e in layout:
        t = e.dxftype()
        counts[t] = counts.get(t, 0) + 1
    return counts


def block_entity_counts(doc: ezdxf.Drawing) -> list[tuple[str, dict[str, int]]]:
    out: list[tuple[str, dict[str, int]]] = []
    for block in doc.blocks:
        if block.name.startswith("*"):
            continue
        c: dict[str, int] = {}
        for e in block:
            t = e.dxftype()
            c[t] = c.get(t, 0) + 1
        if c:
            out.append((block.name, c))
    return sorted(out, key=lambda x: x[0].lower())


def extents_for_entities(entities) -> tuple[float, float, float, float] | None:
    try:
        b = bbox.extents(entities)
    except Exception:
        return None
    if b.has_data:
        return (b.extmin.x, b.extmin.y, b.extmax.x, b.extmax.y)
    return None


def analyze_file(path: Path) -> None:
    print("=" * 72)
    print("File:", path.name)
    doc = read_document(path)
    info = summarize_modelspace(doc, max_entities=10000)
    print("DXF:", info["dxf_version"], "| Units:", info["insunits_label"])
    print("Modelspace counts:", dict(sorted(info["modelspace_entity_counts"].items())))

    msp = doc.modelspace()
    msp_ext = extents_for_entities(msp)
    if msp_ext:
        w = msp_ext[2] - msp_ext[0]
        h = msp_ext[3] - msp_ext[1]
        print(
            "Modelspace AABB (drawing units):",
            f"min=({msp_ext[0]:.3f},{msp_ext[1]:.3f}) max=({msp_ext[2]:.3f},{msp_ext[3]:.3f})",
            f"size={w:.3f} x {h:.3f}",
        )

    inserts = [e for e in msp if e.dxftype() == "INSERT"]
    if inserts:
        print(f"INSERT count: {len(inserts)}")
        for ins in inserts[:12]:
            name = ins.dxf.name
            ip = ins.dxf.insert
            print(f"  BLOCK {name} at {_fmt_pt(ip)} scale=({ins.dxf.xscale}, {ins.dxf.yscale}, {ins.dxf.zscale})")

    bc = block_entity_counts(doc)
    if bc:
        print("Named blocks (non-empty):")
        for name, c in bc[:30]:
            print(f"  [{name}]: {c}")
        if len(bc) > 30:
            print(f"  ... +{len(bc) - 30} more blocks")

    arcs = [e for e in msp if e.dxftype() == "ARC"]
    circles = [e for e in msp if e.dxftype() == "CIRCLE"]
    lwps = [e for e in msp if e.dxftype() == "LWPOLYLINE"]

    def report_arc(a, prefix: str = "") -> None:
        c = a.dxf.center
        r = a.dxf.radius
        # ezdxf exposes DXF arc angles in degrees
        sa = float(a.dxf.start_angle)
        ea = float(a.dxf.end_angle)
        print(f"{prefix}ARC center={_fmt_pt(c)} r={r:.4f} start={sa:.2f} end={ea:.2f} deg")

    if arcs:
        print(f"ARC in modelspace ({len(arcs)}):")
        for a in arcs[:20]:
            report_arc(a, "  ")
        if len(arcs) > 20:
            print(f"  ... +{len(arcs) - 20} more")

    if circles:
        print(f"CIRCLE in modelspace ({len(circles)}):")
        for c in circles[:20]:
            cc = c.dxf.center
            print(f"  r={c.dxf.radius:.4f} center={_fmt_pt(cc)}")
        if len(circles) > 20:
            print(f"  ... +{len(circles) - 20} more")

    if lwps:
        print(f"LWPOLYLINE in modelspace ({len(lwps)}):")
        for p in lwps[:15]:
            pts = list(p.get_points("xy"))
            bulges = [pt[4] for pt in p.lwpoints] if hasattr(p, "lwpoints") else []
            has_bulge = any(abs(b) > 1e-12 for b in bulges) if bulges else False
            closed = p.closed
            print(f"  vertices={len(pts)} closed={closed} has_bulge={has_bulge}")
        if len(lwps) > 15:
            print(f"  ... +{len(lwps) - 15} more")

    pspace = count_in_layout(doc, "Layout1") if "Layout1" in doc.layout_names() else {}
    if pspace:
        print("Paper Layout1 entity counts:", pspace)


def main() -> int:
    root = Path(__file__).resolve().parent / "用户数据"
    if not root.is_dir():
        print("Folder not found:", root)
        return 1
    files = sorted(root.glob("*.dxf"))
    if not files:
        print("No DXF in", root)
        return 1
    for f in files:
        try:
            analyze_file(f)
        except ezdxf.DXFStructureError as e:
            print("DXFStructureError", f.name, e)
        except Exception as e:
            print("Error", f.name, e)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
