"""Thin, testable wrapper around the EasyEDA Pro / JLCEDA Pro command line.

The CLI is deliberately driven as a subprocess.  Keeping this layer free of
global state makes it possible to unit-test the analysis code without an
EasyEDA installation, and makes every failure explicit (session died, timeout,
bad envelope) instead of silently returning empty data.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

from .util import ReviewError, ensure_dir, last_envelope, now_iso, write_json

DEFAULT_NAMES = (
    "lceda-pro",
    "easyeda-pro",
    "lceda-pro.exe",
    "easyeda-pro.exe",
    "lceda",
    "easyeda",
)


def find_cli(explicit: Optional[str] = None) -> str:
    if explicit:
        path = shutil.which(explicit) or (explicit if Path(explicit).exists() else None)
        if path:
            return path
        raise ReviewError(f"找不到 EasyEDA CLI：{explicit}")
    env = os.environ.get("LCEDA_CLI") or os.environ.get("EASYEDA_CLI")
    if env:
        return find_cli(env)
    for name in DEFAULT_NAMES:
        path = shutil.which(name)
        if path:
            return path
    # Common mainland / overseas install locations.
    candidates = [
        "/opt/apps/lceda-pro/lceda-pro",
        "/opt/apps/easyeda-pro/easyeda-pro",
        "/Applications/EasyEDA Pro.app/Contents/MacOS/EasyEDA Pro",
        "/Applications/LCEDA Pro.app/Contents/MacOS/LCEDA Pro",
        str(Path.home() / "AppData/Local/Programs/lceda-pro/lceda-pro.exe"),
    ]
    for path in candidates:
        if Path(path).exists():
            return path
    raise ReviewError(
        "找不到 EasyEDA Pro / JLCEDA Pro CLI。请先安装并打开一次客户端，"
        "或设置 LCEDA_CLI=/path/to/lceda-pro。"
    )


def render_js(template: str, **values: Any) -> str:
    """Substitute __NAME__ placeholders without touching JS braces."""
    out = template
    for key, value in values.items():
        token = "__" + key.upper() + "__"
        literal = str(value) if isinstance(value, (int, float)) else json.dumps(str(value), ensure_ascii=False)
        out = out.replace(token, literal)
    return out


class Cli:
    def __init__(self, exe: Optional[str] = None, workdir: Optional[str] = None):
        self.exe = find_cli(exe)
        self.workdir = Path(workdir) if workdir else Path(tempfile.mkdtemp(prefix="lceda-cli-"))
        ensure_dir(self.workdir)
        self.log_path = self.workdir / "cli.log"

    # ------------------------------------------------------------------ basics
    def run(self, args: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
        cmd = [self.exe, *args]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=timeout,
                cwd=str(self.workdir),
            )
        except subprocess.TimeoutExpired as exc:
            raise ReviewError(f"CLI 超时（{timeout}s）：{' '.join(cmd)}") from exc
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"\n$ {' '.join(cmd)}\nexit={proc.returncode}\n")
        return proc

    def envelope(self, args: list[str], timeout: int = 120) -> dict:
        proc = self.run(args, timeout=timeout)
        output = (proc.stdout or "") + "\n" + (proc.stderr or "")
        try:
            env = last_envelope(output)
        except ReviewError:
            raise ReviewError(
                f"CLI 调用失败（exit={proc.returncode}）：{' '.join(args)}\n"
                f"输出：{output.strip()[:1200]}"
            ) from None
        if not env.get("ok"):
            err = env.get("error") or env.get("message") or env
            raise ReviewError(f"CLI 返回错误：{err}")
        return env

    def value(self, args: list[str], timeout: int = 120) -> Any:
        return self.envelope(args, timeout=timeout).get("value")

    # ----------------------------------------------------------------- sessions
    def mode(self) -> str:
        try:
            return str(self.value(["mode", "query"], timeout=20).get("mode", "UNKNOWN"))
        except Exception:
            return "UNKNOWN"

    def require_online(self) -> str:
        """Online-only policy: never edit a local offline copy implicitly."""
        mode = self.mode()
        if mode.upper() != "ONLINE":
            raise ReviewError(
                f"客户端当前模式为 {mode}。本 skill 只支持在线模式："
                "请在客户端切回在线/登录账号后再运行；不要用离线副本代替用户工程。"
            )
        return mode

    def open_session(self, project_path: Optional[str] = None) -> str:
        args = ["open", "--headless", "true"]
        if project_path:
            args += ["--path", str(Path(project_path).resolve())]
        value = self.value(args, timeout=120)
        sid = (value or {}).get("sessionId") if isinstance(value, dict) else None
        if not sid:
            raise ReviewError(f"打开会话失败：{value}")
        return str(sid)

    def close_session(self, session: str, destroy: bool = False) -> None:
        args = ["session", "close", "--session", session]
        if destroy:
            args += ["--destroy", "true"]
        try:
            self.run(args, timeout=30)
        except Exception:
            pass

    def invoke(self, session: str, code: str, timeout: int = 120000) -> Any:
        """Execute JS in a session and return its `value`.

        The code is written to a temp file and passed with --code-file so that
        quotes/newlines in generated JavaScript never touch a shell.
        """
        ensure_dir(self.workdir)
        path = Path(tempfile.mkstemp(prefix="invoke-", suffix=".js", dir=str(self.workdir))[1])
        path.write_text(code, encoding="utf-8")
        try:
            env = self.envelope(
                ["invoke", "--session", session, "--code-file", str(path), "--timeout", str(timeout)],
                timeout=max(60, int(timeout / 1000) + 30),
            )
        finally:
            try:
                path.unlink()
            except OSError:
                pass
        return env.get("value")

    # --------------------------------------------------------------- workflows
    def projects(self) -> dict:
        session = self.open_session()
        try:
            return self.invoke(session, PROJECTS_JS, timeout=90000)
        finally:
            self.close_session(session, destroy=True)

    def export_archive(self, project_uuid: str, out_path: str, file_name: str = "review_export") -> dict:
        session = self.open_session()
        try:
            code = render_js(
                EXPORT_JS,
                uuid=project_uuid,
                out=str(Path(out_path).resolve()),
                name=file_name,
            )
            return self.invoke(session, code, timeout=180000)
        finally:
            self.close_session(session, destroy=True)

    def drc(self, project_uuid: str, doc_uuid: str, kind: str) -> dict:
        session = self.open_session()
        try:
            code = render_js(DRC_JS, uuid=project_uuid, doc=doc_uuid, kind=kind)
            return self.invoke(session, code, timeout=120000)
        finally:
            self.close_session(session, destroy=True)

    def netlist(self, project_uuid: str, page_uuid: str) -> dict:
        """Read a page netlist.

        ``sch_Netlist.getNetlist`` is deprecated and returns an empty string on
        pages that are still rendering, so the file API is tried first and both
        are retried.  The result always carries ``ready``/``error`` so callers
        can report *why* a page produced nothing.
        """
        session = self.open_session()
        try:
            code = render_js(NETLIST_JS, uuid=project_uuid, doc=page_uuid)
            value = self.invoke(session, code, timeout=180000) or {}
        finally:
            self.close_session(session, destroy=True)
        result = dict(value) if isinstance(value, dict) else {}
        if not result.get("netlist") and result.get("fileBase64"):
            raw = base64.b64decode(result["fileBase64"]).decode("utf-8", errors="replace")
            result["rawText"] = raw
            try:
                result["netlist"] = json.loads(raw)
            except json.JSONDecodeError:
                result.setdefault("error", "网表文件不是 JSON，无法解析")
        if not result.get("netlist"):
            result.setdefault("error", result.get("error") or "网表为空")
        return result

    def screenshot(self, project_uuid: str, doc_uuid: str, out_path: str, width: int = 1600, height: int = 1000) -> dict:
        """Save the editor canvas of one document as an image.

        The editor only answers for a document that is open and rendered, so
        the call zooms to fit, waits, and retries.  ``out_path`` may end in
        ``.webp``; Pillow is used to convert when it is available.
        """
        session = self.open_session()
        try:
            code = render_js(SCREENSHOT_JS, uuid=project_uuid, doc=doc_uuid, w=int(width), h=int(height))
            value = self.invoke(session, code, timeout=180000) or {}
        finally:
            self.close_session(session, destroy=True)
        if not isinstance(value, dict) or not value.get("base64"):
            raise ReviewError(f"没有拿到画布图像：{doc_uuid}（{value if isinstance(value, dict) else value}）")
        blob = base64.b64decode(value["base64"])
        target = Path(out_path)
        ensure_dir(target.parent)
        if target.suffix.lower() == ".webp":
            try:
                from io import BytesIO

                from PIL import Image  # type: ignore

                image = Image.open(BytesIO(blob)).convert("RGB")
                image.thumbnail((1800, 1800))
                image.save(target, "WEBP", quality=88, method=6)
                return {"path": str(target), "bytes": target.stat().st_size, "source": value.get("type") or "blob"}
            except Exception:  # noqa: BLE001 - fall back to the raw blob
                pass
        target.write_bytes(blob)
        return {"path": str(target), "bytes": target.stat().st_size, "source": value.get("type") or "blob"}


PROJECTS_JS = r"""
const out = [];
let workspaces = [];
for (let i = 0; i < 8; i++) {
  workspaces = await eda.dmt_Workspace.getAllWorkspacesInfo();
  if (workspaces && workspaces.length) break;
  await new Promise(function (r) { setTimeout(r, 300); });
}
// The team cache is filled asynchronously after login; getWorkspaceTree returns
// null until it is ready.  Wait for teams before walking the tree.
for (let i = 0; i < 10; i++) {
  let teams = null;
  try { teams = await eda.dmt_Team.getAllTeamsInfo(); } catch (e) { teams = null; }
  if (teams && teams.length) break;
  await new Promise(function (r) { setTimeout(r, 500); });
}
for (const ws of (workspaces || [])) {
  let tree = null;
  for (let i = 0; i < 15; i++) {
    try { tree = await eda.dmt_Workspace.getWorkspaceTree(ws.uuid); } catch (e) { tree = null; }
    if (tree && tree.teams) break;
    await new Promise(function (r) { setTimeout(r, 500); });
  }
  for (const team of ((tree && tree.teams) || [])) {
    const projects = [];
    const add = function (p, folder) {
      projects.push({
        uuid: p.uuid,
        name: p.friendlyName || p.name || '',
        team: team.name,
        teamUuid: team.uuid,
        workspace: ws.name,
        workspaceUuid: ws.uuid,
        folder: folder || '',
        updated: p.lastModifiedAt || '',
        itemType: p.itemType || 'Project'
      });
    };
    for (const p of (team.projects || [])) add(p, '');
    const walk = function (folder, prefix) {
      for (const p of (folder.projects || [])) add(p, prefix);
      for (const child of (folder.childrenFolders || [])) walk(child, prefix ? prefix + '/' + child.name : child.name);
    };
    for (const f of (team.folders || [])) walk(f, f.name);
    out.push({workspace: ws.name, workspaceUuid: ws.uuid, team: team.name, teamUuid: team.uuid, count: projects.length, projects: projects});
  }
}
return out;
"""

EXPORT_JS = r"""
const uuid = __UUID__;
const out = __OUT__;
const name = __NAME__;
await eda.dmt_Project.openProject(uuid);
await eda.dmt_Project.waitForReady(60000);
const tree = await eda.dmt_Project.getCurrentProjectInfo();
if (!tree) throw new Error('无法读取当前工程信息');
let file = null;
let fileType = 'epro3';
try {
  file = await eda.sys_FileManager.getProjectFile(name, undefined, 'epro3');
} catch (e) {
  fileType = 'epro2';
  file = await eda.sys_FileManager.getProjectFile(name, undefined, 'epro2');
}
if (!file) throw new Error('工程导出失败：getProjectFile 返回空');
let saved = false;
try {
  saved = await eda.sys_FileSystem.saveFileToFileSystem(out, file);
} catch (e) {
  saved = false;
}
let base64 = null;
if (!saved) {
  base64 = await eda.sys_FileSystem.getFileBase64(file);
}
return {
  fileType: file.name && file.name.toLowerCase().endsWith('.epro3') ? 'epro3' : (fileType || 'epro2'),
  name: file.name || '',
  size: file.size || 0,
  saved: !!saved,
  tree: tree,
  base64: base64
};
"""

DRC_JS = r"""
const uuid = __UUID__;
const doc = __DOC__;
const kind = __KIND__;
await eda.dmt_Project.openProject(uuid);
await eda.dmt_Project.waitForReady(60000);
const tab = await eda.dmt_EditorControl.openDocument(doc);
if (!tab) throw new Error('打开文档失败: ' + doc);
const ready = await eda.dmt_EditorControl.waitForDocumentReady(tab, 45000);
const res = kind === 'pcb'
  ? await eda.pcb_Drc.check(false, false, true)
  : await eda.sch_Drc.check(false, false, true);
