"""Flat ``.epro3`` archive support.

Newer EasyEDA Pro / JLCEDA Pro clients export a *flat* archive instead of the
legacy ``project2.json`` + ``.epru`` record stream:

* ``project.json`` – project tree (``boards`` / ``schematics`` / ``pcbs``) plus
  the ``devices`` / ``symbols`` / ``footprints`` library;
* one JSON-lines record stream per document – ``*.esch`` (schematic sheets),
  ``*.epcb`` (boards), ``*.esym`` (symbols), ``*.efoo`` (footprints);
* sheet files are named ``<sheet id>.esch``, **not** by uuid, so two schematics
  in one project collide and pages can silently disappear from the archive.

Every record is a JSON array whose first element is the record type, e.g.::

    ["COMPONENT", "e6", "MAX17048G+T10.1", 465, 590, 0, 0, {}, 0]
    ["ATTR", "e0", "e6", "Device", "928ad051f8708058", 0, 0, null, null, 0, "st1", 0]
    ["WIRE", "w1", [[515, 610, 515, 610]], "st22", 0]
    ["PIN", "e4", 1, null, -20, 0, 10, 0, null, 0, 0]      # inside a .esym

This module turns that into the same shapes the rest of the skill uses
(``documents.json`` entries, ``schematic_pages/<uuid>.json`` payloads and a
per-board netlist) and reports every page it could not resolve.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any, Optional

from .util import ReviewError, read_json

# Wire/pin coordinates are stored in 0.01 inch-ish grid units; two points closer
# than this are the same electrical node.
EPS = 0.51


def read_jsonl(path: str | os.PathLike[str]) -> list[list]:
    """Read a JSON-lines record stream (``*.esch`` / ``*.esym`` / ``*.epcb``)."""
    records: list[list] = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, list) and obj:
                records.append(obj)
    return records


# --------------------------------------------------------------------- symbols
def load_symbol(path: str | os.PathLike[str]) -> dict[str, tuple[float, float, str]]:
    """``{pin number: (local x, local y, pin name)}`` for one ``.esym``."""
    pins: dict[str, tuple[float, float]] = {}
    number: dict[str, str] = {}
    name: dict[str, str] = {}
    for rec in read_jsonl(path):
        kind = rec[0]
        if kind == "PIN" and len(rec) > 5:
            pins[str(rec[1])] = (float(rec[4]), float(rec[5]))
        elif kind == "ATTR" and len(rec) > 4 and str(rec[2]) in pins:
            if rec[3] == "NUMBER":
                number[str(rec[2])] = str(rec[4])
            elif rec[3] == "NAME":
                name[str(rec[2])] = str(rec[4])
    return {number.get(k, k): (v[0], v[1], name.get(k, "")) for k, v in pins.items()}


# ------------------------------------------------------------------ schematic
def parse_sheet(path: str | os.PathLike[str], archive_dir: str | os.PathLike[str]) -> dict:
    """Components, texts and the pin→net map of one schematic sheet."""
    archive = Path(archive_dir)
    comps: dict[str, dict] = {}
    attrs: dict[str, dict[str, str]] = {}
    wire_net: dict[str, str] = {}
    wires: list[tuple[str, list]] = []
    texts: list[dict] = []

    for rec in read_jsonl(path):
        kind = rec[0]
        if kind == "COMPONENT" and len(rec) > 6:
            comps[str(rec[1])] = {
                "part": str(rec[2] or ""),
                "x": float(rec[3] or 0),
                "y": float(rec[4] or 0),
                "rotation": float(rec[5] or 0),
                "mirror": int(rec[6] or 0),
            }
        elif kind == "ATTR" and len(rec) > 4 and isinstance(rec[2], str):
            parent, key, value = str(rec[2]), str(rec[3]), rec[4]
            if parent.startswith("w"):
                if key == "NET":
                    wire_net[parent] = str(value)
            elif parent in comps:
                attrs.setdefault(parent, {})[key] = "" if value is None else str(value)
        elif kind == "WIRE" and len(rec) > 2:
            wires.append((str(rec[1]), rec[2] or []))
        elif kind == "TEXT" and len(rec) > 5:
            texts.append({"text": str(rec[5]), "x": rec[2], "y": rec[3]})

    # --- union-find over wire geometry -------------------------------------
    parent: dict[tuple, tuple] = {}

    def find(node):
        parent.setdefault(node, node)
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    def key(x, y):
        return (round(float(x), 1), round(float(y), 1))

    segments: list[tuple[tuple, tuple]] = []
    for _wid, segs in wires:
        for seg in segs:
            pts = [key(seg[i], seg[i + 1]) for i in range(0, len(seg) - 1, 2)]
            for i in range(len(pts) - 1):
                union(pts[i], pts[i + 1])
                segments.append((pts[i], pts[i + 1]))

    def on_segment(pt, a, b) -> bool:
        (px, py), (x1, y1), (x2, y2) = pt, a, b
        if abs(x1 - x2) < EPS and abs(px - x1) < EPS:
            return min(y1, y2) - EPS <= py <= max(y1, y2) + EPS
        if abs(y1 - y2) < EPS and abs(py - y1) < EPS:
            return min(x1, x2) - EPS <= px <= max(x1, x2) + EPS
        return False

    # T-junctions: a vertex that lands on another wire's segment.
    vertices = {pt for seg in segments for pt in seg}
    for vertex in vertices:
        for a, b in segments:
            if on_segment(vertex, a, b):
                union(vertex, a)
                union(vertex, b)

    def touch(pt):
        for a, b in segments:
            if on_segment(pt, a, b):
                union(pt, a)
                union(pt, b)
        return find(pt)

    # --- pins and net labels ----------------------------------------------
    sym_cache: dict[str, dict] = {}
    pins: list[dict] = []
    labels: list[tuple[str, tuple]] = []
    for cid, comp in comps.items():
        attr = attrs.get(cid, {})
        designator = attr.get("Designator") or ""
        symbol_id = attr.get("Symbol") or ""
        if symbol_id and symbol_id not in sym_cache:
            sym_path = archive / f"{symbol_id}.esym"
            sym_cache[symbol_id] = load_symbol(sym_path) if sym_path.exists() else {}
        symbol = sym_cache.get(symbol_id) or {}
        if not symbol:
            continue
        rot = math.radians(comp["rotation"])
        cos_r, sin_r = math.cos(rot), math.sin(rot)
        net_label = attr.get("Global Net Name") or attr.get("Name") or ""
        is_label = (not designator) and bool(net_label) and not net_label.startswith("={")
        for pin_no, (lx, ly, pin_name) in symbol.items():
            rx = lx * cos_r - ly * sin_r
            ry = lx * sin_r + ly * cos_r
            if comp["mirror"]:
                rx = -rx  # mirrored after rotation (verified against the PCB netlist)
            node = touch(key(comp["x"] + rx, comp["y"] + ry))
            if is_label:
                labels.append((net_label, node))
            elif designator:
                pins.append({
                    "designator": designator,
                    "pin": pin_no,
                    "name": pin_name,
                    "value": attr.get("Value", ""),
                    "node": node,
                })

    groups: dict[tuple, dict] = {}
    for pin in pins:
        groups.setdefault(find(pin["node"]), {"pins": [], "nets": set()})["pins"].append(pin)
    for wid, segs in wires:
        net = wire_net.get(wid)
        if net and segs:
            groups.setdefault(find(key(segs[0][0], segs[0][1])), {"pins": [], "nets": set()})["nets"].add(net)
    for net_label, node in labels:
        groups.setdefault(find(node), {"pins": [], "nets": set()})["nets"].add(net_label)

    pin_map: dict[str, dict] = {}
    nets: dict[str, list[str]] = {}
    unnamed: list[list[str]] = []
    for group in groups.values():
        if not group["pins"]:
            continue
        names = sorted(group["nets"])
        net = ",".join(names) if names else None
        members = []
        for pin in group["pins"]:
            ref = f"{pin['designator']}.{pin['pin']}"
            pin_map[ref] = {"name": pin["name"], "net": net, "value": pin["value"]}
            members.append(ref)
        if net:
            nets.setdefault(net, []).extend(sorted(members))
        else:
            unnamed.append(sorted(members))

    components = []
    for cid, comp in comps.items():
        attr = attrs.get(cid, {})
        if not attr.get("Designator"):
            continue
        components.append({
            "id": cid,
            "designator": attr.get("Designator", ""),
            "value": attr.get("Value", ""),
            "device": attr.get("Device", ""),
            "symbol": attr.get("Symbol", ""),
            "footprint": attr.get("Footprint", ""),
            "manufacturer": attr.get("Manufacturer", ""),
            "supplier": attr.get("Supplier Part", ""),
            "datasheet": attr.get("Datasheet", ""),
            "x": comp["x"],
            "y": comp["y"],
            "rotation": comp["rotation"],
            "mirror": comp["mirror"],
            "properties": attr,
        })

    return {
        "components": components,
        "texts": texts,
        "pins": pin_map,
        "nets": {k: sorted(v) for k, v in sorted(nets.items())},
        "unnamed_groups": unnamed,
        "wires": len(wires),
    }


# ------------------------------------------------------------------------ PCB
def parse_pcb(path: str | os.PathLike[str]) -> dict:
    """Designators, pad→net map, vias, tracks, pours and stackup of one ``.epcb``.

    The file is JSON Lines and every record is ``["KIND", ...]``.  Coordinates
    and sizes are in mil.  ``LINE`` is a track segment (field 4 is the layer
    id), ``FILL``/``POUR`` are copper pours, ``LAYER``/``LAYER_PHYS`` describe
    the stackup.  ``TRACK`` is accepted as an alias for older exports.
    """
    cid_to_des: dict[str, str] = {}
    pads: dict[str, dict[str, str]] = {}
    vias: list[dict] = []
    tracks: list[dict] = []
    fills: list[dict] = []
    layers: dict[str, str] = {}
    stackup: list[dict] = []
    for rec in read_jsonl(path):
        kind = rec[0]
        if kind == "ATTR" and len(rec) > 8 and rec[7] == "Designator":
            cid_to_des[str(rec[3])] = str(rec[8])
        elif kind == "PAD_NET" and len(rec) > 3:
            pads.setdefault(str(rec[1]), {})[str(rec[2])] = str(rec[3])
        elif kind == "VIA" and len(rec) > 8:
            vias.append({
                "id": str(rec[1]), "net": str(rec[3]), "x": rec[5], "y": rec[6],
                "hole": rec[7], "diameter": rec[8],
            })
        elif kind in ("LINE", "TRACK") and len(rec) > 9:
            x1, y1, x2, y2 = rec[5], rec[6], rec[7], rec[8]
            tracks.append({
                "id": str(rec[1]), "net": str(rec[3]), "layer": rec[4],
                "x1": x1, "y1": y1, "x2": x2, "y2": y2, "width": rec[9],
                "length": math.hypot(x2 - x1, y2 - y1),
            })
        elif kind in ("FILL", "POUR") and len(rec) > 4:
            fills.append({"kind": kind, "id": str(rec[1]), "net": str(rec[3]), "layer": rec[4]})
        elif kind == "LAYER" and len(rec) > 3:
            layers[str(rec[1])] = str(rec[3]) or str(rec[2])
        elif kind == "LAYER_PHYS" and len(rec) > 3 and rec[2]:
            stackup.append({
                "layer": str(rec[1]), "material": str(rec[2]), "thickness": rec[3],
                "er": rec[4] if len(rec) > 4 else None,
            })

    pin_map: dict[str, str] = {}
    nets: dict[str, list[str]] = {}
    for cid, pin_nets in pads.items():
        designator = cid_to_des.get(cid)
        if not designator:
            continue
        for pin_no, net in pin_nets.items():
            ref = f"{designator}.{pin_no}"
            pin_map[ref] = net
            nets.setdefault(net, []).append(ref)
    return {
        "designators": sorted(set(cid_to_des.values())),
        "pins": pin_map,
        "nets": {k: sorted(v) for k, v in sorted(nets.items())},
        "vias": vias,
        "tracks": len(tracks),
        "track_length_mil": round(sum(t["length"] for t in tracks), 1),
        "track_segments": tracks,
        "fills": fills,
        "layers": layers,
        "stackup": stackup,
    }


# ------------------------------------------------------------------- project
def load_project(archive_dir: str | os.PathLike[str]) -> dict:
    data = read_json(Path(archive_dir) / "project.json", default={}) or {}
    if not isinstance(data, dict):
        raise ReviewError(f"project.json 不是对象：{archive_dir}")
    return data


def _sheet_files(archive: Path) -> dict[str, Path]:
    out: dict[str, Path] = {}
    for path in sorted(archive.glob("*.esch")):
        out[path.stem] = path
    return out


def resolve_sheets(archive_dir: str | os.PathLike[str], project: dict) -> tuple[list[dict], list[str]]:
    """Map every sheet in the project tree onto an archive file.

    Sheet files are named ``<sheet id>.esch``, so two schematics in one project
    collide.  Files are therefore assigned to a board by comparing the sheet's
    designators with that board's PCB designators, then matched to the sheet
    with the same id; anything left over is reported as unresolved.
    """
    archive = Path(archive_dir)
    warnings: list[str] = []
    files = _sheet_files(archive)
    pcb_designators: dict[str, set[str]] = {}
    for board, info in (project.get("boards") or {}).items():
        pcb_uuid = (info or {}).get("pcb")
        pcb_path = archive / f"{pcb_uuid}.epcb" if pcb_uuid else None
        if pcb_path and pcb_path.exists():
            pcb_designators[board] = set(parse_pcb(pcb_path)["designators"])
        else:
            pcb_designators[board] = set()
            warnings.append(f"板 {board} 的 PCB 文件缺失：{pcb_uuid}")

    # Which board does each sheet file belong to?
    file_board: dict[str, Optional[str]] = {}
    file_designators: dict[str, set[str]] = {}
    for stem, path in files.items():
        sheet = parse_sheet(path, archive)
        designators = {c["designator"] for c in sheet["components"]}
        file_designators[stem] = designators
        best, best_overlap = None, 0
        for board, pcb_set in pcb_designators.items():
            overlap = len(designators & pcb_set)
            if overlap > best_overlap:
                best, best_overlap = board, overlap
        file_board[stem] = best
        if best is None:
            warnings.append(f"原理图文件 {path.name} 的位号与任何 PCB 都不匹配，无法确定所属板")

    resolved: list[dict] = []
    used: set[str] = set()
    for board, info in (project.get("boards") or {}).items():
        sch_uuid = (info or {}).get("schematic")
        sch = (project.get("schematics") or {}).get(sch_uuid) or {}
        for sheet in sch.get("sheets") or []:
            sheet_id = str(sheet.get("id"))
            uuid = str(sheet.get("uuid"))
            entry = {
                "board": board,
                "schematic": sch_uuid,
                "uuid": uuid,
                "name": sheet.get("name") or sheet.get("display_title") or "",
                "id": sheet_id,
                "file": None,
                "path": None,
                "records": 0,
            }
            candidate = files.get(sheet_id)
            if candidate is not None and file_board.get(sheet_id) == board and sheet_id not in used:
                sheet_data = parse_sheet(candidate, archive)
                entry["file"] = candidate.name
                entry["path"] = str(candidate)
                entry["records"] = len(read_jsonl(candidate))
                entry["components"] = len(sheet_data["components"])
                entry["pins"] = len(sheet_data["pins"])
                used.add(sheet_id)
            else:
                if candidate is not None and file_board.get(sheet_id) != board:
                    warnings.append(
                        f"板 {board} 的 {entry['name']}（id={sheet_id}）与另一块板的文件 {candidate.name} 重名，"
                        "归档里该页内容已被覆盖，无法还原"
                    )
                else:
                    warnings.append(f"板 {board} 的 {entry['name']}（id={sheet_id}）在归档里没有对应文件")
            resolved.append(entry)

    for stem, path in files.items():
        if stem not in used:
            warnings.append(f"原理图文件 {path.name} 未被任何图页认领（位号 {len(file_designators.get(stem, ()))} 个）")
    return resolved, warnings


def to_netlist(board: dict, devices: dict) -> dict:
    """JLCEDA-compatible netlist (``{components: {uid: {props, pinInfoMap}}}``).

    ``analyze.py`` consumes exactly this shape, so a flat archive can be
    reviewed without the editor ever answering ``getNetlist``.
    """
    components: dict[str, dict] = {}
    for comp in board.get("components") or []:
        attrs = dict(comp.get("properties") or {})
        device = devices.get(attrs.get("Device") or "") or {}
        lib = device.get("attributes") or {}
        props = {
            "Designator": comp.get("designator", ""),
            "Value": comp.get("value") or attrs.get("Value", ""),
            "DeviceName": attrs.get("Name") or device.get("title") or comp.get("part", ""),
            "Manufacturer Part": lib.get("Manufacturer Part") or attrs.get("Manufacturer Part", ""),
            "Manufacturer": lib.get("Manufacturer") or attrs.get("Manufacturer", ""),
            "Supplier Part": lib.get("Supplier Part") or attrs.get("Supplier Part", ""),
            "FootprintName": lib.get("Footprint") or attrs.get("Footprint", ""),
            "Supplier Footprint": lib.get("Supplier Footprint", ""),
            "Datasheet": lib.get("Datasheet") or attrs.get("Datasheet", ""),
            "Description": lib.get("Description", ""),
        }
        components[comp["designator"]] = {"props": props, "pinInfoMap": {}}
    for ref, pin in (board.get("pins") or {}).items():
        designator, _, number = ref.rpartition(".")
        entry = components.get(designator)
        if entry is None:
            continue
        entry["pinInfoMap"][number] = {
            "name": pin.get("name") or "",
            "number": number,
            "net": pin.get("net") or "",
        }
    return {"components": components}


def summarize_flat(archive_dir: str | os.PathLike[str]) -> dict:
    """Flat-archive equivalent of :func:`lrlib.epro.summarize_archive`."""
    archive = Path(archive_dir)
    project = load_project(archive)
    sheets, warnings = resolve_sheets(archive, project)
    documents: list[dict] = []
    pages: dict[str, dict] = {}
    board_nets: dict[str, dict] = {}

    for entry in sheets:
        summary = {
            "uuid": entry["uuid"],
            "type": "SCH_PAGE",
            "title": entry["name"],
            "meta": {"board": entry["board"], "id": entry["id"], "file": entry["file"]},
            "records": entry["records"],
            "types": {},
        }
        documents.append(summary)
        if not entry["path"]:
            continue
        data = parse_sheet(entry["path"], archive)
        pages[entry["uuid"]] = {
            "uuid": entry["uuid"],
            "title": entry["name"],
            "meta": summary["meta"],
            "components": data["components"],
            "texts": data["texts"],
            "pins": data["pins"],
            "nets": data["nets"],
            "unnamed_groups": data["unnamed_groups"],
        }
        board = board_nets.setdefault(
            entry["board"], {"pins": {}, "nets": {}, "unnamed_groups": [], "components": []}
        )
        board["pins"].update(data["pins"])
        board["components"].extend(data["components"])
        for net, members in data["nets"].items():
            board["nets"].setdefault(net, []).extend(members)
        board["unnamed_groups"].extend(data["unnamed_groups"])

    pcbs: dict[str, dict] = {}
    for board, info in (project.get("boards") or {}).items():
        pcb_uuid = (info or {}).get("pcb")
        pcb_path = archive / f"{pcb_uuid}.epcb" if pcb_uuid else None
        if not pcb_path or not pcb_path.exists():
            continue
        data = parse_pcb(pcb_path)
        pcbs[board] = {"uuid": pcb_uuid, "path": str(pcb_path), **data}
        documents.append({
            "uuid": pcb_uuid,
            "type": "PCB",
            "title": board,
            "meta": {"board": board, "file": pcb_path.name},
            "records": len(read_jsonl(pcb_path)),
            "types": {},
        })
        nets_entry = board_nets.setdefault(
            board, {"pins": {}, "nets": {}, "unnamed_groups": [], "components": []}
        )
        # Pages lost in the archive still have their nets on the board.
        recovered = 0
        for ref, net in data["pins"].items():
            if ref not in nets_entry["pins"]:
                nets_entry["pins"][ref] = {"name": "", "net": net, "value": "", "source": "pcb"}
                recovered += 1
        nets_entry["pcb"] = {
            "pins": data["pins"],
            "nets": data["nets"],
            "vias": len(data["vias"]),
            "tracks": data["tracks"],
            "track_length_mil": data["track_length_mil"],
            "fills": len(data["fills"]),
            "layers": data["layers"],
            "stackup": data["stackup"],
            "recovered_pins": recovered,
        }
        if recovered:
            warnings.append(f"板 {board}：{recovered} 个引脚的网络来自 PCB（原理图页在归档里缺失）")

    return {
        "project": project,
        "documents": documents,
        "pages": pages,
        "boards": board_nets,
        "pcbs": pcbs,
        "sheets": sheets,
        "warnings": warnings,
        "devices": project.get("devices") or {},
    }
