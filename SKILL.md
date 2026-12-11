---
name: lceda-project-review
description: >-
  审查并改进嘉立创EDA专业版（JLCEDA Pro / EasyEDA Pro）工程：列出账号工程、
  导出 .epro2/.epro3、解析板/页/网表/BOM/DRC，结合芯片数据手册与开源参考做
  原理图与 PCB 审查，按严重程度分级，用可勾选的本地 dashboard 汇总问题，
  生成修改计划并在修改后输出前后对比图。触发词：立创EDA审查、工程审查、
  PCB审查、原理图审查、lceda review、EasyEDA review、检查我的板子、
  帮我看看这个工程、改板、DRC 分析。
  本 skill 依赖 easyeda-cli；CLI 命令与 API 以已安装客户端的 --help/doc 为准。
---

# 立创EDA工程自动审查与改进

把一次“看板子 → 找问题 → 分级 → 勾选 → 改 → 证明改好了”的完整流程固化成可复现的命令序列。
所有结论必须能落到 **工程数据 + 数据手册 + 可复核的截图/网表** 上；不确定就标不确定，禁止编造引脚、器件或“已修复”。

## 适用边界

- 本 skill 只通过 `lceda-pro` / `easyeda-pro` 内置 CLI 操作客户端；不直接改二进制工程文件。
- 需要“读派生结果”（网表、DRC）时，必须先打开文档并等待就绪（`waitForDocumentReady`），否则会读到上一份文档的缓存。
- 修改电路属于高风险操作：**先备份、先说明、一次只改一类问题、改完必须重新导出验证**。
- 本 skill 只走**全在线模式**：任何修改都在用户确认后直接作用于账号内工程并保存；不创建、不修改离线副本，也不把本地副本当作交付物。
- 数据手册优先于本 skill 的任何经验规则；规则与手册冲突时，以手册为准，并把冲突写进报告。

## 环境与前置检查

```bash
SKILL_DIR="<本 skill 目录>"          # 含 scripts/lceda_review.py
CLI_BIN="$(command -v lceda-pro || command -v easyeda-pro)"
$SKILL_DIR/scripts/lceda_review.py detect
```

`detect` 会输出 CLI 路径、版本、当前模式、`doctor` 结果。**必须为 `ONLINE`**。若为 `OFFLINE`/`HALF_OFFLINE`：

1. 停止流程，明确告知用户“需要先在客户端切回在线/登录账号”；CLI 的 `mode switch` 不能切到 online（online 固定），只能由用户操作。
2. 不要运行 `projects`/`prepare`，不要改用离线副本或示例工程。
3. 注意：`projects`、`prepare`、`export`、`drc` 已内置在线检查，离线时会直接报错。

运行脚本时的 Python 约束：

- 从 skill 目录或任意 **非 DSH 工作区根目录** 运行；DSH 工作区根目录的 `types.py` 会遮蔽标准库。
- 只用 Python 标准库 + Pillow（`report`/`compare` 需要 Pillow）；缺 Pillow 时先 `pip install pillow`。

## 9 步工作流

### 1. 没有 .epro3/.epro2 时，先列工程

```bash
$SKILL_DIR/scripts/lceda_review.py projects --json
```

- 输出是 `{teams:[{name,projects:[{uuid,name,updated}]}]}`。
- 把工程按“名称 / 团队 / 最近修改”整理成表给用户看；不要只给 uuid。
- 工程多时按最近修改排序，最多先展示 20 个，并说明可以继续翻。

### 2. 询问要审查哪个工程

用 `ask_user_question` 提一个单选问题，选项来自上一步的真实工程名；用户给出名称或 uuid 都接受。
名称必须唯一匹配；重名时要求用户给 uuid，不要猜。

### 3. 获取工程文件并落地

```bash
$SKILL_DIR/scripts/lceda_review.py prepare --project "<uuid 或唯一名称>" --workdir review-<slug>
```

