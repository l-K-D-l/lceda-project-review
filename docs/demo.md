# 演示：ESP遥控器 真实工程审查

> 数据来自作者本人账号中的工程「ESP遥控器」，导出后仅保留审查所需的派生数据。
> 工程含两块板：`遥控器`（2 页原理图 + PCB1）与 `双H桥驱动一体接收器`（3 页 + PCB2）。

## 架构速览

| 板 | 主控 | 电源 | 关键外设 |
| --- | --- | --- | --- |
| 遥控器 | U38 ESP32-S3-WROOM-1U-N8R8 | USB-C → U8 AP5056 充电 → VBAT；U47 SY8088 → +3V3；U3 MAX17048 电量计 | 摇杆 ADC、按键、USB |
| 双H桥驱动一体接收器 | U5 ESP32-S3 | U1 MP9943GQ-Z、U2 SY8088 | U8 TJA1051T/3 CAN-FD、双 H 桥、电机接口 |

工程树与每页预览图见 `fixtures/review-esp/manifest.json`；网表在 `fixtures/review-esp/raw/netlists/`。

## 审查结果（31 项：1 P0 / 19 P1 / 11 P2）

### P0（必须确认/修改）

| id | 对象 | 问题 | 依据 | 置信度 |
| --- | --- | --- | --- | --- |
| cand-007 | U8 AP5056 | `TEMP` 直接接 GND。部分充电 IC 在该接法下会进入暂停充电/关断状态，也可能是“关闭温度检测”，必须以具体型号手册为准 | 网表 `U8.TEMP → GND`；AP5056 手册（厂商官网） | medium（需手册确认） |

### P1（应修改，节选）

- **BOM 可制造性**：`遥控器` 14 个元件、`双H桥` 55 个元件没有立创编号（`supplier part` 为空）。两条规则分别输出，不合并计数。
- **USB 防护**：两板的 USB `D+`/`D-` 均无 ESD 器件；对插拔频繁的遥控器属于可靠性风险。
- **EN 复位RC**：U38/U5 的 `EN` 只有上拉（R87/R19），没有对地电容；ESP32-S3 硬件设计指南推荐 RC 延时，冷启动/掉电复位可能不稳。
- **Strapping 引脚**：U38 的 `IO0/IO3/IO45/IO46`、U5 的 `IO0/IO3` 被按键或下拉占用；上电瞬间按下按键可能改变启动模式。
- **单点网络**：`IO1/IO2/IO4/IO5/IO38/IO39/IO41/IO42/QSTRT` 只有一端，检查是预留测试点还是漏接。
- **ADC 无滤波**：摇杆 `CH0/CH1/CH3/CH4/IO18/IO40` 直接进 ADC，无 RC；对摇杆噪声/ESD 不友好。

### P2（建议，节选）

- `VBAT/VIN/+5V/VBUS` 没有保险丝、TVS 或限流；两板重复出现。
- 部分网络命名、测试点、丝印可读性建议。

### 已排除的误报

- USB-C `CC1/CC2` 各有 5.1 kΩ 下拉（R5/R6），不是“CC 电阻缺失”。
- `MAX17048` 的 `ALRT#` 悬空不报错（中断非必需）。
- U8 `PROG` 已有设定电阻，不报“充电电流无法设定”。

## 证据与复算

```bash
cd fixtures/review-esp
../../scripts/lceda_review.py analyze --workdir .
../../scripts/lceda_review.py report --workdir .
```

`candidates.json` 中每条都带 `evidence`、`refs`、`suggested_fix`、`verification`；`report.html` 用页坐标把问题框到原理图上。

## 资料出处（审查时使用）

- Espressif, *ESP32-S3 Series Datasheet*：<https://www.espressif.com/sites/default/files/documentation/esp32-s3_datasheet_en.pdf>
- Espressif, *ESP32-S3 Hardware Design Guidelines*：<https://docs.espressif.com/projects/esp-hardware-design-guidelines/en/latest/esp32s3/>
- NXP, *TJA1051 High-speed CAN transceiver*：<https://www.nxp.com/docs/en/data-sheet/TJA1051.pdf>
- Analog Devices, *MAX17048/MAX17049 Datasheet*：<https://www.analog.com/media/en/technical-documentation/data-sheets/MAX17048-MAX17049.pdf>
- Monolithic Power Systems, *MP9943*：<https://www.monolithicpower.com/en/mp9943.html>
- 立创开源平台（同拓扑参考设计，仅作交叉验证）：<https://oshwhub.com/>

> AP5056、SY8088 的具体手册版本以厂商官网/立创商城页面为准；在报告里引用时必须带版本或下载日期。
## 真实修改闭环

该演示在早期版本中于本地副本上完成验证。现版本已改为**全在线直改**：用户确认后直接修改账号工程并保存，
不再创建离线副本（`SKILL.md` 第 8 步）：

- 问题：`cand-010`「U38 的 EN 缺少 RC 延时电容」。
- 操作：放置 1 µF 电容 `C100`（器件 `0603B105K160NT`，LCSC C93816），`rotation=90`，两端分别接 `EN` 与 `GND`；
  地符号用 `addNetFlag(type="Ground")`，先短接再打地标，避免网表不连通。
- 复核：重新导出 `.epro2` 后解析网表，`C100.1=EN`、`C100.2=GND`；`analyze` 从 31 项降到 30 项；
  `compare` 输出 `before=31 / after=30 / resolved=1 / remaining=30 / introduced=0`。

```bash
python scripts/lceda_review.py import --archive /tmp/ESP遥控器_after.epro2 --tree /tmp/esp-after-tree.json --workdir review-esp-after
python scripts/lceda_review.py analyze --workdir review-esp-after
python scripts/lceda_review.py compare --before fixtures/review-esp --after review-esp-after --out review-esp-after/compare
```

修改前后裁剪图见 [`screenshots/fix-en-rc.png`](screenshots/fix-en-rc.png)，总览见 [`screenshots/report.png`](screenshots/report.png)。
正式使用时，同一流程直接作用于在线工程：改完 `saveFile`，重新导出并运行 `compare`。