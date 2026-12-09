"""Before/after comparison pages for a review round.

The comparison has two layers:

* a visual layer: schematic/PCB renders before and after, stitched side by side
  and marked with a red (before) / green (after) frame;
* a semantic layer: candidates removed, added or still open, matched by
  board + title + refs so re-numbered ids do not create false diffs.
"""
from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw

from .util import ensure_dir, read_json, write_json

SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}


def _load(workdir: Path) -> tuple[dict, list[dict]]:
    manifest = read_json(workdir / "manifest.json", default={}) or {}
    candidates = read_json(workdir / "candidates.json", default=[]) or []
    return manifest, candidates


def _fp(c: dict) -> tuple:
    return (
        (c.get("evidence") or {}).get("board") or "",
        (c.get("title") or "").strip(),
        tuple(sorted(str(r) for r in (c.get("refs") or []))),
    )


def _doc_image(workdir: Path, doc: Optional[dict]) -> Optional[Path]:
    if not doc or not doc.get("image"):
        return None
    p = Path(doc["image"])
    if not p.is_absolute():
        p = workdir / p
    return p if p.exists() else None


def _pairs(before: dict, after: dict) -> list[dict]:
    by_key = {}
    for b in before.get("boards", []):
        for doc in b.get("schematics", []):
            by_key[(b["name"], "SCH", doc.get("name"))] = (b, doc, None)
        if b.get("pcb"):
            by_key[(b["name"], "PCB", "PCB")] = (b, b["pcb"], None)
    out = []
    for b in after.get("boards", []):
        for doc in b.get("schematics", []):
            key = (b["name"], "SCH", doc.get("name"))
            _, bdoc, _ = by_key.get(key, (None, None, None))
            out.append({"board": b["name"], "kind": "SCH", "name": doc.get("name"), "before": bdoc, "after": doc})
        if b.get("pcb"):
            key = (b["name"], "PCB", "PCB")
            _, bdoc, _ = by_key.get(key, (None, None, None))
            out.append({"board": b["name"], "kind": "PCB", "name": "PCB", "before": bdoc, "after": b["pcb"]})
    return out


def _compose(before: Optional[Path], after: Optional[Path], out: Path, label_before: str, label_after: str) -> bool:
    if not before and not after:
        return False
    imgs = []
    labels = []
    for path, label in ((before, label_before), (after, label_after)):
        if path:
            imgs.append(Image.open(path).convert("RGB"))
            labels.append(label)
    if not imgs:
        return False
    if len(imgs) == 1:
        imgs.append(imgs[0].copy())
        labels.append("(无对应图)")
    w = max(i.width for i in imgs)
    h = max(i.height for i in imgs)
    pad = 12
    header = 34
    canvas = Image.new("RGB", (w * 2 + pad * 3, h + header + pad * 2), "#f2f4f7")
    draw = ImageDraw.Draw(canvas)
    for idx, (im, label) in enumerate(zip(imgs, labels)):
        x = pad + idx * (w + pad)
        y = header + pad
        canvas.paste(im, (x, y))
        color = "#d92d20" if idx == 0 else "#039855"
        draw.rectangle([x - 3, y - 3, x + w + 3, y + h + 3], outline=color, width=4)
        draw.text((x + 4, 10), label, fill=color)
    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out, optimize=True)
    return True


def _card(item: dict, root: Path) -> str:
    c = item["candidate"]
    board = (c.get("evidence") or {}).get("board", "")
    sev = c.get("severity_hint", "low")
    refs = "、".join(str(r) for r in (c.get("refs") or [])[:8])
    return f"""<div class="row"><span class="badge {sev}">{html.escape(sev)}</span>
      <div><div class="t">{html.escape(c.get('title') or '')}</div>
      <div class="s">{html.escape(board)} · {html.escape(str(c.get('category') or ''))}{(' · ' + html.escape(refs)) if refs else ''}</div></div></div>"""