`prepare` 内部完成：导出归档 → 解包 → 工程树 → 每板网表 → 每板 PCB/SCH DRC → 静态分析。
已有归档时用：

```bash
$SKILL_DIR/scripts/lceda_review.py import --archive project.epro2 --tree tree.json --workdir review-<slug>
```

注意：

- 当前 4.1.x 的 `exportProjectFile` 只接受 `fileType: "epro2"|"epro"`；若你的客户端已支持 `"epro3"`，`export` 会自动把文件存成 `.epro3`。不要假设一定拿得到 `.epro3`。
- 归档是 ZIP：`project.json`/`project2.json` + `.epru` 文档流 + 平铺在根目录的 `<docUuid>.webp` 预览图。
- 导出可能因登录/网络失败；失败就停下来说明原因，不要用旧数据继续。

### 4. 先看架构，再做针对性检索

```bash
$SKILL_DIR/scripts/lceda_review.py analyze --workdir review-<slug>
```

产物：

- `raw/tree.json`：board → schematic.page[] + pcb，一板多页要按页看。
- `manifest.json`：每页/每 PCB 的预览图、文档大小、`documents` 类型统计。
- `raw/netlists/<board>.json`：完整网表（不是单页）。
- `raw/drc/<board>-{sch,pcb}.json`：DRC 原始结果。
- `bom/<board>-bom.csv`：BOM 初稿。
- `facts.json` / `candidates.json`：结构化事实与候选问题。

先写一段“架构摘要”再检索：板数、每板页数、主控/电源/接口/驱动/无线模块、供电域、地分割、连接器、对外接口。
检索顺序（用 `web_search` / `web_fetch`，优先厂商原始 PDF）：

1. 主控与关键 IC 的 **官方数据手册 / 硬件设计指南 / 应用笔记**（ESP32-S3、充电 IC、DCDC、CAN 收发器、电量计等）。
2. 厂商 Errata / 设计检查清单（strapping 引脚、上电时序、EN/BOOT、USB、ADC 输入范围）。
3. 立创开源平台/开源硬件中 **同型号或同拓扑** 的已量产参考设计（只作交叉验证，不当作规范）。
4. 连接器、保护器件、EMC 的器件手册。

把用到的资料写进 `sources.md`：标题、厂商、URL、版本/日期、支撑了哪条结论。**没有来源的结论只能标“经验判断/待确认”，不能标“确定”。**

### 5. 分级：P0 / P1 / P2（对应 high / medium / low）

分级标准（按“会不会坏/会不会不能量产”而非“改起来难不难”）：

- **high（P0，必须改）**：功能可能完全失效、充电/供电/复位/启动不可靠、器件超规格、短路/反接/过压风险、手册明确禁止的接法、批量生产必然失败。
- **medium（P1，应改）**：影响可靠性/良率/可制造性，或明确违反手册推荐但通常还能工作（缺 RC、缺 ESD、strapping 被按键占用、BOM 缺料号、单点网络、ADC 无滤波）。
- **low（P2，建议改）**：可测试性、可维护性、命名/注释、保护余量、成本与布局优化。

每条问题必须含：

```json
{
  "id": "cand-007",
  "severity_hint": "high",
  "category": "充电",
  "title": "U8 的 TEMP 直接接地",
  "detail": "为什么是问题 + 触发条件 + 可能后果",
  "evidence": {"board": "遥控器", "page": "P1", "refs": ["U8"], "datasheet": "https://..."},
  "refs": ["U8"],
  "confidence": "high|medium|low",
  "needs_review": true,
  "suggested_fix": "可执行的动作",
  "verification": "怎么验证（网表/DRC/测量/手册条款）"
}
```

规则命中 ≠ 结论。凡 `needs_review` 或 confidence 非 high 的，必须在报告里用“需按手册确认”措辞。

### 6. 先给最需要改的图，其余问题问用户

