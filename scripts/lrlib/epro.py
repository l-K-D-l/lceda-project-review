"""Read EasyEDA Pro project archives without the GUI.

An ``.epro3`` / ``.epro2`` file is a ZIP containing ``project2.json``,
one preview image per document under ``IMAGE/`` and a ``.epru`` record
stream.  The stream is a sequence of JSON values separated by ``|`` and
newlines; documents start with a ``DOCHEAD`` marker.
"""
from __future__ import annotations

import json
import os
import shutil
import zipfile
from pathlib import Path
from typing import Any, Iterable, Optional

from .util import ReviewError, ensure_dir, read_json, slug, write_json

ZIP_MAGIC = b"PK\x03\x04"


def unpack_archive(archive_path: str | os.PathLike[str], out_dir: str | os.PathLike[str]) -> dict:
    archive = Path(archive_path)
    if not archive.exists():
        raise ReviewError(f"工程归档不存在：{archive}")
    dest = ensure_dir(out_dir)
    if not archive.read_bytes()[:4].startswith(b"PK"):
        raise ReviewError(f"不是 ZIP 格式的工程归档：{archive}")

    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            name = Path(info.filename).name
            if not name or name.endswith("/"):
                continue
            # Names written by the mainland client can be cp437-mojibake.
            target = dest / name
            with zf.open(info) as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)

    epru = next(iter(dest.glob("*.epru")), None)
    project_json = dest / "project2.json"
    flat = False
    if not project_json.exists() and (dest / "project.json").exists():
        # Newer clients write a flat archive: project.json + one stream per doc.
        project_json = dest / "project.json"
        flat = epru is None
    images_dir = dest / "IMAGE"
    if not images_dir.exists() or not any(images_dir.glob("*.webp")):
        images_dir = dest
    return {
        "dir": str(dest),
        "epru": str(epru) if epru else None,
        "project_json": str(project_json) if project_json.exists() else None,
        "images_dir": str(images_dir) if images_dir.exists() else None,
        "flat": flat,
    }


def load_project_meta(path: Optional[str]) -> dict:
    if not path:
        return {}
    data = read_json(path, default={}) or {}
    return data if isinstance(data, dict) else {}


def parse_records(epru_path: str | os.PathLike[str]) -> list[dict]:
    raw = Path(epru_path).read_bytes()
    text = raw.decode("utf-8", errors="replace")
    decoder = json.JSONDecoder()
    records: list[dict] = []
    i, n = 0, len(text)
    while i < n:
        while i < n and text[i] not in "{[":
            i += 1
        if i >= n:
            break
        try:
            obj, end = decoder.raw_decode(text, i)
        except json.JSONDecodeError:
            i += 1
            continue
        if isinstance(obj, dict):
            records.append(obj)
        i = end
    if not records:
        raise ReviewError(f"无法解析文档流：{epru_path}")
    return records


def group_documents(records: list[dict]) -> list[dict]:
    docs: list[dict] = []
    current: Optional[dict] = None
    for record in records:
        if record.get("type") == "DOCHEAD":
            if current:
                docs.append(current)
            current = {"head": record, "meta": None, "body": []}
            continue
        if current is None:
            continue
        if current["meta"] is None and "type" not in record:
            current["meta"] = record
        else:
            current["body"].append(record)
    if current:
        docs.append(current)

    for doc in docs:
        meta = doc["meta"] or {}
        doc["docType"] = meta.get("docType") or ""
        doc["uuid"] = meta.get("uuid") or ""
        doc["title"] = meta.get("title") or meta.get("name") or ""
        doc["body_count"] = len(doc["body"])
    return docs


def _attr_pairs(body: list[dict]) -> dict[str, dict[str, str]]:
    """parentId -> {attribute name: value} from ATTR shell/value pairs."""
    attrs: dict[str, dict[str, str]] = {}
    for i, record in enumerate(body):
        if record.get("type") != "ATTR" or i + 1 >= len(body):
            continue
        value = body[i + 1]
        if not isinstance(value, dict) or "parentId" not in value:
            continue
        parent = str(value.get("parentId") or "")
        key = value.get("key") or value.get("name") or ""
        if parent and key:
            attrs.setdefault(parent, {})[str(key)] = str(value.get("value") or "")
    return attrs


