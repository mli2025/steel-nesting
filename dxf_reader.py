# -*- coding: utf-8 -*-
"""Minimal DXF read helpers. Extend for sector / arc analysis when CAD files arrive."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import ezdxf


def read_document(path: str | Path) -> ezdxf.Drawing:
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(str(p))
    return ezdxf.readfile(p)


def insunits_name(code: int) -> str:
    names = {
        0: "Unitless",
        1: "Inches",
        2: "Feet",
        4: "Millimeters",
        5: "Centimeters",
        6: "Meters",
    }
    return names.get(code, f"INSUNITS={code}")


def summarize_modelspace(doc: ezdxf.Drawing, max_entities: int = 500) -> dict[str, Any]:
    msp = doc.modelspace()
    counts: dict[str, int] = {}
    for i, e in enumerate(msp):
        if i >= max_entities:
            counts["_truncated_after"] = max_entities
            break
        name = e.dxftype()
        counts[name] = counts.get(name, 0) + 1

    header = doc.header
    insunits = header.get("$INSUNITS", 4)

    layers = sorted(layer.dxf.name for layer in doc.layers)

    return {
        "dxf_version": doc.dxfversion,
        "insunits": insunits,
        "insunits_label": insunits_name(int(insunits)),
        "layer_count": len(layers),
        "layers": layers[:80],
        "layers_truncated": len(layers) > 80,
        "modelspace_entity_counts": counts,
    }


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("Usage: dxf_reader.py <path.dxf>")
        return 2
    path = argv[1]
    try:
        doc = read_document(path)
    except ezdxf.DXFStructureError as e:
        print("DXFStructureError:", e)
        return 1
    except Exception as e:
        print("Error:", e)
        return 1

    info = summarize_modelspace(doc)
    print("DXF version:", info["dxf_version"])
    print("Units:", info["insunits_label"])
    print("Layers:", info["layer_count"])
    if info["layers"]:
        shown = ", ".join(info["layers"][:20])
        print("Layer sample:", shown + (" ..." if info["layers_truncated"] else ""))
    print("Modelspace entity types (first pass):")
    for k, v in sorted(info["modelspace_entity_counts"].items()):
        if k.startswith("_"):
            continue
        print(f"  {k}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