```bash
$SKILL_DIR/scripts/lceda_review.py report --workdir review-<slug>          # 生成 report.html
$SKILL_DIR/scripts/lceda_review.py report --workdir review-<slug> --serve --open
```

- 报告中每项带原理图定位（页 + 红框）和严重度；先展示 **P0 + 最严重的 1–3 个 P1** 的截图/定位。
- 其余问题不要一次性倾倒：先给数量与分类摘要，再用 `ask_user_question` 问“是否展开全部/只看 P0/按类别看”。
- `--serve` 会在 `127.0.0.1:8765` 起本地服务；页面里的勾选通过 `POST /api/selection` 写回 `selection.json`。若端口占用，换 `--port`。
- 只打开本地文件（file://）时无法写回，页面会退化为“下载 selection.json”；此时让用户把文件放回 workdir。

### 7. 让用户图形化多选

页面左侧支持：按严重度筛选、全选/清空、逐项勾选；右侧显示证据、建议动作、验证方式、原理图定位。
用户确认后，`selection.json` 形如 `{"ids":["cand-007","cand-001"],"savedAt":"..."}`。

### 8. 生成修改计划并执行

```bash
$SKILL_DIR/scripts/lceda_review.py fix --workdir review-<slug>
# 或显式指定：fix --workdir review-<slug> --ids cand-007,cand-001
```

`fix` 产出 `fix-plan.json` / `fix-plan.md`：按严重度排序、按板分组，逐项写“对象/原因/动作/验证”。
执行修改时：

1. **先备份**：用 `export` 把改前归档写到 `backup/<timestamp>/project.epro2`；记录工程 uuid。备份用于回滚，不是让 agent 去改副本。
2. 用户逐项确认后，直接对**当前打开的本工程**执行 Source API 修改（`sch_SourcePrimitiveComponent` / `sch_SourceWire` / `sch_SourceNetLabel` 等）；PCB 改动先确认封装/网络同步。改完调用 `SYS_FileManager.saveFile` 保存到账号工程，再导出复核。
3. 一次只处理一个主题（例如“只补 EN RC”），保存并 `analyze`，确认没有引入新候选，再做下一项。
4. 每项都写“改了什么、为什么、依据哪份手册/哪一页”。
5. 需要新增器件时，优先从工程已有库/立创库选同封装、同参数的料号；不要凭记忆写 LCSC 编号，必须查证。
6. 改完重新 `prepare`/`export`，得到 `review-<slug>-after/`。

**禁止**：把工程另存或复制成离线副本再改；用离线模式演示冒充“已改用户工程”。用户未确认的项不得写入。

若用户只要“审查报告”不要改，跳过本步，但要在报告里保留 `fix-plan` 作为建议。

### 9. 前后对比并证明

```bash
$SKILL_DIR/scripts/lceda_review.py compare \
  --before review-<slug> --after review-<slug>-after \
  --out review-<slug>-after/compare --title "第 N 轮修改前后"
```

- 生成逐页/逐 PCB 的 BEFORE/AFTER 拼图（红/绿框）和 `diff.json`：
  `resolved`（已解决）、`remaining`（仍存在）、`introduced`（新引入）。
- 先展示“已解决”的图和对应条目；再展示“仍存在/新引入”，不要隐藏回归。
- 图片有变化但问题数没变，要解释是“图形/布局变化”还是“判定变化”。
- 然后回到第 5 步，进入下一轮，直到用户确认或没有 P0/P1。

## 常用命令速查

```bash
scripts/lceda_review.py detect
scripts/lceda_review.py projects --json
scripts/lceda_review.py prepare  --project "<uuid|name>" --workdir review-x
scripts/lceda_review.py export   --project "<uuid|name>" --workdir review-x   # 只导出+解包
scripts/lceda_review.py import   --archive x.epro2 --tree tree.json --workdir review-x
scripts/lceda_review.py analyze  --workdir review-x
scripts/lceda_review.py report   --workdir review-x [--serve --port 8765 --open]
scripts/lceda_review.py fix      --workdir review-x [--ids a,b]
scripts/lceda_review.py compare  --before review-x --after review-x-after --out review-x-after/compare
scripts/lceda_review.py netlist  --project "<uuid>" --page "<page uuid>" --workdir review-x
scripts/lceda_review.py drc      --project "<uuid>" --doc "<doc uuid>" --kind sch|pcb --workdir review-x
```