def schematic_components(doc: dict) -> list[dict]:
    """Extract components (designator, value, part, position) from a SCH_PAGE."""
    body = doc.get("body", [])
    attrs = _attr_pairs(body)
    out: list[dict] = []
    for i, record in enumerate(body):
        if record.get("type") != "COMPONENT" or i + 1 >= len(body):
            continue
        value = body[i + 1]
        if not isinstance(value, dict) or "partId" not in value:
            continue
        cid = str(record.get("id") or value.get("id") or "")
        a = attrs.get(cid, {})
        out.append({
            "id": cid,
            "partId": str(value.get("partId") or ""),
            "x": value.get("x"),
            "y": value.get("y"),
            "rotation": value.get("rotation"),
            "mirror": value.get("mirror"),
            "designator": a.get("Designator", ""),
            "value": a.get("Value", ""),
            "device": a.get("DeviceName") or a.get("Device", ""),
            "manufacturer": a.get("Manufacturer", ""),
            "supplier": a.get("Supplier Part", ""),
            "footprint": a.get("FootprintName") or a.get("Footprint", ""),
            "datasheet": a.get("Datasheet", ""),
            "properties": a,
        })
    return out


def schematic_texts(doc: dict) -> list[dict]:
    body = doc.get("body", [])
    out: list[dict] = []
    for i, record in enumerate(body):
        if record.get("type") != "TEXT" or i + 1 >= len(body):
            continue
        value = body[i + 1]
        if isinstance(value, dict) and value.get("value"):
            out.append({"text": str(value.get("value")), "x": value.get("x"), "y": value.get("y")})
    return out


def document_summary(doc: dict) -> dict:
    counts: dict[str, int] = {}
    for record in doc.get("body", []):
        t = record.get("type")
        if t:
            counts[t] = counts.get(t, 0) + 1
    return {
        "uuid": doc.get("uuid"),
        "type": doc.get("docType"),
        "title": doc.get("title"),
        "meta": doc.get("meta"),
        "records": doc.get("body_count", 0),
        "types": dict(sorted(counts.items(), key=lambda kv: -kv[1])),
    }


def image_for(doc_uuid: str, images_dir: Optional[str]) -> Optional[str]:
    if not images_dir:
        return None
    p = Path(images_dir) / f"{doc_uuid}.webp"
    if not p.exists():
        p = Path(images_dir).parent / f"{doc_uuid}.webp"
    return str(p) if p.exists() else None


def build_manifest(tree: dict, docs: list[dict], images_dir: Optional[str], out_dir: str) -> dict:
    """Map project-tree boards/pages to exported images + document stats."""
    by_uuid = {d.get("uuid"): d for d in docs if d.get("uuid")}
    out_images = ensure_dir(Path(out_dir) / "images")
    manifest = {"boards": [], "images": [], "documents": [document_summary(d) for d in docs]}

    for board in (tree.get("data") or []):
        if board.get("itemType") != "Board":
            continue
        binfo = {"name": board.get("name"), "schematics": [], "pcb": None}
        sch = board.get("schematic") or {}
        for page in sch.get("page", []) or []:
            uuid = page.get("uuid")
            entry = {"name": page.get("name"), "uuid": uuid, "image": None}
            src = image_for(uuid, images_dir)
            if src:
                suffix = f"sch-{slug(board.get('name'))}-{slug(page.get('name'))}.webp"
                dst = out_images / suffix
                shutil.copyfile(src, dst)
                entry["image"] = "images/" + suffix
                manifest["images"].append({"kind": "schematic", "board": board.get("name"), "name": page.get("name"), "uuid": uuid, "path": "images/" + suffix})
            binfo["schematics"].append(entry)
        pcb = board.get("pcb") or {}
        if pcb.get("uuid"):
            entry = {"name": pcb.get("name"), "uuid": pcb.get("uuid"), "image": None}
            src = image_for(pcb.get("uuid"), images_dir)
            if src:
                suffix = f"pcb-{slug(board.get('name'))}.webp"
                dst = out_images / suffix
                shutil.copyfile(src, dst)
                entry["image"] = "images/" + suffix
                manifest["images"].append({"kind": "pcb", "board": board.get("name"), "name": pcb.get("name"), "uuid": pcb.get("uuid"), "path": "images/" + suffix})
            binfo["pcb"] = entry
        manifest["boards"].append(binfo)

    write_json(Path(out_dir) / "manifest.json", manifest)
    return manifest


