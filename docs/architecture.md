# 流水线与数据模型

```text
用户 ──(1) projects──> CLI ──> 团队/工程列表 ──(2) ask──> 选中工程
                                                   │
                                    (3) prepare    ▼
                     ┌──────────────────────────────────────────┐
                     │ exportProjectFile → project.epro2 (ZIP)  │
                     │  ├─ project2.json / project.json         │
                     │  ├─ <docUuid>.epru  源文档记录流          │
                     │  └─ <docUuid>.webp  每页/PCB 预览          │
                     └──────────────────────────────────────────┘
                                                   │
                     ┌─────────────────────────────▼────────────┐
                     │ 解包 + 解析 .epru → docs / 板 / 页       │
                     │ getNetlist(每板) → 网表                   │
                     │ sch_Drc / pcb_Drc(每页/PCB) → DRC         │
                     └─────────────────────────────┬────────────┘
                                                   │
                                    (4) analyze    ▼
              BoardModel：components ⇄ pins ⇄ nets，BOM 行，事实统计
                                    │
                                    ▼
              规则引擎（电源/复位/strapping/USB/保护/BOM/单点网络…）
                                    │
                                    ▼
              candidates[]：severity_hint + evidence + confidence + fix
                                    │
                    (6)(7) dashboard.html + selection.json
                                    │
                          (8) fix → fix-plan.md/json
                                    │  Agent 用 Source API 改工程
                                    ▼
                         重新 prepare → review-*-after
                                    │
                          (9) compare → diff.json + 拼图
```

## 关键数据

### `raw/tree.json`

`dmt_Project.getCurrentProjectInfo()` 的原样返回（可能包一层 `value`）：

```json
{"uuid":"...","friendlyName":"ESP遥控器","data":[
  {"itemType":"Board","name":"遥控器",
   "schematic":{"page":[{"name":"P1","uuid":"..."}]},
   "pcb":{"name":"PCB1","uuid":"..."}}
]}
```

### `raw/netlists/<board>.json`

`sch_Netlist.getNetlist("JLCEDA")` 的 `netlist` 字段（字符串或对象）解析后的裸网表：

- `components`: `{designator: {part, device, value, supplier, footprint, pins:[...]}}`
- 引脚既可能出现在 `components[*].pins`，也可能只在 `nets[*]` 里；`BoardModel.all_pins()` 合并两处。

### `candidates.json`

```json
{
  "id": "cand-007",
  "severity_hint": "high",
  "category": "充电",
  "title": "U8 的 TEMP 直接接地",
  "detail": "...",
  "evidence": {"board": "遥控器", "page": "P1", "refs": ["U8"]},
  "refs": ["U8"],
  "confidence": "medium",
  "needs_review": true,
  "suggested_fix": "...",
  "verification": "..."
}
```

`severity_hint` 只是提示；最终分级由审查者结合手册确认，可在 dashboard 中调整展示优先级。

## 模块职责

| 模块 | 职责 | 不负责 |
| --- | --- | --- |
| `cli.py` | 检测可执行文件、开会话、重试、invoke、导出/DRC/网表/截图 | 业务判断 |
| `epro.py` | ZIP 解包、`.epru` 记录流解析、文档统计、manifest、预览图映射 | 电路规则 |
| `analyze.py` | 网表建模、规则、分级、BOM、facts/candidates | 生成 HTML |
| `dashboard.py` | 自包含 HTML、严重度筛选、勾选、本地服务写回 | 改工程 |
| `compare.py` | 前后图像拼图、候选 diff（resolved/remaining/introduced） | 判定“修得对不对” |

## `.epru` 记录流

`.epru` 是拼接的 JSON 记录（记录间以 `|` 分隔），不是单个 JSON。解析方式：

```python
decoder = json.JSONDecoder()
idx = 0
while idx < len(text):
    while idx < len(text) and text[idx].isspace() or text[idx] == "|":
        idx += 1
    obj, end = decoder.raw_decode(text, idx)
    ...
```

记录类型包括 `DOCHEAD`、`COMPONENT`、`WIRE`、`ATTR`、`NETLABEL` 等；`DOCHEAD.uuid` 用来和预览图 `<uuid>.webp` 对应。

## 为什么网表按“板”取

`getNetlist` 返回的是**整个板**的网表，不是当前页。多板工程必须逐板打开一页再取，否则会把另一块板的器件算进来。
`prepare` 用每板第一页作为入口，`index.json` 记录页 uuid 与器件数，便于复算。