# 示例：ESP 遥控器（两块板）完整审查

这是 skill 在真实工程上跑完一轮的**全部产物快照**，用来对照 `SKILL.md` 的 9 步流程该产出什么。

- 工程：作者账号里的「ESP遥控器」，两块板 —— `遥控器`（ESP32-S3-WROOM-1U-N8R8 + AP5056 + MAX17048 + SY8088 + 1.54" 屏 + 2 摇杆）
  和 `双H桥驱动一体接收器`（ESP32-S3 + DRV8701 ×2 + MP9943 + TJA1051 CAN-FD + LSM6DS3）。
- 轮次：`r4`（用户手改原理图后的复审）。前几轮 r1→r3 的结论与更正记录在 `candidates.json` 的 `detail`/`evidence` 里。

## 审查结论

**46 项候选问题：5 高 / 22 中 / 19 低**（其中 7 项标 `needs_review`，需回手册确认）。

用户勾选 16 项（`selection.example.json`）→ 生成 `fix-plan.md`（3 高 / 8 中 / 5 低）。

高危项摘要：

| id | 板 | 问题 |
|---|---|---|
| cand-003 | 接收器 | VIN 分压 R2=33kΩ/R3=10kΩ 按 12V 设计，4S 满电 16.8V 时分压点 3.91V 超 ESP32-S3 的 3.6V 绝对最大值（3S 时 2.93V 正常）→ R2 改 68K |
| cand-012 | 接收器 | VIN 无保险丝/反接保护：XT30 直连，电池反接时 D4(SMAJ24A) 正向短路电池 |
| cand-001 | 遥控器 | AP5056 的 TEMP 已改接 NTC 分压，但 R19=0Ω 把 BNTC 短到 GND，温度保护仍被关闭 |
| cand-005 | 接收器 | DRV8701 的 nFAULT/SNSOUT 只上拉到 AVDD、未接 MCU，驱动故障与电流采样不可观测 |
| cand-007 | 接收器 | IO3 被 R12(10kΩ) 上拉到 3V3 → 复位时选择外部 JTAG（IO39~IO42），与 SW12/SW13 冲突 |

已核实为**误报/已解决**的条目也保留在报告里（cand-002 理想二极管拓扑无误、cand-004 Q1 已换 SS24F、cand-010 QSTRT 已接 GND、
cand-030 R11 是手册推荐的 T 型网络、cand-035 3S~4S 下 SMAJ24A/30V MOSFET 余量合格、cand-040 PG 改上拉到 VIN+5V 后合规）。

## 已确认的工作条件（写在每条 `detail` 里）

接收器 VIN = 3S~4S 电池（9.0~16.8V）；遥控器 = 1S 锂电（AP5056 单节充电，VBAT 3.0~4.2V）；
电机 PWM = 20kHz；14 个轻触按键用 MCU 内部上拉（低有效）；采样电阻 R36/R37 用 3W 规格（10mΩ/2512）；
背光 LED 目标 60mA；MP9943 的 PG 经 R7(100kΩ) 上拉到 VIN。

## 目录

```
report.html              # 可勾选总览（自包含，双击即可打开）
fix-plan.md / .json      # 按勾选生成的修改计划
candidates.json          # 46 项候选（含证据、置信度、建议改法、验证方式）
facts.json               # 网表/器件/BOM 事实库（analyze 的输入）
dashboard.json           # 报告数据源
documents.json           # 文档清单
manifest.json            # 板/页/PCB 映射 + warnings
selection.example.json   # 用户勾选（仓库里改名，避免被 .gitignore 命中）
raw/netlists/*.json      # 两块板的网表（由 lrlib/flat.py 从扁平归档解析）
raw/drc/*.json           # 原理图/PCB DRC 原始结果
raw/tree.json            # 工程树（不含归档本体）
schematic_pages/*.json   # 每页原理图图元提取
flat_summary.json        # 扁平归档解析摘要
images/*.webp            # 仅 2 张预览图（见"已知限制"）
```

## 复现

原始工程归档 `raw/project.epro3` **没有上传**（它是设计源文件）。要在自己的工程上跑同一流程：

```bash
scripts/lceda_review.py prepare  --project "<uuid|name>" --workdir review-x
scripts/lceda_review.py analyze  --workdir review-x
scripts/lceda_review.py report   --workdir review-x --serve --open
scripts/lceda_review.py fix      --workdir review-x          # 读取 selection.json
scripts/lceda_review.py compare  --before review-x --after review-x-after --out review-x-after/compare
```

只用本目录的产物也能重跑后半段：`analyze --workdir examples/esp-remote-review`（需要 `raw/netlists/` 与 `facts.json`）。
⚠️ `analyze` 会**覆盖** `candidates.json`，要在副本上跑；而且引擎输出只是提示：
对这份网表它出 **34 条（15 高 / 10 中 / 9 低）**，本目录的 **46 条**是 agent 回网表/手册复审、合并同根因后的结论
（例如引擎把 28 处同类 DRC 违规各算一条，复审后合并为 cand-016 一条；把 40 个单点网络合并为一条并指出根因是网络标签与 PCB 不一致）。

## 已知限制（这一轮暴露出来的）

1. **扁平归档同名页覆盖**：新客户端导出的 `.epro3` 里图页文件按 `<页 id>.esch` 命名而不是 uuid，
   两块板都有 `P1`/`P2`/`P3` → 同名页互相覆盖，`manifest.json` 的 `warnings` 里会记这条
   （本轮：接收器的 P1/P2 被覆盖，**214 个引脚的网络改由 PCB 的 `PAD_NET` 补回**，遥控器 4 个）。
   所以接收器的原理图级结论以 `.esch` 逐脚提取为准，PCB 侧以 `PAD_NET` 为准。
2. **预览图只拿到 2/7 张**：`getCurrentRenderedAreaImage` 只能取到"已打开且渲染完成"的画布，
   其余页返回空；`Cli.screenshot` 已内置 `zoomToAllPrimitives` + 等待 + 3 次重试，仍失败时按缺图继续、不中断审查。
   现有两张是视口尺寸（860×516 / 466×552），需要高清图时改用客户端的导出图片功能。
3. **网表接口已废弃**：`sch_Netlist.getNetlist` 在页面未渲染完时返回空串甚至抛「网表为空」；
   `Cli.netlist` 改为先 `getNetlistFile`、失败回退、各重试 3 次。本轮最终采用的是 `flat.py` 从归档解析出的网表。
4. **PCB 记录名**：`LINE` 才是走线（不是 `TRACK`），字段 4 是层 id（1=TOP、2=BOTTOM、15=Inner1、16=Inner2），
   字段 9 是线宽；`VIA` 字段 5/6 是坐标、7 是孔径、8 是外径；`FILL`/`POUR` 是铺铜；坐标与尺寸单位是 **mil**。
5. **BOM 缺失**：扁平归档路径没有导出 BOM CSV，器件料号来自归档内的器件库（`raw/project.json` 的 `devices`）。
