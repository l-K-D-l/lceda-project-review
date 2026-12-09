"""Static, self-contained review dashboard.

The dashboard is intentionally a single HTML file plus the exported preview
images: it works from file:// (for a quick look) and from the built-in server
(for writing the user's selection back to the work directory).
"""
from __future__ import annotations

import json
import mimetypes
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

from .util import ensure_dir, read_json, write_json

SEVERITIES = ["high", "medium", "low"]
SEVERITY_LABEL = {"high": "严重", "medium": "中等", "low": "轻微"}
SEVERITY_COLOR = {"high": "#d92d20", "medium": "#dc6803", "low": "#039855"}


def _safe_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _load_pages(workdir: Path) -> dict[str, list[dict]]:
    pages: dict[str, list[dict]] = {}
    for path in (workdir / "schematic_pages").glob("*.json"):
        data = read_json(path, default=[]) or []
        if isinstance(data, dict):
            data = data.get("components") or []
        pages[path.stem] = data if isinstance(data, list) else []
    return pages


def _find_page(candidate: dict, manifest: dict, pages: dict[str, list[dict]]) -> Optional[dict]:
    board_name = (candidate.get("evidence") or {}).get("board") or ""
    board = next((b for b in manifest.get("boards", []) if b.get("name") == board_name), None)
    if not board:
        return None
    refs = set(str(r) for r in (candidate.get("refs") or []))
    best = None
    best_score = 0
    for page in board.get("schematics", []):
        comps = pages.get(page.get("uuid") or "", [])
        by_des = {c.get("designator"): c for c in comps}
        score = sum(1 for r in refs if r in by_des)
        if score > best_score:
            best, best_score = page, score
    if not best:
        # fall back to the first page for connectivity issues that only name a net
        pages_list = board.get("schematics", [])
        best = pages_list[0] if pages_list else None
    if not best:
        return None
    comps = pages.get(best.get("uuid") or "", [])
    by_des = {c.get("designator"): c for c in comps}

    # Canvas coordinates have no fixed origin or scale: each page can be drawn
    # anywhere on the sheet, and y grows upward.  Normalise against the page's
    # own component bounding box instead of assuming a 1500x1000 sheet.
    xs = [float(c["x"]) for c in comps if isinstance(c.get("x"), (int, float))]
    ys = [float(c["y"]) for c in comps if isinstance(c.get("y"), (int, float))]
    if xs and ys and max(xs) > min(xs) and max(ys) > min(ys):
        x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
        pad_x, pad_y = (x1 - x0) * 0.08, (y1 - y0) * 0.08
        x0, x1, y0, y1 = x0 - pad_x, x1 + pad_x, y0 - pad_y, y1 + pad_y
    else:
        x0, x1, y0, y1 = 0.0, 1500.0, 0.0, 1000.0

    markers = []
    for ref in (candidate.get("refs") or []):
        comp = by_des.get(ref)
        if not comp:
            continue
        x, y = comp.get("x"), comp.get("y")
        if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            continue
        left = max(1.5, min(98.5, ((float(x) - x0) / (x1 - x0)) * 100.0))
        top = max(1.5, min(98.5, ((y1 - float(y)) / (y1 - y0)) * 100.0))
        markers.append({"ref": ref, "left": round(left, 2), "top": round(top, 2)})
    return {
        "board": board_name,
        "page": best.get("name"),
        "image": best.get("image"),
        "markers": markers,
    }


def _build_payload(workdir: Path) -> dict:
    manifest = read_json(workdir / "manifest.json", default={}) or {}
    candidates = read_json(workdir / "candidates.json", default=[]) or []
    facts = read_json(workdir / "facts.json", default={}) or {}
    pages = _load_pages(workdir)

    for board in manifest.get("boards", []):
        for doc in list(board.get("schematics", [])) + ([board.get("pcb")] if board.get("pcb") else []):
            image = doc.get("image")
            if image:
                name = Path(image).name
                if (workdir / "images" / name).exists():
                    doc["image"] = "images/" + name

    for cand in candidates:
        sev = cand.get("severity_hint") or "low"
        cand["severity"] = sev if sev in SEVERITIES else "low"
        cand["severity_label"] = SEVERITY_LABEL[cand["severity"]]
        loc = _find_page(cand, manifest, pages)
        cand["location"] = loc

    counts = {s: sum(1 for c in candidates if c["severity"] == s) for s in SEVERITIES}
    project = read_json(workdir / "raw" / "project.json", default={}) or {}
    return {
        "generated_at": facts.get("generated_at"),
        "project": {
            "title": project.get("title") or project.get("name") or "未命名工程",
            "uuid": project.get("uuid") or "",
            "boards": [b.get("name") for b in manifest.get("boards", [])],
        },
        "counts": counts,
        "candidates": candidates,
        "facts": facts.get("summary") or {},
        "boards": manifest.get("boards", []),
    }


