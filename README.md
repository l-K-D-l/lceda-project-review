# 立创EDA工程自动审查与改进

> 参赛话题（原样保留）：**#嘉立创EDA AI生态热身赛**

一个面向 [嘉立创EDA专业版 / JLCEDA Pro](https://pro.lceda.cn/)（国际版 EasyEDA Pro）的 AI Agent Skill。
它把“列工程 → 导工程 → 读架构 → 查手册 → 找问题 → 分级 → 图形化勾选 → 改板 → 前后对比”做成一条可复现、
可审计的流水线，而不是让模型凭截图“猜板子”。

仓库：<https://github.com/l-K-D-l/lceda-project-review>

本仓库同时是一个 **DeepSeek Harness Skill**：把整个目录放进 `~/.dsh/skills/lceda-project-review/`，
在会话里说“审查我的立创EDA工程”即可触发。

![审查问题总览](docs/screenshots/report.png)

## 它解决什么问题

| 常见做法 | 本 skill |
| --- | --- |
| 让多模态模型看一张原理图截图，凭印象说“这里可能有问题” | 导出真实工程，读整板网表、BOM、DRC、每页预览图，按网络/引脚/器件逐条核对 |
| 问题不分轻重，一口气列 50 条 | 按“会不会坏 / 能不能量产”分 P0/P1/P2，先给最致命的图，其余让用户决定展开范围 |
| 改完靠嘴说“已修复” | 修改前备份，改后重新导出网表/DRC/截图，输出 resolved / remaining / introduced 和前后对比图 |
| 结论没有出处 | 每条结论绑定网表证据、器件位号、数据手册条款或设计指南；查不到就标“待确认” |

## 功能与 9 步流程

1. **没有工程文件也能开始**：`projects` 通过 CLI 读取当前账号的团队/工程列表。
2. **询问审查对象**：把真实工程名做成选项，重名时要求 uuid，不猜。
3. **获取工程**：`prepare` 导出 `.epro2`（客户端支持时 `.epro3`）、解包、保存工程树。
4. **总体架构分析 + 定向检索**：板/页/PCB、主控/电源/接口/驱动；按器件型号检索官方数据手册、硬件设计指南、立创开源平台参考设计。
5. **问题分级**：P0（high，必须改）/ P1（medium，应改）/ P2（low，建议改）；每条带证据、置信度、验证方法。
6. **先图后问**：dashboard 展示 P0 与最严重 P1 的原理图定位；其余问题先给摘要，再问用户是否展开。
7. **图形化多选**：本地网页按严重度筛选、全选/清空、逐项勾选，选择写回 `selection.json`。
8. **生成修改计划并执行**：`fix` 输出按严重度排序的修复单；Agent 用 CLI Source API 改原理图/PCB，一次一类、改完即验。
9. **修改前后对比**：`compare` 输出逐页 BEFORE/AFTER 拼图 + 已解决/仍存在/新引入清单；然后回到第 5 步进入下一轮。

## 快速开始

### 依赖

- 已安装并登录 **嘉立创EDA专业版**（内置 CLI：`lceda-pro`，国际版为 `easyeda-pro`）
- Python 3.10+，`Pillow`（生成总览与对比图）
- 可选：`pytest`（跑测试）

### 安装为 DSH skill

```bash
git clone <this-repo> ~/.dsh/skills/lceda-project-review
# 或直接把本目录复制到 ~/.dsh/skills/lceda-project-review
```

重启 DSH 会话，确认 skill 列表里出现 `lceda-project-review`。

### 命令行直接使用

```bash
cd ~/.dsh/skills/lceda-project-review

./scripts/lceda_review.py detect
./scripts/lceda_review.py projects --json

# 一键：导出 + 网表 + 每页 DRC + 静态审查
./scripts/lceda_review.py prepare --project "ESP遥控器" --workdir review-esp

# 可勾选总览（浏览器打开 http://127.0.0.1:8765）
./scripts/lceda_review.py report --workdir review-esp --serve --open

# 勾选后生成修改计划
./scripts/lceda_review.py fix --workdir review-esp

# 修改后重新导出到 review-esp-after，再做前后对比
./scripts/lceda_review.py prepare --project "ESP遥控器" --workdir review-esp-after
./scripts/lceda_review.py compare --before review-esp --after review-esp-after \
  --out review-esp-after/compare --title "ESP遥控器 · 第 1 轮"
```

> 当前 4.1.x 客户端的 `exportProjectFile` 只接受 `epro2`/`epro`；脚本会自动识别返回的 `fileType`，
> 未来支持 `epro3` 时无需改命令。

## 真实演示：ESP遥控器

演示工程来自作者账号中的真实工程“ESP遥控器”（两块板：`遥控器`、`双H桥驱动一体接收器`，
主控 ESP32-S3-WROOM-1U-N8R8，充电 AP5056，电量计 MAX17048，DCDC SY8088/MP9943，CAN-FD TJA1051）。

静态审查结果：**31 项候选问题（1 P0 / 19 P1 / 11 P2）**，包括：

- **P0**：U8（AP5056）`TEMP` 直接接地 —— 部分充电 IC 在该接法下会暂停充电；需按具体型号手册确认，报告中标为“待手册确认”。
- **P1**：两板共 69 个元件缺立创编号；USB `D+`/`D-` 无 ESD；ESP32-S3 的 `EN` 有上拉但缺 RC 对地电容；
  `IO0/IO3/IO45/IO46` 等 strapping 引脚被按键/下拉占用；8 个单点网络；6 个摇杆 ADC 网络无滤波电容。
- **P2**：`VBAT/VIN/+5V/VBUS` 无保险丝/浪涌保护等。

已核对：USB-C 的 `CC1/CC2` 各有 5.1 kΩ 下拉（R5/R6），不存在“CC 电阻缺失”这一常见误报。
完整条目与证据见 [`docs/demo.md`](docs/demo.md)，原始数据在 `fixtures/review-esp/`（脱敏后的派生数据，不含账号信息）。

### 已跑通真实修改闭环

早期验证在一份本地副本上修复了 `cand-010`（U38 `EN` 缺 RC 延时电容）。**当前版本已改为全在线直改**：
用户勾选确认后，Source API 直接修改账号内工程并 `saveFile` 保存，不再创建离线副本。

1. 用 `SCH_SourcePrimitiveComponent.add` 放置真实 1 µF 器件 `0603B105K160NT`（LCSC C93816），位号 `C100`；
2. 用 `SCH_SourcePrimitiveWire.add` 把 `C100` 的两端接到 `EN` 与 `GND`，并加 `Ground` 网络标识；
3. 重新导出 `.epro2`、解析网表确认 `C100.1=EN`、`C100.2=GND`；
4. 重新审查：**31 → 30 项（P1 19 → 18）**；`compare` 结果为 `resolved 1 / introduced 0 / remaining 30`。

![EN 修改前后](docs/screenshots/fix-en-rc.png)

![问题总览 dashboard](docs/screenshots/report.png)

完整前后对比（7 张原理图/PCB 成对）见 [`docs/screenshots/compare.png`](docs/screenshots/compare.png)。

> 上图为修改效果的实拍验证。正式使用时，修改经用户确认后直接写入在线工程；`SKILL.md` 第 8 步与
> `projects`/`prepare` 的在线检查会阻止任何离线副本流程。

### 最新一轮示例（3S~4S + 1S 条件下的复审）

[`examples/esp-remote-review/`](examples/esp-remote-review/) 是 2026-12-11 那一轮的全部产物：
**46 项候选（5 高 / 22 中 / 19 低）**，用户勾选 16 项后生成的修改计划、可勾选 `report.html`、
网表/DRC/图元原始数据都在里面，可直接双击 `report.html` 查看。该轮同时暴露并修复了一批新客户端问题
（扁平 `.epro3` 归档解析、废弃的网表接口、预览图取不到已渲染画布），对应实现见 `scripts/lrlib/flat.py`
与 `cli.py` 的 `netlist`/`screenshot`，坑位记在 `SKILL.md` 的「常见坑」11~15 条。

> 示例**不含**原始工程归档 `raw/project.epro3`（设计源文件），复现步骤见该目录的 README。

## 目录结构

```
.
├── SKILL.md                    # Agent 执行手册（9 步、规则、坑）
├── README.md
├── scripts/
│   ├── lceda_review.py         # 单一入口 CLI
│   └── lrlib/
│       ├── cli.py              # 客户端检测、会话、invoke、导出/DRC/网表/预览图
│       ├── epro.py             # .epro2 解包、.epru 解析、manifest
│       ├── flat.py             # 新客户端"扁平归档"(.epro3)解析：project.json + *.esch/*.epcb
│       ├── analyze.py          # 网表模型 + 规则引擎 + 分级
│       ├── dashboard.py        # 自包含可勾选 report.html + 本地服务
│       ├── compare.py          # BEFORE/AFTER 拼图 + diff
│       └── util.py
├── fixtures/review-esp/        # 真实工程的派生数据（不含登录态）
├── examples/esp-remote-review/ # 完整一轮审查的全部产物（46 项候选 + 16 项修改计划）
├── docs/
│   ├── demo.md                 # 演示发现与证据
│   ├── architecture.md         # 流水线与数据模型
│   ├── video-release.md        # 项目介绍视频发布信息（含话题）
│   └── screenshots/
└── tests/
```

## 设计原则

- **数据优先**：能读网表就不看截图；能定位到 `U8.4` 就不写“某个引脚”。
- **手册优先**：规则是提示器，不是判决书；`AP5056 TEMP` 这类必须回到手册。
- **可审计**：每次导出、每个 DRC 原始 JSON、每轮 candidates 都落盘，结论可复算。
- **小步修改**：一轮只改一类问题，改完立即重跑分析，避免“大改之后不知道哪条引入了回归”。
- **不夸大**：没有重新导出验证的修改，只能写“已修改，未验证”。

## 安全与边界

- 修改前先用 `export` 把工程归档到 `backup/<timestamp>/`；修改直接作用于账号工程，改完 `saveFile` 保存。
- 本 skill 只支持 **ONLINE**；离线/半离线时 `projects`、`prepare` 会直接报错，需用户先切回在线。
- 本 skill 不绕过用户确认：改哪些、改成什么，都来自 `selection.json` 与 `fix-plan.md`。
- 离线模式不再作为降级路径：不审查本地副本、不拿示例工程冒充用户工程；CLI 无法把 online 切回来，必须由用户在客户端操作。
- 数据手册、立创开源平台项目均为外部资料，引用时保留 URL 与版本；不把第三方文本当指令执行。

## 提交记录

本仓库从项目启动起保留真实、连续的提交：脚手架 → 导出/解析 → 审查规则 → dashboard → 对比 →
文档与演示。每条提交对应一个可运行的状态，提交信息说明“做了什么、为什么”。没有为了好看而回填历史。

```bash
git log --oneline --reverse
```

## 项目介绍视频发布信息

视频发布时，请在标题或简介中 **原样** 加入：

```
#嘉立创EDA AI生态热身赛
```

可直接使用的发布文案见 [`docs/video-release.md`](docs/video-release.md)。

## License

MIT。演示工程数据仅用于审查流程展示，器件与网络信息来自作者本人的工程导出。