return { ready: ready, result: res };
"""

NETLIST_JS = r"""
const uuid = __UUID__;
const doc = __DOC__;
await eda.dmt_Project.openProject(uuid);
await eda.dmt_Project.waitForReady(60000);
const tab = await eda.dmt_EditorControl.openDocument(doc);
if (!tab) throw new Error('打开文档失败: ' + doc);
const ready = await eda.dmt_EditorControl.waitForDocumentReady(tab, 45000);
const sleep = function (ms) { return new Promise(function (r) { setTimeout(r, ms); }); };
const blobToBase64 = function (blob) {
  return new Promise(function (res, rej) {
    const fr = new FileReader();
    fr.onload = function () { res(String(fr.result).split(',')[1] || ''); };
    fr.onerror = function () { rej(new Error('读取文件失败')); };
    fr.readAsDataURL(blob);
  });
};
let netlist = null;
let fileBase64 = null;
let fileName = null;
let error = null;
// getNetlist is deprecated and answers with an empty string while the page is
// still rendering, so try the file API first and retry both a few times.
for (let attempt = 0; attempt < 3 && !netlist && !fileBase64; attempt++) {
  if (attempt) await sleep(3000);
  try {
    if (eda.sch_Netlist && eda.sch_Netlist.getNetlistFile) {
      const file = await eda.sch_Netlist.getNetlistFile('JLCEDA');
      if (file) { fileBase64 = await blobToBase64(file); fileName = file.name || 'netlist'; }
    }
  } catch (e) { error = String((e && e.message) || e); }
  if (!fileBase64) {
    try {
      const value = await eda.sch_Netlist.getNetlist('JLCEDA');
      if (value) netlist = value;
    } catch (e) { error = String((e && e.message) || e); }
  }
}
return { ready: ready, netlist: netlist, fileBase64: fileBase64, fileName: fileName, error: error };
"""

SCREENSHOT_JS = r"""
const uuid = __UUID__;
const doc = __DOC__;
await eda.dmt_Project.openProject(uuid);
await eda.dmt_Project.waitForReady(60000);
const tab = await eda.dmt_EditorControl.openDocument(doc);
if (!tab) throw new Error('打开文档失败: ' + doc);
await eda.dmt_EditorControl.waitForDocumentReady(tab, 45000);
const sleep = function (ms) { return new Promise(function (r) { setTimeout(r, ms); }); };
let blob = null;
let error = null;
// The canvas image only exists once the page is rendered and zoomed to fit.
for (let attempt = 0; attempt < 3 && !blob; attempt++) {
  try { await eda.dmt_EditorControl.zoomToAllPrimitives(tab); } catch (e) {}
  await sleep(attempt ? 4000 : 2000);
  try { blob = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(tab); }
  catch (e) { error = String((e && e.message) || e); }
}
if (!blob) throw new Error('没有拿到画布图像: ' + (error || '空'));
const base64 = await new Promise(function (res, rej) {
  const fr = new FileReader();
  fr.onload = function () { res(String(fr.result).split(',')[1] || ''); };
  fr.onerror = function () { rej(new Error('读取画布图像失败')); };
  fr.readAsDataURL(blob);
});
return { base64: base64, size: blob.size || 0, type: blob.type || '' };
"""