INDEX_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>立创EDA 工程审查</title>
<style>
:root{--bg:#f6f7f9;--panel:#fff;--line:#e4e7ec;--text:#101828;--muted:#667085;--brand:#0b5fff}
*{box-sizing:border-box}
body{margin:0;font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;color:var(--text);background:var(--bg)}
header{display:flex;align-items:center;gap:16px;padding:14px 22px;background:#fff;border-bottom:1px solid var(--line);position:sticky;top:0;z-index:5}
header h1{font-size:18px;margin:0}
header .meta{color:var(--muted);font-size:12px}
.badges{display:flex;gap:8px;margin-left:auto;flex-wrap:wrap}
.badge{padding:2px 9px;border-radius:99px;color:#fff;font-size:12px;font-weight:600}
main{display:grid;grid-template-columns:420px 1fr;gap:0;min-height:calc(100vh - 64px)}
#list{border-right:1px solid var(--line);background:#fff;padding:12px;overflow:auto;max-height:calc(100vh - 64px)}
#detail{padding:18px 22px;overflow:auto;max-height:calc(100vh - 64px)}
.toolbar{display:flex;gap:8px;align-items:center;margin-bottom:10px;flex-wrap:wrap}
button{cursor:pointer;border:1px solid var(--line);background:#fff;border-radius:8px;padding:6px 10px;font-size:13px}
button.primary{background:var(--brand);border-color:var(--brand);color:#fff}
button:disabled{opacity:.5;cursor:not-allowed}
.issue{display:flex;gap:10px;padding:10px;border:1px solid var(--line);border-radius:10px;margin-bottom:8px;cursor:pointer;background:#fff}
.issue.sel{border-color:var(--brand);box-shadow:0 0 0 2px rgba(11,95,255,.12)}
.issue.hidden{display:none}
.issue input{margin-top:3px}
.issue .t{font-weight:600;font-size:13px}
.issue .s{color:var(--muted);font-size:12px;margin-top:2px}
.dot{width:8px;height:8px;border-radius:50%;display:inline-block;margin-right:6px}
.detail-head{display:flex;gap:10px;align-items:flex-start}
h2{font-size:17px;margin:0 0 6px}
.detail-meta{color:var(--muted);font-size:12px;margin-bottom:12px}
.grid{display:grid;grid-template-columns:1fr;gap:14px}
.card{border:1px solid var(--line);border-radius:12px;background:#fff;padding:14px}
.card h3{margin:0 0 8px;font-size:13px;color:var(--muted);font-weight:600;text-transform:uppercase;letter-spacing:.04em}
.kv{display:grid;grid-template-columns:110px 1fr;gap:6px 12px;font-size:13px}
.kv div:nth-child(odd){color:var(--muted)}
pre{white-space:pre-wrap;word-break:break-word;margin:0;font-size:12px;color:#344054;background:#f9fafb;border-radius:8px;padding:10px}
.image-wrap{position:relative;background:#fff;border:1px solid var(--line);border-radius:12px;overflow:hidden}
.image-wrap img{display:block;width:100%;height:auto}
.marker{position:absolute;transform:translate(-50%,-50%);min-width:24px;height:24px;border-radius:99px;background:#d92d20;color:#fff;display:flex;align-items:center;justify-content:center;font-size:12px;font-weight:700;border:2px solid #fff;box-shadow:0 2px 6px rgba(0,0,0,.25);cursor:pointer}
.marker.med{background:#dc6803}.marker.low{background:#039855}
.hint{color:var(--muted);font-size:12px}
.tabs{display:flex;gap:8px;margin:10px 0}
.tabs button{background:transparent}
.tabs button.on{border-color:var(--brand);color:var(--brand)}
.empty{padding:40px;text-align:center;color:var(--muted)}
@media(max-width:1000px){main{grid-template-columns:1fr}#list{max-height:45vh;border-right:0;border-bottom:1px solid var(--line)}}
</style>
</head>
<body>
<header>
  <div><h1 id="title">工程审查</h1><div class="meta" id="meta"></div></div>
  <div class="badges" id="badges"></div>
</header>
<main>
  <section id="list">
    <div class="toolbar">
      <label class="hint"><input type="checkbox" id="checkAll"> 全选</label>
      <button id="selNone">清空</button>
      <button id="selHigh">只看严重</button>
      <span class="hint" id="selInfo">已选 0 项</span>
    </div>
    <div id="issues"></div>
  </section>
  <section id="detail"><div class="empty">从左侧选择一个审查项查看详情与原理图定位</div></section>
</main>
<script>
const DATA = __DATA__;
const state = {current:null, selected:new Set(), filter:'all'};
const $ = (id)=>document.getElementById(id);
function sevClass(s){return s==='medium'?'med':(s==='low'?'low':'')}
function esc(s){return String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
function renderHeader(){
  $('title').textContent = DATA.project.title + ' · 工程审查';
  $('meta').textContent = (DATA.project.boards||[]).join(' / ') + ' · ' + (DATA.candidates.length) + ' 个审查项';
  $('badges').innerHTML = ['high','medium','low'].map(s=>`<span class="badge" style="background:${s==='high'?'#d92d20':s==='medium'?'#dc6803':'#039855'}">${s==='high'?'严重':s==='medium'?'中等':'轻微'} ${DATA.counts[s]||0}</span>`).join('');
}
function visible(c){
  if(state.filter==='high') return c.severity==='high';
  return true;
}
function renderList(){
  const box = $('issues'); box.innerHTML='';
  for(const c of DATA.candidates){
    if(!visible(c)) continue;
    const el=document.createElement('div');
    el.className='issue'+(state.current===c.id?' sel':'')+(state.selected.has(c.id)?' chosen':'');
    el.dataset.id=c.id;
    el.innerHTML=`<input type="checkbox" ${state.selected.has(c.id)?'checked':''} aria-label="选择">
      <div style="flex:1">
        <div class="t"><span class="dot" style="background:${c.severity==='high'?'#d92d20':c.severity==='medium'?'#dc6803':'#039855'}"></span>${esc(c.title)}</div>
        <div class="s">${esc((c.evidence&&c.evidence.board)||'')} · ${esc(c.category)} · ${esc(c.id)}</div>
      </div>`;
    el.querySelector('input').addEventListener('click',(ev)=>{ev.stopPropagation();toggle(c.id,ev.target.checked);});
    el.addEventListener('click',()=>{state.current=c.id;render();});
    box.appendChild(el);
  }
  if(!box.children.length) box.innerHTML='<div class="empty">当前筛选下没有问题</div>';
  $('selInfo').textContent = `已选 ${state.selected.size} 项`;
  $('checkAll').checked = DATA.candidates.filter(visible).every(c=>state.selected.has(c.id)) && DATA.candidates.some(visible);
}
function toggle(id,on){
  if(on) state.selected.add(id); else state.selected.delete(id);
  renderList(); renderDetail();
}
function renderDetail(){
  const c = DATA.candidates.find(x=>x.id===state.current);
  if(!c){$('detail').innerHTML='<div class="empty">从左侧选择一个审查项查看详情与原理图定位</div>';return;}
  const loc = c.location;
  let img = '';
  if(loc && loc.image){
    const markers = (loc.markers||[]).map((m,i)=>`<div class="marker ${sevClass(c.severity)}" style="left:${m.left}%;top:${m.top}%" title="${esc(m.ref)}">${i+1}</div>`).join('');
    img = `<div class="card"><h3>原理图定位 · ${esc(loc.board)} / ${esc(loc.page||'')}</h3>
      <div class="image-wrap"><img src="${esc(loc.image)}" alt="原理图">${markers}</div>
      <div class="hint" style="margin-top:8px">标记按原理图坐标估算，用于快速定位；请以编辑器中的实际位置为准。${(loc.markers||[]).length?(' 关联位号：'+loc.markers.map(m=>esc(m.ref)).join('、')):''}</div></div>`;
  } else {
    img = `<div class="card"><h3>图像</h3><div class="hint">该问题没有可定位的元件坐标（可能是整板/制造类问题）。</div></div>`;
  }
  const ev = c.evidence ? `<pre>${esc(JSON.stringify(c.evidence,null,2))}</pre>` : '';
  $('detail').innerHTML = `
    <div class="detail-head"><div style="flex:1">
      <h2>${esc(c.title)}</h2>
      <div class="detail-meta">${esc(c.id)} · ${esc((c.evidence&&c.evidence.board)||'')} · ${esc(c.category)} · 置信度 ${esc(c.confidence)} · 来源 ${esc(c.source)}</div>
    </div>
    <label class="hint"><input type="checkbox" ${state.selected.has(c.id)?'checked':''} id="detSel"> 选中此项</label></div>
    <div class="grid">
      <div class="card"><h3>问题说明</h3><div>${esc(c.detail)}</div></div>
      <div class="card"><h3>建议修改</h3><div>${esc(c.suggested_fix||'—')}</div></div>
      <div class="card"><h3>证据</h3>${ev||'<span class="hint">无</span>'}</div>
      ${img}
    </div>`;
  $('detSel').addEventListener('change',(e)=>toggle(c.id,e.target.checked));
}
function render(){renderHeader();renderList();renderDetail();}
$('checkAll').addEventListener('change',(e)=>{
  for(const c of DATA.candidates){ if(!visible(c)) continue; if(e.target.checked) state.selected.add(c.id); else state.selected.delete(c.id); }
  renderList();renderDetail();
});
$('selNone').addEventListener('click',()=>{state.selected.clear();renderList();renderDetail();});
$('selHigh').addEventListener('click',()=>{state.filter = state.filter==='high'?'all':'high'; renderList();});
$('selHigh').addEventListener('dblclick',()=>{state.filter='all';renderList();});
async function saveSelection(){
  const items = DATA.candidates.filter(c=>state.selected.has(c.id));
  const body = JSON.stringify({selected:items.map(c=>c.id), items:items, savedAt:new Date().toISOString()},null,2);
  try{
    const r = await fetch('/api/selection',{method:'POST',headers:{'Content-Type':'application/json'},body});
    if(r.ok){ alert('已保存选择：'+items.length+' 项。回到对话继续即可。'); return; }
  }catch(e){}
  const a=document.createElement('a');
  a.href=URL.createObjectURL(new Blob([body],{type:'application/json'}));
  a.download='selection.json'; a.click();
  alert('已下载 selection.json（'+items.length+' 项）。请把该文件放回审查工作目录。');
}
const bar=document.createElement('div'); bar.className='toolbar'; bar.style.margin='0 0 12px';
bar.innerHTML='<button class="primary" id="saveSel">保存选择并继续</button><span class="hint">勾选要修改的问题，保存后会写入审查工作目录的 selection.json</span>';
$('list').prepend(bar);
$('saveSel').addEventListener('click',saveSelection);
render();
</script>
</body>
</html>
"""


def _write_dashboard(workdir: Path, payload: dict, open_browser: bool, port: int, serve: bool) -> dict:
    html = INDEX_HTML.replace("__DATA__", _safe_json(payload))
    report = workdir / "report.html"
    report.write_text(html, encoding="utf-8")
    result = {"report": str(report), "counts": payload["counts"], "selection": None, "url": None}
    if serve:
        server = _start_server(workdir, port)
        result["url"] = f"http://127.0.0.1:{server.server_port}/report.html"
        result["port"] = server.server_port
        if open_browser:
            threading.Timer(0.4, lambda: webbrowser.open(result["url"])).start()
    elif open_browser:
        webbrowser.open(report.as_uri())
    return result


def _start_server(workdir: Path, port: int) -> ThreadingHTTPServer:
    root = workdir.resolve()

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes, ctype: str = "text/plain; charset=utf-8") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            rel = self.path.split("?", 1)[0].lstrip("/") or "report.html"
            target = (root / rel).resolve()
            if not str(target).startswith(str(root)) or not target.is_file():
                self._send(404, b"not found")
                return
            ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                ctype += "; charset=utf-8"
            self._send(200, target.read_bytes(), ctype)

        def do_POST(self) -> None:  # noqa: N802
            if self.path.split("?", 1)[0] != "/api/selection":
                self._send(404, b"not found")
                return
            length = int(self.headers.get("Content-Length") or 0)
            data = self.rfile.read(min(length, 2_000_000))
            try:
                obj = json.loads(data.decode("utf-8"))
            except Exception:
                self._send(400, b"bad json")
                return
            write_json(root / "selection.json", obj)
            self._send(200, b'{"ok":true}', "application/json; charset=utf-8")

        def log_message(self, fmt: str, *args: Any) -> None:  # quieter
            return

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def build_report(workdir: str, serve: bool = False, port: int = 8765, open_browser: bool = False) -> dict:
    wd = Path(workdir)
    if not (wd / "candidates.json").exists():
        raise FileNotFoundError(f"缺少 {wd / 'candidates.json'}，先运行 prepare 或 analyze")
    payload = _build_payload(wd)
    result = _write_dashboard(wd, payload, open_browser=open_browser, port=port, serve=serve)
    write_json(wd / "dashboard.json", payload)
    return result