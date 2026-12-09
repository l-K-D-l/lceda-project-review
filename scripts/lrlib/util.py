"""Small shared helpers for the lceda-project-review skill."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


class ReviewError(RuntimeError):
    """Raised when a review step cannot be completed safely."""


def ensure_dir(path: str | os.PathLike[str]) -> Path:
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    return p


def read_json(path: str | os.PathLike[str], default: Any = None) -> Any:
    p = Path(path)
    if not p.exists():
        return default
    try:
        with p.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        if default is not None:
            return default
        raise


def write_json(path: str | os.PathLike[str], data: Any) -> Path:
    p = Path(path)
    ensure_dir(p.parent)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, p)
    return p


def slug(text: str, fallback: str = "item", max_len: int = 48) -> str:
    text = (text or "").strip().lower()
    text = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", text, flags=re.UNICODE)
    text = re.sub(r"-{2,}", "-", text).strip("-")
    if not text:
        text = fallback
    return text[:max_len].strip("-") or fallback


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def human_size(num: int | float) -> str:
    n = float(num)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def parse_json_objects(text: str) -> list[dict]:
    """Return every top-level JSON object found in *text*.

    The CLI sometimes prints progress lines around its JSON envelope, and a
    long-running invoke may print more than one envelope.  We therefore scan
    the whole output instead of trusting the first/last line.
    """
    decoder = json.JSONDecoder()
    out: list[dict] = []
    i = 0
    n = len(text)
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
            out.append(obj)
        i = end
    return out


def last_envelope(text: str) -> dict:
    """Pick the last object that looks like a CLI envelope."""
    candidates = [o for o in parse_json_objects(text) if "ok" in o]
    if not candidates:
        snippet = text.strip().replace("\n", " ")[:600]
        raise ReviewError(f"CLI did not return a JSON envelope. Output: {snippet}")
    return candidates[-1]


def find_python() -> str:
    return shutil.which("python3") or shutil.which("python") or "python3"


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def iter_docs(tree: dict) -> Iterable[dict]:
    """Yield board / schematic / page / pcb nodes from a project tree."""
    for board in tree.get("data", []) or []:
        if board.get("itemType") != "Board":
            continue
        yield board
        sch = board.get("schematic") or {}
        if sch:
            yield sch
            for page in sch.get("page", []) or []:
                yield page
        pcb = board.get("pcb")
        if pcb:
            yield pcb


def temp_dir(parent: str | os.PathLike[str] | None = None) -> Path:
    return Path(tempfile.mkdtemp(prefix="lceda-review-", dir=str(parent) if parent else None))