def build_manifest_flat(flat: dict, images_dir: Optional[str], out_dir: str) -> dict:
    """``build_manifest`` for flat archives (project.json instead of a tree)."""
    out_images = ensure_dir(Path(out_dir) / "images")
    manifest = {
        "boards": [],
        "images": [],
        "documents": flat.get("documents") or [],
        "warnings": flat.get("warnings") or [],
    }
    by_board: dict[str, dict] = {}
    for sheet in flat.get("sheets") or []:
        board = by_board.setdefault(sheet["board"], {"name": sheet["board"], "schematics": [], "pcb": None})
        entry = {"name": sheet.get("name"), "uuid": sheet.get("uuid"), "image": None}
        src = image_for(sheet.get("uuid") or "", images_dir)
        if src:
            suffix = f"sch-{slug(sheet['board'])}-{slug(sheet.get('name') or 'page')}.webp"
            shutil.copyfile(src, out_images / suffix)
            entry["image"] = "images/" + suffix
            manifest["images"].append({"kind": "schematic", "board": sheet["board"], "name": sheet.get("name"),
                                       "uuid": sheet.get("uuid"), "path": "images/" + suffix})
        board["schematics"].append(entry)
    for board_name, pcb in (flat.get("pcbs") or {}).items():
        board = by_board.setdefault(board_name, {"name": board_name, "schematics": [], "pcb": None})
        entry = {"name": board_name, "uuid": pcb.get("uuid"), "image": None}
        src = image_for(pcb.get("uuid") or "", images_dir)
        if src:
            suffix = f"pcb-{slug(board_name)}.webp"
            shutil.copyfile(src, out_images / suffix)
            entry["image"] = "images/" + suffix
            manifest["images"].append({"kind": "pcb", "board": board_name, "name": board_name,
                                       "uuid": pcb.get("uuid"), "path": "images/" + suffix})
        board["pcb"] = entry
    manifest["boards"] = list(by_board.values())
    write_json(Path(out_dir) / "manifest.json", manifest)
    return manifest


def summarize_archive(archive_path: str, out_dir: str) -> dict:
    """One-call extraction used by `export`, `import` and tests."""
    info = unpack_archive(archive_path, Path(out_dir) / "archive")
    if info.get("flat"):
        return _summarize_flat_archive(info, out_dir)

    meta = load_project_meta(info.get("project_json"))
    docs = group_documents(parse_records(info["epru"])) if info.get("epru") else []
    write_json(Path(out_dir) / "documents.json", [document_summary(d) for d in docs])
    for doc in docs:
        if doc.get("docType") == "SCH_PAGE":
            write_json(
                Path(out_dir) / "schematic_pages" / f"{doc['uuid']}.json",
                {
                    "uuid": doc["uuid"],
                    "title": doc["title"],
                    "meta": doc["meta"],
                    "components": schematic_components(doc),
                    "texts": schematic_texts(doc),
                },
            )
    return {
        "archive": info,
        "project": meta,
        "documents": [document_summary(d) for d in docs],
        "doc_objects": docs,
        "doc_types": {t: sum(1 for d in docs if d.get("docType") == t) for t in sorted({d.get("docType") for d in docs})},
    }


def _summarize_flat_archive(info: dict, out_dir: str) -> dict:
    """Flat ``.epro3`` archives: no ``.epru``, documents are separate streams."""
    from .flat import summarize_flat, to_netlist

    flat = summarize_flat(info["dir"])
    warnings = list(flat.get("warnings") or [])
    write_json(Path(out_dir) / "documents.json", flat["documents"])
    for uuid, page in (flat.get("pages") or {}).items():
        write_json(Path(out_dir) / "schematic_pages" / f"{uuid}.json", page)
    for board, data in (flat.get("boards") or {}).items():
        netlist = to_netlist(data, flat.get("devices") or {})
        path = f"raw/netlists/{slug(board)}.json"
        write_json(Path(out_dir) / path, netlist)
        sheets = [s for s in (flat.get("sheets") or []) if s["board"] == board and s.get("file")]
        index_path = Path(out_dir) / "raw" / "netlists" / "index.json"
        index = read_json(index_path, default={}) or {}
        index.setdefault(board, {
            "path": path,
            "page": (sheets[0].get("name") if sheets else None),
            "page_uuid": (sheets[0].get("uuid") if sheets else None),
            "count": len(netlist.get("components") or {}),
            "source": "archive",
        })
        write_json(index_path, index)
    write_json(Path(out_dir) / "flat_summary.json", {
        "sheets": flat.get("sheets"),
        "warnings": warnings,
        "boards": {b: {"pins": len(d.get("pins") or {}), "nets": len(d.get("nets") or {}),
                       "unnamed_groups": len(d.get("unnamed_groups") or []),
                       "components": len(d.get("components") or []),
                       "pcb": d.get("pcb")} for b, d in (flat.get("boards") or {}).items()},
    })
    doc_types: dict[str, int] = {}
    for doc in flat["documents"]:
        doc_types[doc["type"]] = doc_types.get(doc["type"], 0) + 1
    return {
        "archive": info,
        "project": flat.get("project") or {},
        "documents": flat["documents"],
        "doc_objects": [],
        "doc_types": doc_types,
        "flat": flat,
        "warnings": warnings,
    }