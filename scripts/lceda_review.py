#!/usr/bin/env python3
"""CLI entry point for the 立创EDA工程自动审查与改进 skill.

Design goals:
  * every command is idempotent and writes plain JSON,
  * failures are explicit and never leave a half-written project,
  * the heavy workflow (`prepare`) can be resumed command by command.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Optional

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from lrlib.analyze import analyze  # noqa: E402
from lrlib.cli import Cli, find_cli  # noqa: E402
from lrlib.epro import build_manifest, build_manifest_flat, summarize_archive  # noqa: E402
from lrlib.util import ReviewError, ensure_dir, human_size, read_json, slug, write_json  # noqa: E402


def out(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def info(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def project_uuid(cli: Cli, value: str) -> str:
    cli.require_online()
    if re.fullmatch(r"[0-9a-f]{32}", value.strip()):
        return value.strip()
    data = cli.projects()
    matches = []
    for team in data or []:
        for project in team.get("projects", []):
            if value.strip().lower() in (project.get("name") or "").lower():
                matches.append(project)
    if len(matches) == 1:
        return matches[0]["uuid"]
    if not matches:
        raise ReviewError(f"找不到工程“{value}”。先运行 lceda_review.py projects 查看列表。")
    names = "，".join(f"{m['name']}({m['uuid']})" for m in matches[:8])
    raise ReviewError(f"“{value}”匹配到多个工程：{names}，请改用完整 uuid。")


def cmd_detect(args: argparse.Namespace) -> None:
    exe = find_cli(args.cli)
    payload: dict[str, Any] = {"cli": exe, "version": None, "mode": None, "doctor": None}
    try:
        payload["mode"] = Cli(exe).mode()
    except Exception as exc:
        payload["mode_error"] = str(exc)
    try:
        doctor = Cli(exe).value(["doctor"], timeout=30) or {}
        payload["doctor"] = doctor
        payload["version"] = doctor.get("bridgeVersion") or doctor.get("version")
        payload["connected"] = doctor.get("connected")
    except Exception as exc:
        payload["doctor_error"] = str(exc)
    out(payload)


def cmd_projects(args: argparse.Namespace) -> None:
    cli = Cli(args.cli)
    cli.require_online()
    data = cli.projects()
    if args.json:
        out(data)
        return
    for team in data or []:
        print(f"团队/空间：{team['team']}（{team['count']} 个工程）")
        for p in team["projects"]:
            print(f"  - {p.get('name') or '(无名)'}  {p['uuid']}  {p.get('updated') or ''}")
    print()


def _capture_images(cli: Cli, project: str, wd: Path, boards: list[dict], force: bool = False) -> list[str]:
    """Screenshot every schematic page and PCB into ``raw/images/<uuid>.webp``.

    The editor only answers ``getCurrentDocumentImage`` for a document that is
    open and zoomed to fit, so this is best effort: a failure is reported and
    never aborts the review.
    """
    out_dir = ensure_dir(wd / "raw" / "images")
    captured: list[str] = []
    targets: list[tuple[str, str]] = []
    for board in boards:
        for page in board.get("pages") or []:
            if page.get("uuid"):
                targets.append((page["uuid"], f"{board.get('name')}/{page.get('name')}"))
        pcb = board.get("pcb") or {}
        if pcb.get("uuid"):
            targets.append((pcb["uuid"], f"{board.get('name')}/PCB"))
    for doc_uuid, label in targets:
        dest = out_dir / f"{doc_uuid}.webp"
        if dest.exists() and dest.stat().st_size > 0 and not force:
            continue
        try:
            cli.screenshot(project, doc_uuid, str(dest))
            if dest.exists() and dest.stat().st_size > 0:
                captured.append(label)
            else:
                info(f"  ! 截图为空：{label}")
        except Exception as exc:  # noqa: BLE001 - screenshots must never break a review
            info(f"  ! 截图失败 {label}：{exc}")
    return captured


def cmd_export(args: argparse.Namespace) -> None:
    wd = ensure_dir(args.workdir)
    cli = Cli(args.cli, workdir=str(wd / "cli-tmp"))
    uuid = project_uuid(cli, args.project)
    raw = ensure_dir(wd / "raw")
    info(f"导出工程 {uuid} …")
    result = cli.export_archive(uuid, str(raw / "export.bin"), args.name or "review_export")
    target = raw / ("project." + ("epro3" if result.get("fileType") == "epro3" else "epro2"))
    if result.get("saved") and (raw / "export.bin").exists() and (raw / "export.bin").stat().st_size > 0:
        os.replace(raw / "export.bin", target)
    elif result.get("base64"):
        target.write_bytes(base64.b64decode(result["base64"]))
    else:
        raise ReviewError("导出失败：CLI 既没有保存文件，也没有返回 base64。")
    if not target.exists() or target.stat().st_size == 0:
        raise ReviewError(f"导出文件为空：{target}")

    tree = result.get("tree")
    if not tree:
        raise ReviewError("导出成功但工程树为空。")
    write_json(raw / "tree.json", tree)
    if not getattr(args, "skip_images", False):
        info("截取文档预览图 …")
        shot = _capture_images(cli, uuid, wd, _collect_boards(tree), force=True)
        info(f"  已截图 {len(shot)} 个文档")
    summary = summarize_archive(str(target), str(wd))
    write_json(raw / "project.json", summary.get("project") or {})
    images_dir = summary["archive"].get("images_dir")
    shots = wd / "raw" / "images"
    if shots.exists() and any(shots.glob("*.webp")):
        images_dir = str(shots)
    if summary.get("flat"):
        manifest = build_manifest_flat(summary["flat"], images_dir, str(wd))
    else:
        manifest = build_manifest(tree, summary.get("doc_objects") or [], images_dir, str(wd))
    for warning in summary.get("warnings") or []:
        info(f"  ! {warning}")
    summary.pop("doc_objects", None)
    out({
        "workdir": str(wd),
        "project": {"uuid": uuid, "title": (summary.get("project") or {}).get("title"), "name": (summary.get("project") or {}).get("name")},
        "archive": str(target),
        "archive_size": human_size(target.stat().st_size),
        "doc_types": summary.get("doc_types"),
        "boards": manifest.get("boards"),
        "images": manifest.get("images"),
        "warnings": summary.get("warnings") or [],
    })


def cmd_import(args: argparse.Namespace) -> None:
    wd = ensure_dir(args.workdir)
    raw = ensure_dir(wd / "raw")
    src = Path(args.archive)
    if not src.exists():
        raise ReviewError(f"归档不存在：{src}")
    suffix = src.suffix.lower()
    if suffix not in (".epro2", ".epro3"):
        raise ReviewError("只支持 .epro2 / .epro3 归档")
    target = raw / ("project" + suffix)
    shutil.copy2(src, target)
    tree = read_json(args.tree) if args.tree else None
    if isinstance(tree, dict) and "value" in tree:
        tree = tree["value"]
    if not tree:
        raise ReviewError("缺少工程树：请用 --tree 传入导出时保存的工程树 JSON。")
    write_json(raw / "tree.json", tree)
    info(f"解包 {target.name} …")
    summary = summarize_archive(str(target), str(wd))
    write_json(raw / "project.json", summary.get("project") or {})
    if summary.get("flat"):
        manifest = build_manifest_flat(summary["flat"], summary["archive"].get("images_dir"), str(wd))
    else:
        manifest = build_manifest(tree, summary.get("doc_objects") or [], summary["archive"].get("images_dir"), str(wd))
    for warning in summary.get("warnings") or []:
        info(f"  ! {warning}")
    out({
        "workdir": str(wd),
        "archive": str(target),
        "archive_size": human_size(target.stat().st_size),
        "project": {"uuid": tree.get("uuid"), "title": tree.get("friendlyName") or tree.get("name")},
        "boards": [_board_digest(board) for board in manifest.get("boards") or []],
        "images": manifest.get("images"),
        "doc_types": summary.get("doc_types"),
        "warnings": summary.get("warnings") or [],
    })


def _board_digest(board: dict) -> dict:
    """Small, printable view of a manifest board entry.

    The flat-archive manifest carries every pin, net and component of a board;
    printing that as the command result is unusable, so only the headline
    numbers are returned.
    """
    pcb = board.get("pcb") or {}
    pages = (
        board.get("pages")
        or (board.get("schematic") or {}).get("page")
        or board.get("schematics")
        or []
    )
    digest = {
        "name": board.get("name"),
        "pages": [p.get("name") if isinstance(p, dict) else p for p in pages],
        "pcb": pcb.get("uuid") if isinstance(pcb, dict) else pcb,
    }
    if isinstance(pcb, dict) and pcb.get("name"):
        digest["pcb_name"] = pcb["name"]
    if isinstance(pcb, dict):
        for key in ("vias", "tracks", "fills", "recovered_pins"):
            if key in pcb:
                digest[key] = pcb[key]
    return digest


def _collect_boards(tree: dict) -> list[dict]:
    boards = []
    for board in (tree.get("data") or []):
        if board.get("itemType") != "Board":
            continue
        pages = (board.get("schematic") or {}).get("page") or []
        boards.append({"name": board.get("name"), "pages": pages, "pcb": board.get("pcb")})
    return boards


def cmd_prepare(args: argparse.Namespace) -> None:
    wd = ensure_dir(args.workdir)
    cli = Cli(args.cli, workdir=str(wd / "cli-tmp"))
    uuid = project_uuid(cli, args.project)
    tree_path = wd / "raw" / "tree.json"
    if not tree_path.exists() or args.force:
        cmd_export(argparse.Namespace(workdir=str(wd), cli=args.cli, project=uuid, name=args.name,
                                      skip_images=getattr(args, "skip_images", False)))
    tree = read_json(tree_path)
    if isinstance(tree, dict) and tree.get("value") is not None:
        tree = tree["value"]
    boards = _collect_boards(tree or {})
    if not boards:
        raise ReviewError("工程树中没有 Board。")

    ensure_dir(wd / "raw" / "netlists")
    ensure_dir(wd / "raw" / "drc")
    index_path = wd / "raw" / "netlists" / "index.json"
    index = read_json(index_path, default={}) or {}

    for board in boards:
        name = board["name"]
        pages = board["pages"]
        if not pages:
            continue
        if not args.skip_netlist and name not in index:
            page = pages[0]
            info(f"读取网表：{name} / {page.get('name')} …")
            try:
                result = cli.netlist(uuid, page["uuid"])
                netlist = result.get("netlist")
                if isinstance(netlist, str):
                    netlist = json.loads(netlist)
                if not isinstance(netlist, dict) or not netlist.get("components"):
                    info(f"  ! 网表不可用：{result.get('error') or '返回为空'}（ready={result.get('ready')}）")
                    if result.get("rawText"):
                        write_json(wd / "raw" / "netlists" / f"{slug(name)}-raw.txt", {"text": result["rawText"]})
                else:
                    path = f"raw/netlists/{slug(name)}.json"
                    write_json(wd / path, netlist)
                    index[name] = {"path": path, "page": page.get("name"), "page_uuid": page["uuid"],
                                   "count": len(netlist.get("components") or {}), "source": "editor"}
                    write_json(index_path, index)
            except Exception as exc:
                info(f"  ! 网表失败：{exc}")

        if not args.skip_drc:
            pcb = board.get("pcb") or {}
            if pcb.get("uuid"):
                info(f"PCB DRC：{name} / {pcb.get('name')} …")
                try:
                    value = cli.drc(uuid, pcb["uuid"], "pcb")
                    write_json(wd / "raw" / "drc" / f"{slug(name)}-pcb.json", {"board": name, "scope": "PCB", "doc": pcb["uuid"], "value": value})
                except Exception as exc:
                    info(f"  ! PCB DRC 失败：{exc}")
            for page in pages:
                info(f"原理图 DRC：{name} / {page.get('name')} …")
                try:
                    value = cli.drc(uuid, page["uuid"], "sch")
                    write_json(wd / "raw" / "drc" / f"{slug(name)}-{slug(page.get('name'))}-sch.json",
                               {"board": name, "page": page.get("name"), "scope": "SCH", "doc": page["uuid"], "value": value})
                except Exception as exc:
                    info(f"  ! 原理图 DRC 失败：{exc}")

    facts = analyze(str(wd))
    out({"workdir": str(wd), "summary": facts["summary"], "candidates": len(facts["candidates"])})


def cmd_analyze(args: argparse.Namespace) -> None:
    facts = analyze(args.workdir)
    out({"summary": facts["summary"], "candidates": len(facts["candidates"])})


def cmd_netlist(args: argparse.Namespace) -> None:
    wd = ensure_dir(args.workdir)
    cli = Cli(args.cli, workdir=str(wd / "cli-tmp"))
    uuid = project_uuid(cli, args.project)
    result = cli.netlist(uuid, args.page)
    netlist = result.get("netlist")
    if isinstance(netlist, str):
        netlist = json.loads(netlist)
    path = Path(args.out or (wd / "raw" / "netlists" / f"{args.page}.json"))
    write_json(path, netlist)
    out({"path": str(path), "components": len(netlist.get("components") or {})})


def cmd_drc(args: argparse.Namespace) -> None:
    wd = ensure_dir(args.workdir)
    cli = Cli(args.cli, workdir=str(wd / "cli-tmp"))
    uuid = project_uuid(cli, args.project)
    value = cli.drc(uuid, args.doc, args.kind)
    path = Path(args.out or (wd / "raw" / "drc" / f"{args.kind}-{args.doc}.json"))
    write_json(path, {"board": args.board or "unknown", "scope": args.kind.upper(), "doc": args.doc, "value": value})
    out({"path": str(path)})


def cmd_report(args: argparse.Namespace) -> None:
    from lrlib.dashboard import build_report

    result = build_report(args.workdir, serve=args.serve, port=args.port, open_browser=args.open)
    out(result)
    if args.serve and result.get("url"):
        # The HTTP server runs on a daemon thread; keep this process alive so it
        # can actually serve the dashboard until the user presses Ctrl-C.
        print(f"dashboard serving at {result['url']} (Ctrl-C to stop)", file=sys.stderr)
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            print("dashboard stopped", file=sys.stderr)


def cmd_compare(args: argparse.Namespace) -> None:
    from lrlib.compare import build_compare

    result = build_compare(args.before, args.after, args.out, title=args.title)
    out(result)


def cmd_fix(args: argparse.Namespace) -> None:
    """Turn the dashboard selection into an ordered, auditable fix brief."""
    wd = Path(args.workdir)
    cands = read_json(wd / "candidates.json", default=[]) or []
    selection_path = Path(args.selection) if args.selection else wd / "selection.json"
    raw = read_json(selection_path, default=None)
    if args.ids:
        ids = [x.strip() for x in args.ids.split(",") if x.strip()]
    elif raw is None:
        raise ReviewError(f"找不到 {selection_path}；先在 dashboard 里勾选问题，或用 --ids 指定。")
    elif isinstance(raw, list):
        ids = [str(x) for x in raw]
    elif isinstance(raw, dict):
        ids = [str(x) for x in (raw.get("ids") or raw.get("selected") or [])]
    else:
        raise ReviewError("selection.json 格式无法识别（应为 id 列表或 {ids:[...]}）。")
    if not ids:
        raise ReviewError("选择为空：至少勾选一个问题。")

    by_id = {c.get("id"): c for c in cands}
    unknown = [i for i in ids if i not in by_id]
    if unknown:
        raise ReviewError(f"未知问题 id：{', '.join(unknown)}")
    chosen = [by_id[i] for i in ids]
    order = {"high": 0, "medium": 1, "low": 2}
    chosen.sort(key=lambda c: (order.get(c.get("severity_hint"), 3), (c.get("evidence") or {}).get("board") or ""))

    steps = []
    for c in chosen:
        ev = c.get("evidence") or {}
        steps.append({
            "id": c.get("id"),
            "severity": c.get("severity_hint"),
            "board": ev.get("board"),
            "page": ev.get("page"),
            "title": c.get("title"),
            "category": c.get("category"),
            "refs": c.get("refs") or [],
            "why": c.get("detail"),
            "action": c.get("suggested_fix") or "按数据手册与审查结论修改，保留原始网络命名。",
            "verify": c.get("verification") or "重新导出网表并运行 analyze；必要时补测。",
            "datasheet": (ev.get("datasheet") or c.get("datasheet")),
            "confidence": c.get("confidence"),
        })

    plan = {"workdir": str(wd), "count": len(steps), "steps": steps}
    write_json(wd / "fix-plan.json", plan)

    lines = [f"# 修改计划（{len(steps)} 项）", "",
             "> 按严重程度排序。每项修改后都要重新导出/分析，并用 compare 生成前后对比。", ""]
    current = None
    for step in steps:
        key = (step["board"], step["severity"])
        if key != current:
            current = key
            lines += ["", f"## {step['board'] or '未分板'} · {step['severity']}", ""]
        lines += [
            f"- [ ] **{step['id']} {step['title']}**",
            f"  - 对象：{'、'.join(str(r) for r in step['refs']) or '—'}；页：{step['page'] or '—'}",
            f"  - 原因：{step['why']}",
            f"  - 动作：{step['action']}",
            f"  - 验证：{step['verify']}",
        ]
    (wd / "fix-plan.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    out({"plan": str(wd / "fix-plan.json"), "markdown": str(wd / "fix-plan.md"),
         "count": len(steps), "by_severity": {s: sum(1 for x in steps if x["severity"] == s) for s in ("high", "medium", "low")}})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="立创EDA工程自动审查与改进")
    parser.add_argument("--cli", help="EasyEDA CLI 可执行文件（默认自动检测）")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("detect", help="检测 EasyEDA CLI 与客户端")
    p.set_defaults(func=cmd_detect)

    p = sub.add_parser("projects", help="列出当前账号的工程")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_projects)

    p = sub.add_parser("export", help="导出 .epro3/.epro2 并解包")
    p.add_argument("--project", required=True, help="工程 uuid 或名称")
    p.add_argument("--workdir", default="review-work")
    p.add_argument("--name", default="review_export")
    p.add_argument("--skip-images", action="store_true", help="不截取文档预览图")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("prepare", help="一键导出 + 截图 + 网表 + DRC + 静态分析")
    p.add_argument("--project", required=True)
    p.add_argument("--workdir", default="review-work")
    p.add_argument("--name", default="review_export")
    p.add_argument("--force", action="store_true", help="重新导出")
    p.add_argument("--skip-drc", action="store_true")
    p.add_argument("--skip-netlist", action="store_true")
    p.add_argument("--skip-images", action="store_true", help="不截取文档预览图")
    p.set_defaults(func=cmd_prepare)

    p = sub.add_parser("import", help="离线导入已有归档 + 工程树 JSON")
    p.add_argument("--archive", required=True, help=".epro2 或 .epro3")
    p.add_argument("--tree", help="工程树 JSON（getCurrentProjectInfo 的返回）")
    p.add_argument("--workdir", default="review-work")
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("analyze", help="从已导出数据重建 facts.json/candidates.json")
    p.add_argument("--workdir", default="review-work")
    p.set_defaults(func=cmd_analyze)

    p = sub.add_parser("netlist", help="只读取某页网表")
    p.add_argument("--project", required=True)
    p.add_argument("--page", required=True, help="原理图页 uuid")
    p.add_argument("--workdir", default="review-work")
    p.add_argument("--out")
    p.set_defaults(func=cmd_netlist)

    p = sub.add_parser("drc", help="对单个文档跑 DRC")
    p.add_argument("--project", required=True)
    p.add_argument("--doc", required=True)
    p.add_argument("--kind", choices=["sch", "pcb"], default="sch")
    p.add_argument("--board")
    p.add_argument("--workdir", default="review-work")
    p.add_argument("--out")
    p.set_defaults(func=cmd_drc)

    p = sub.add_parser("report", help="生成问题总览 dashboard 并可选启动本地服务")
    p.add_argument("--workdir", default="review-work")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--serve", action="store_true")
    p.add_argument("--open", action="store_true")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("fix", help="把 dashboard 勾选结果生成有序修改计划")
    p.add_argument("--workdir", default="review-work")
    p.add_argument("--selection", help="selection.json 路径（默认 workdir/selection.json）")
    p.add_argument("--ids", help="逗号分隔的问题 id，覆盖 selection.json")
    p.set_defaults(func=cmd_fix)

    p = sub.add_parser("compare", help="生成修改前后对比图")
    p.add_argument("--before", required=True, help="修改前 workdir")
    p.add_argument("--after", required=True, help="修改后 workdir")
    p.add_argument("--out", default="compare")
    p.add_argument("--title", default="修改前后对比")
    p.set_defaults(func=cmd_compare)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
        return 0
    except ReviewError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("已中断", file=sys.stderr)
        return 130
    except Exception as exc:  # keep the CLI honest: show a stack for unknown bugs
        import traceback

        traceback.print_exc()
        print(f"未处理错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())