def build_compare(before_dir: str, after_dir: str, out_dir: str = "compare", title: str = "修改前后对比") -> dict:
    before_wd, after_wd = Path(before_dir), Path(after_dir)
    out = ensure_dir(Path(out_dir))
    bman, bcands = _load(before_wd)
    aman, acands = _load(after_wd)
    bfp = {_fp(c): c for c in bcands}
    afp = {_fp(c): c for c in acands}

    resolved = [{"candidate": bfp[k]} for k in bfp.keys() - afp.keys()]
    introduced = [{"candidate": afp[k]} for k in afp.keys() - bfp.keys()]
    remaining = [{"candidate": afp[k]} for k in afp.keys() & bfp.keys()]
    for group in (resolved, introduced, remaining):
        group.sort(key=lambda x: SEVERITY_ORDER.get(x["candidate"].get("severity_hint", "low"), 3))

    images = []
    for pair in _pairs(bman, aman):
        bimg = _doc_image(before_wd, pair["before"])
        aimg = _doc_image(after_wd, pair["after"])
        if not bimg and not aimg:
            continue
        slug = f"{pair['board']}-{pair['kind']}-{pair['name']}".replace("/", "_").replace(" ", "_")
        target = out / f"{slug}.png"
        changed = bool(bimg and aimg and bimg.read_bytes() != aimg.read_bytes())
        if _compose(bimg, aimg, target, "BEFORE", "AFTER"):
            images.append({"board": pair["board"], "kind": pair["kind"], "name": pair["name"],
                           "file": target.name, "changed": changed})

    stats = {
        "before": len(bcands), "after": len(acands),
        "resolved": len(resolved), "remaining": len(remaining), "introduced": len(introduced),
        "images": len(images), "changed_images": sum(1 for i in images if i["changed"]),
    }
    cards = "".join(f'<div class="card"><h3>{html.escape(i["board"])} · {i["kind"]} · {html.escape(str(i["name"]))}'
                    f'{" <span class=chg>图面有变化</span>" if i["changed"] else ""}</h3>'
                    f'<img src="{html.escape(i["file"])}" alt="before/after"></div>' for i in images)
    page = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title>
<style>body{{margin:0;background:#f6f7f9;font:14px/1.55 -apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;color:#101828}}
header{{padding:16px 22px;background:#fff;border-bottom:1px solid #e4e7ec}}h1{{margin:0;font-size:18px}}
.stats{{color:#667085;font-size:13px;margin-top:4px}}main{{padding:18px 22px;max-width:1500px;margin:0 auto}}
.card{{background:#fff;border:1px solid #e4e7ec;border-radius:12px;padding:12px;margin-bottom:16px}}
.card h3{{margin:0 0 8px;font-size:14px}}.card img{{width:100%;height:auto;border-radius:8px;display:block}}
.chg{{color:#d92d20;font-size:12px;margin-left:8px}}
.row{{display:flex;gap:10px;padding:8px 10px;border-bottom:1px solid #f2f4f7;align-items:flex-start}}
.t{{font-weight:600}}.s{{color:#667085;font-size:12px}}
.badge{{color:#fff;border-radius:99px;padding:1px 8px;font-size:11px;text-transform:uppercase}}
.badge.high{{background:#d92d20}}.badge.medium{{background:#dc6803}}.badge.low{{background:#039855}}
section{{background:#fff;border:1px solid #e4e7ec;border-radius:12px;margin-bottom:16px;overflow:hidden}}
section h2{{font-size:15px;margin:0;padding:12px 14px;background:#fafbfc;border-bottom:1px solid #e4e7ec}}
.empty{{padding:16px;color:#667085}}</style></head><body>
<header><h1>{html.escape(title)}</h1><div class="stats">审查项 {stats['before']} → {stats['after']} · 已解决 {stats['resolved']} · 仍存在 {stats['remaining']} · 新增 {stats['introduced']} · 对比图 {stats['images']}（{stats['changed_images']} 张有变化）</div></header>
<main>
<section><h2>已解决的问题（{len(resolved)}）</h2>{''.join(_card(x,before_wd) for x in resolved) or '<div class="empty">无</div>'}</section>
<section><h2>仍需处理（{len(remaining)}）</h2>{''.join(_card(x,after_wd) for x in remaining) or '<div class="empty">无</div>'}</section>
<section><h2>本次引入的新问题（{len(introduced)}）</h2>{''.join(_card(x,after_wd) for x in introduced) or '<div class="empty">无</div>'}</section>
<section><h2>图纸对比</h2>{cards or '<div class="empty">没有可对比的预览图</div>'}</section>
</main></body></html>"""
    index = out / "index.html"
    index.write_text(page, encoding="utf-8")
    write_json(out / "diff.json", {"stats": stats, "resolved": resolved, "remaining": remaining, "introduced": introduced, "images": images})
    return {"index": str(index), "stats": stats}