## 关键 API 片段（执行修改时用）

先开一个 CLI 会话，再用 `invoke --code-file` 跑 JS；不要在 `--code` 里塞大段 base64（上限 1 MiB）。

```js
// 读取整板网表（先打开任意一页，再等文档就绪）
const t = await eda.dmt_EditorControl.openDocument("<pageUuid>");
await eda.dmt_EditorControl.waitForDocumentReady(t, 45000);
// getNetlist 已废弃，页面没渲染完时会返回空串；优先用文件接口，失败再回退并重试
const file = await eda.sch_Netlist.getNetlistFile("JLCEDA");   // File
const n = file ? null : await eda.sch_Netlist.getNetlist("JLCEDA");
return {ready: true, netlist: n, file: file ? file.name : null}; // 注意：返回整板，不是当前页
```

```js
// 原理图 DRC（严格模式）
const r = await eda.sch_Drc.check(true, false, true);
return r;
```

```js
// 导出工程（4.1.x 仅 epro/epro2；支持 epro3 的版本再传 epro3）
const f = await eda.sys_FileManager.exportProjectFile("<uuid>", "epro2");
const b64 = await eda.sys_FileSystem.getFileBase64(f);
return {name: f.name, size: f.size, base64: b64};
```

```js
// 文档预览图：只有打开并渲染好的文档才有画布图像，所以先缩放到全部图元再取图
const t = await eda.dmt_EditorControl.openDocument("<docUuid>");
await eda.dmt_EditorControl.waitForDocumentReady(t, 45000);
await eda.dmt_EditorControl.zoomToAllPrimitives(t);
await new Promise(r => setTimeout(r, 2000));
const blob = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(t); // Blob(image/png)
// 回传前转 base64（1 MiB 上限内），Python 侧用 Pillow 落成 .webp
const fr = new FileReader();
const b64 = await new Promise((res, rej) => { fr.onload = () => res(fr.result.split(",")[1]); fr.onerror = rej; fr.readAsDataURL(blob); });
return {base64: b64, size: blob.size, type: blob.type};
```

## 常见坑（按出现频率）

1. **`open` 请求 60s 超时**：空会话实测也可能 20s+；`projects` 偶发 `REQUEST_TIMEOUT`。脚本已内置重试；手工调用时失败就重试一次，不要立刻判定没登录。
2. **没有 `eda.dmt_Team.getAllTeams`**：用 `getAllTeamsInfo` / `getAllInvolvedTeamInfo` / `getCurrentTeamInfo`；`getAllTeamsInfo` 登录后首次约 2–3 秒才填充，`getWorkspaceTree` 在此之前返回 null。`projects` 已内置等待与重试，手工调用要循环等待。
3. **模式非 ONLINE**：云端工程列表不可用；不要用本地目录/示例凑数。让用户切回在线后重跑，本 skill 不提供离线审查分支。
4. **DSH 工作区根目录跑 Python**：`types.py` 遮蔽标准库，报 `GenericAlias`；换 cwd。
5. **`doc api` 用法**：`--class-name X --method-name Y`；不要用 `--class X`/`--surface` 把整个 API 表拉进上下文。
6. **网表按板不按页**：同一板任一页返回整板网表；多板工程要逐板取。
7. **DRC 结果结构因版本而异**：先看 `value.ok`/`value.res`，再归一化；空 `res` 不等于没问题，可能是未就绪。
8. **图片在归档根目录**：`IMAGE/` 可能为空，按 `<docUuid>.webp` 回退查找。
9. **`saveFile` 会弹保存框**：自动化用 `saveFileToFileSystem(uri, file, fileName)`。
10. **图片坐标**：原理图坐标随页面原点/图幅变化，dashboard 按该页器件 bbox 归一化；不要再用固定 1500×1000。
11. **新客户端导出的是"扁平归档"**：`.epro3` 里是 `project.json`（工程树 + 器件库）+ 每文档一个 JSON-lines 记录流（`*.esch`/`*.epcb`/`*.esym`/`*.efoo`），没有旧的 `project2.json`/`.epru`。用 `import --archive … --tree …` 走 `lrlib/flat.py` 解析；**图页文件按 `<页 id>.esch` 命名而不是 uuid**，所以多板工程的同名页会互相覆盖——脚本会给出警告，此时以 PCB 的 `PAD_NET` 补回缺失页的网络。
12. **PCB 记录名**：`LINE` 才是走线（不是 `TRACK`），字段 4 是层 id（1=TOP、2=BOTTOM、15=Inner1、16=Inner2），字段 9 是线宽；`VIA` 的字段 5/6 是坐标、7 是孔径、8 是外径；`FILL`/`POUR` 是铺铜；坐标与尺寸单位是 **mil**。
13. **`getNetlist` 已废弃**：页面未渲染完时返回空串甚至抛"网表为空"；`Cli.netlist` 已改为先 `getNetlistFile`、失败回退、各重试 3 次，并在 `error`/`ready` 里说明原因。
14. **预览图只能取到已渲染的画布**：`getCurrentRenderedAreaImage` 对没打开/没渲染完的文档返回空；`Cli.screenshot` 已内置 `zoomToAllPrimitives` + 等待 + 3 次重试，仍失败时**不要中断审查**，按缺图继续并在报告里说明。
15. **`import` 只回摘要**：扁平归档的 manifest 里带整板引脚/网络/器件，直接打印会刷屏；`_board_digest` 只回页名与 PCB uuid。
16. **规则引擎输出只是提示，且已按板聚合**：同类 DRC 违规（同 errorType+errorObjType+rule）合成 1 条并带 `evidence.count`/`samples`；
    单点网络、悬空电源/复位脚、散热焊盘未接地也各自聚合成 1 条（数量多时降级并标 `needs_review`，因为成片出现更可能是
    原理图网络标签与 PCB 网表不一致）。**不要把引擎条目原样当结论**：要回网表/手册核实、合并同根因条目、补充数据手册依据。
    参考：本仓库示例里引擎对同一份网表出 34 条提示（15/10/9），agent 复审后整理成 46 条分级结论。

## 产物结构

```
review-<slug>/
  raw/project.epro2|epro3     # 原始归档（备份用）
  raw/tree.json               # 工程树
  raw/netlists/*.json         # 每板网表 + index.json
  raw/drc/*.json              # DRC 原始结果
  images/                     # 每页/每 PCB 预览图
  manifest.json               # 图与文档映射
  facts.json / candidates.json
  bom/*.csv
  report.html                 # 可勾选总览
  selection.json              # 用户选择
  fix-plan.{json,md}          # 修改计划
  sources.md                  # 资料出处（由 agent 维护）
```

## 验收清单

- [ ] 工程来自用户确认的 uuid/名称，不是示例或猜测。
- [ ] 架构摘要覆盖所有板、所有页、PCB。
- [ ] 每条问题有证据（网表/坐标/手册条款）与 confidence。
- [ ] P0 全部有数据手册或明确设计规范支撑；无来源的标“待确认”。
- [ ] dashboard 能勾选并写回 `selection.json`。
- [ ] 客户端为 ONLINE；修改前有导出备份；每轮只改一类问题。
- [ ] 修改已用 `saveFile` 保存进账号工程，而不是离线副本。
- [ ] 修改后有重新导出的网表/DRC/截图，`compare` 显示 resolved/remaining/introduced。
- [ ] 最终报告明确“已解决/仍存在/新增/未验证”，不夸大。