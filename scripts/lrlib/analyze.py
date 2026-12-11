"""Deterministic analysis of an EasyEDA Pro project.

This module does the mechanical work that an LLM should not have to do by
eye: parse the netlist, build a connectivity model, compute a BOM, summarise
the power tree and run conservative rule checks.  Every rule result is a
*candidate*, not a verdict: the skill instructs the agent to confirm it
against datasheets and board images before it becomes a review finding.
"""
from __future__ import annotations

import csv
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable, Optional

from .util import ReviewError, ensure_dir, read_json, slug, write_json

POWER_NET_RE = re.compile(
    r"^(VCC|VDD|VBUS|VBAT|VIN|VSYS|VUSB|VPHASE|VM|BAT|PWR|"
    r"\+?[0-9]+V[0-9]*|\+?[0-9]+\.[0-9]+V|3V3|5V0|1V8|2V5|12V|24V|"
    r"AVDD|DVDD|VDDIO|VREF|VSUP|VCCIO|PVDD|VDD_SPI|VDD3P3|VDD33)",
    re.I,
)
GROUND_RE = re.compile(r"^(GND|AGND|DGND|PGND|GNDA|GNDD|EARTH|0V)$", re.I)
POWER_PIN_RE = re.compile(r"^(VCC|VDD|VBUS|VBAT|VIN|VSYS|VUSB|AVDD|DVDD|VDDIO|VREF|VSUP|VCCIO|PVDD|VDD_SPI)", re.I)
RESET_PIN_RE = re.compile(r"^(EN|ENABLE|NRST|RESET|RST|CHIP_PU|SHDN|SHDN#)$", re.I)
MCU_PART_RE = re.compile(r"(ESP32|ESP8266|STM32|RP2040|RP2350|CH32|GD32|ATmega|ATSAMD|NRF52|MSP430)", re.I)
CHARGER_PART_RE = re.compile(r"(AP5056|TP4056|TP4054|TP4057|IP2312|IP5306|BQ240|MCP7383|LTC4054)", re.I)
BUCK_PART_RE = re.compile(r"(SY8088|MP9943|MP1584|MP2307|TPS56|TPS62|TPS543|LM2596|XL4015|XL1509|SCT2|AP632|RT8059|MT2492|MT3410)", re.I)
LDO_PART_RE = re.compile(r"(AMS1117|ME6211|XC6206|AP2112|TLV7|LP2985|RT9013|MIC52)", re.I)
TVS_PART_RE = re.compile(r"(ESD|TVS|USBLC|PRTR|SRV05|SMF|SMAJ|SMBJ|PESD|RCLAMP|TPD)", re.I)
FUSE_PART_RE = re.compile(r"(FUSE|PTC|SMD1812|SMD1206|MF-MSMF|0ZCG|0ZCM)", re.I)
PROTECT_PART_RE = re.compile(r"(DW01|FS312|FS8205|S8261|BQ297|BQ298|R5460|HY2120|protection)", re.I)
LED_PART_RE = re.compile(r"(LED|KT-0603|NCD0603|LTST|WS2812|SK6812)", re.I)
USB_C_RE = re.compile(r"(USB_TYPE-C|TYPE-C|USB-C|USB_C)", re.I)
ESP32_PART_RE = re.compile(r"ESP32", re.I)

STRAPPING_PINS = {
    "ESP32-S3": {"IO0", "IO3", "IO45", "IO46"},
    "ESP32-S2": {"IO0", "IO45", "IO46"},
    "ESP32": {"IO0", "IO2", "IO5", "IO12", "IO15"},
    "ESP32-C3": {"IO2", "IO8", "IO9"},
}


# --------------------------------------------------------------------- values
def parse_si(text: str) -> Optional[float]:
    """Parse '5.1K', '680kΩ', '100nF', '2.2uH', '0Ω', '2.2R' into base units."""
    if not text:
        return None
    s = str(text).strip().replace("Ω", "").replace("ω", "").replace("R", "r")
    m = re.match(r"^([0-9]*\.?[0-9]+)\s*([pnuµmkKMG]?)([FHR]?)$", s)
    if not m:
        return None
    number = float(m.group(1))
    prefix = m.group(2)
    mult = {
        "p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "m": 1e-3,
        "": 1.0, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9,
    }.get(prefix, 1.0)
    return number * mult


def is_resistor(comp: dict) -> bool:
    return str(comp.get("designator", "")).upper().startswith("R") and not comp.get("designator", "").upper().startswith("RK")


def is_capacitor(comp: dict) -> bool:
    return str(comp.get("designator", "")).upper().startswith("C")


def is_inductor(comp: dict) -> bool:
    return str(comp.get("designator", "")).upper().startswith("L")


def is_led(comp: dict) -> bool:
    d = str(comp.get("designator", "")).upper()
    return d.startswith("LED") or bool(LED_PART_RE.search(comp.get("part") or ""))


def is_ic(comp: dict) -> bool:
    d = str(comp.get("designator", "")).upper()
    return d.startswith("U") and len(comp.get("pins", [])) >= 5 and not USB_C_RE.search(comp.get("part") or "")


def is_power_net(name: str) -> bool:
    return bool(name) and bool(POWER_NET_RE.match(name)) and not is_ground(name)


def is_ground(name: str) -> bool:
    return bool(name) and bool(GROUND_RE.match(name))


# ------------------------------------------------------------------ net model
class BoardModel:
    def __init__(self, name: str, netlist: dict, meta: Optional[dict] = None):
        self.name = name
        self.meta = meta or {}
        self.netlist = netlist
        self.components: dict[str, dict] = {}
        self.by_designator: dict[str, dict] = {}
        self.nets: dict[str, list[dict]] = defaultdict(list)
        self._build()

    def _build(self) -> None:
        raw = self.netlist.get("components") or {}
        for uid, item in raw.items():
            props = item.get("props") or {}
            pins = []
            for _, pin in (item.get("pinInfoMap") or {}).items():
                pins.append({
                    "name": str(pin.get("name") or ""),
                    "number": str(pin.get("number") or ""),
                    "net": str(pin.get("net") or ""),
                })
            comp = {
                "uid": uid,
                "designator": str(props.get("Designator") or ""),
                "value": str(props.get("Value") or ""),
                "part": str(props.get("Manufacturer Part") or props.get("DeviceName") or ""),
                "device": str(props.get("DeviceName") or ""),
                "footprint": str(props.get("FootprintName") or props.get("Supplier Footprint") or ""),
                "supplier": str(props.get("Supplier Part") or ""),
                "manufacturer": str(props.get("Manufacturer") or ""),
                "datasheet": str(props.get("Datasheet") or ""),
                "description": str(props.get("Description") or ""),
                "pins": pins,
                "props": props,
            }
            self.components[uid] = comp
            if comp["designator"]:
                self.by_designator[comp["designator"]] = comp
            for pin in pins:
                if pin["net"]:
                    self.nets[pin["net"]].append({
                        "designator": comp["designator"],
                        "pin": pin["name"],
                        "number": pin["number"],
                        "uid": uid,
                        "component": comp,
                    })

    # -- lookups
    def pin(self, designator: str, name: str) -> Optional[dict]:
        comp = self.by_designator.get(designator)
        if not comp:
            return None
        for pin in comp["pins"]:
            if pin["name"].upper() == name.upper():
                return pin
        return None

    def pins_named(self, name: str) -> list[dict]:
        name = name.upper()
        out = []
        for comp in self.components.values():
            for pin in comp["pins"]:
                if pin["name"].upper() == name:
                    out.append({"component": comp, "pin": pin})
        return out

    def components_matching(self, pattern: re.Pattern) -> list[dict]:
        return [c for c in self.components.values() if pattern.search(c.get("part") or "") or pattern.search(c.get("device") or "")]

    def resistors_on(self, net: str) -> list[dict]:
        out = []
        seen = set()
        for ref in self.nets.get(net, []):
            comp = ref["component"]
            if is_resistor(comp) and comp["designator"] not in seen:
                seen.add(comp["designator"])
                out.append(comp)
        return out

    def capacitors_on(self, net: str) -> list[dict]:
        out = []
        seen = set()
        for ref in self.nets.get(net, []):
            comp = ref["component"]
            if is_capacitor(comp) and comp["designator"] not in seen:
                seen.add(comp["designator"])
                out.append(comp)
        return out

    def other_pin_net(self, comp: dict, net: str) -> Optional[str]:
        for pin in comp["pins"]:
            if pin["net"] and pin["net"] != net:
                return pin["net"]
        return None

    def caps_to_ground(self, net: str) -> list[dict]:
        out = []
        for cap in self.capacitors_on(net):
            if any(is_ground(p["net"]) for p in cap["pins"]):
                out.append(cap)
        return out

    def resistor_between(self, net: str, target_pred) -> list[dict]:
        out = []
        for res in self.resistors_on(net):
            other = self.other_pin_net(res, net)
            if other and target_pred(other):
                out.append(res)
        return out

    def all_pins(self) -> Iterable[dict]:
        for comp in self.components.values():
            for pin in comp["pins"]:
                yield {"designator": comp["designator"], "component": comp, **pin}

    def stats(self) -> dict:
        pins = list(self.all_pins())
        return {
            "components": len(self.components),
            "nets": len(self.nets),
            "pins": len(pins),
            "connected_pins": sum(1 for p in pins if p["net"]),
            "unconnected_pins": sum(1 for p in pins if not p["net"]),
            "smd": sum(1 for c in self.components.values() if re.search(r"(SMD|0603|0805|0402|SOT|QFN|DFN|SOP|TSSOP|LQFP|BGA|SMA|SMB)", c.get("footprint", ""), re.I)),
            "through_hole": sum(1 for c in self.components.values() if re.search(r"(插件|DIP|P=2\.54|THT)", c.get("footprint", ""), re.I)),
        }

    def rails(self) -> list[dict]:
        out = []
        for net in sorted(self.nets):
            if not is_power_net(net):
                continue
            pins = self.nets[net]
            caps = self.caps_to_ground(net)
            out.append({
                "net": net,
                "pins": len(pins),
                "components": sorted({p["designator"] for p in pins}),
                "decoupling_caps": [c["designator"] for c in caps],
                "capacitance": [c.get("value") for c in caps],
            })
        return out

    def regulators(self) -> list[dict]:
        out = []
        for comp in self.components.values():
            part = comp.get("part") or ""
            if BUCK_PART_RE.search(part):
                vin = self.pin_net(comp, ("IN", "VIN"))
                lx = self.pin_net(comp, ("LX", "SW", "PH", "SWITCH"))
                vout = None
                inductor = None
                if lx:
                    for ref in self.nets.get(lx, []):
                        if is_inductor(ref["component"]):
                            inductor = ref["component"]
                            vout = self.other_pin_net(inductor, lx)
                            break
                out.append({"designator": comp["designator"], "part": part, "type": "buck", "vin": vin, "vout": vout, "inductor": inductor["designator"] if inductor else None})
            elif LDO_PART_RE.search(part):
                out.append({"designator": comp["designator"], "part": part, "type": "ldo", "vin": self.pin_net(comp, ("IN", "VIN")), "vout": self.pin_net(comp, ("OUT", "VOUT"))})
            elif CHARGER_PART_RE.search(part):
                out.append({"designator": comp["designator"], "part": part, "type": "charger", "vin": self.pin_net(comp, ("VCC", "VIN")), "vout": self.pin_net(comp, ("BAT", "VBAT"))})
        return out

    def pin_net(self, comp: dict, names: tuple[str, ...]) -> Optional[str]:
        wanted = {n.upper() for n in names}
        for pin in comp["pins"]:
            if pin["name"].upper() in wanted and pin["net"]:
                return pin["net"]
        return None

    def interfaces(self) -> list[dict]:
        out = []

        def add(kind: str, evidence: list[str], nets: Optional[list[str]] = None, note: str = ""):
            if evidence:
                out.append({"type": kind, "evidence": sorted(set(evidence)), "nets": sorted(set(nets or [])), "note": note})

        usb = [c for c in self.components.values() if USB_C_RE.search(c.get("part") or "") or USB_C_RE.search(c.get("footprint") or "")]
        add("USB-C", [c["designator"] for c in usb], [p["net"] for c in usb for p in c["pins"] if p["net"]], "供电/下载/调试")
        i2c = []
        for comp in self.components.values():
            for pin in comp["pins"]:
                if pin["name"].upper() in ("SDA", "SCL") and pin["net"]:
                    i2c.append(f"{comp['designator']}.{pin['name']}")
        add("I2C", i2c, sorted({p["net"] for c in self.components.values() for p in c["pins"] if p["name"].upper() in ("SDA", "SCL") and p["net"]}), "传感器/电量计")
        can = self.components_matching(re.compile(r"(TJA1051|TJA1042|SN65HVD|MCP2551|CAN)", re.I))
        add("CAN", [f"{c['designator']} {c['part']}" for c in can], [p["net"] for c in can for p in c["pins"] if p["net"]], "差分总线")
        motor = self.components_matching(re.compile(r"(DRV8701|DRV8871|TB6612|L298|NCEP3040|IRF7|AON)", re.I))
        add("电机驱动", [f"{c['designator']} {c['part']}" for c in motor], [], "H 桥/栅极驱动")
        imu = self.components_matching(re.compile(r"(LSM6DS|MPU6|ICM-|BMI|QMI)", re.I))
        add("IMU", [f"{c['designator']} {c['part']}" for c in imu], [], "姿态传感器")
        display = [c for c in self.components.values() if re.search(r"(FPC|LCD|OLED)", c.get("part", "") + c.get("footprint", ""), re.I)]
        add("显示/排线", [f"{c['designator']} {c['part']}" for c in display], [], "LCD/OLED 模组")
        joystick = self.components_matching(re.compile(r"(RKJXV|JOYSTICK|摇杆)", re.I))
        add("摇杆", [f"{c['designator']} {c['part']}" for c in joystick], [], "双轴电位器 + 按键")
        switches = [c for c in self.components.values() if str(c.get("designator", "")).upper().startswith("SW")]
        add("按键", [c["designator"] for c in switches], [], "矩阵/独立按键")
        return out

    def power_tree(self) -> list[dict]:
        regs = self.regulators()
        edges = []
        for reg in regs:
            if reg.get("vin") and reg.get("vout"):
                edges.append({"from": reg["vin"], "to": reg["vout"], "via": f"{reg['designator']} {reg['part']} ({reg['type']})"})
        return edges


# --------------------------------------------------------------------- DRC
def flatten_drc(value: Any) -> list[dict]:
    """Return leaf DRC errors from either the grouped or sample response."""
    leaves: list[dict] = []

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return
        if "errorType" in node:
            leaves.append(node)
            return
        for key in ("list", "sample"):
            if key in node:
                walk(node[key])

    walk(value)
    return leaves


def drc_candidates(board: str, value: Any, scope: str) -> list[dict]:
    """One candidate per (errorType, errorObjType, rule) group, not per violation.

    A board with 28 identical "Connection Error / SMD Pad" violations is one finding
    with 28 locations, not 28 findings — otherwise the report drowns in duplicates.
    """
    groups: dict[tuple[str, str, str], list[dict]] = {}
    for leaf in flatten_drc(value):
        etype = str(leaf.get("errorType") or "DRC")
        obj = str(leaf.get("errorObjType") or "")
        rule = str(leaf.get("ruleName") or "")
        groups.setdefault((etype, obj, rule), []).append(leaf)

    out = []
    for (etype, obj, rule), leaves in groups.items():
        details: list[str] = []
        samples: list[dict] = []
        refs: list[str] = []
        for leaf in leaves[:20]:
            err = leaf.get("errData") or {}
            explanation = leaf.get("explanation") or {}
            params = explanation.get("param") if isinstance(explanation, dict) else {}
            detail = ""
            if isinstance(params, dict):
                detail = str(params.get("width") or params.get("shouldBe") or "")
            if "Differential" in etype and err.get("net_P"):
                detail = (f"{err.get('net_P')} / {err.get('net_N')} 长度差 "
                          f"{params.get('width', '?')}，要求 {params.get('shouldBe', '?')}")
            elif not detail:
                detail = json.dumps(explanation, ensure_ascii=False)[:200] if explanation else rule
            pos = leaf.get("pos")
            details.append(f"{detail} @ {pos}" if pos else detail)
            samples.append({"objs": leaf.get("objs"), "position": pos, "errData": err, "detail": detail})
            for x in (leaf.get("objs") or []):
                s = str(x)
                if s not in refs:
                    refs.append(s)
        severity = "high" if "error" in etype.lower() or "error" in rule.lower() else "low"
        if etype.lower().startswith("differential") or "differential" in rule.lower():
            severity = "medium"
        n = len(leaves)
        title = f"{scope} DRC：{etype}" + (f" / {obj}" if obj else "") + (f" × {n}" if n > 1 else "")
        out.append({
            "severity_hint": severity,
            "category": "DRC",
            "title": title,
            "detail": f"板 {board}：共 {n} 处。" + "；".join(details[:8]) + ("；…" if n > 8 else ""),
            "evidence": {
                "board": board,
                "scope": scope,
                "rule": rule,
                "errorType": etype,
                "errorObjType": obj,
                "count": n,
                "samples": samples,
            },
            "refs": refs[:40],
            "confidence": "high",
            "needs_review": False,
            "source": "easyeda-drc",
            "suggested_fix": "按 DRC 规则修正走线/长度/网格/属性后复跑 DRC。",
        })
    return out


# ------------------------------------------------------------------- checks
def candidate(severity: str, category: str, title: str, detail: str, evidence: dict,
              refs: Optional[list[str]] = None, needs_review: bool = True,
              suggested_fix: str = "", source: str = "rule",
              verification: str = "") -> dict:
    if not verification:
        verification = "对照器件数据手册/参考设计确认后，重新运行 analyze；若已修改，再复跑 DRC。"
    return {
        "severity_hint": severity,
        "category": category,
        "title": title,
        "detail": detail,
        "evidence": evidence,
        "refs": refs or [],
        "confidence": "medium" if needs_review else "high",
        "needs_review": needs_review,
        "source": source,
        "suggested_fix": suggested_fix,
        "verification": verification,
    }


def run_checks(model: BoardModel) -> list[dict]:
    out: list[dict] = []
    b = model.name

    # 1) Unconnected power / reset / exposed pads
    floating: list[dict] = []
    unpadded: list[dict] = []
    for pin in model.all_pins():
        if pin["net"]:
            continue
        name = pin["name"]
        if not name or name.upper() in ("NC", "DNC", "ALRT#", "ALERT#"):
            continue
        if POWER_PIN_RE.match(name) or RESET_PIN_RE.match(name):
            floating.append(pin)
        elif name.upper().startswith(("EP", "EPAD", "PAD")) and not is_ground(""):
            unpadded.append(pin)

    if len(floating) == 1:
        pin = floating[0]
        out.append(candidate(
            "high", "连接性", f"{pin['designator']}.{pin['name']} 电源/复位引脚悬空",
            f"{pin['designator']}（{pin['component']['part']}）的 {pin['name']} 引脚没有连接任何网络。",
            {"board": b, "designator": pin["designator"], "pin": pin["name"], "number": pin["number"]},
            [pin["designator"]], needs_review=False,
            suggested_fix="确认该引脚是否应接电源/复位网络；若不用，按数据手册处理（上拉/下拉/接地），不要悬空。",
            source="netlist",
        ))
    elif floating:
        # 同一板多个电源脚同时悬空，更可能是网络标签/网表解析问题，而不是真的都悬空
        names = [f"{p['designator']}.{p['name']}" for p in floating]
        out.append(candidate(
            "medium" if len(floating) > 2 else "high", "连接性",
            f"{len(floating)} 个电源/复位引脚悬空：{'、'.join(names[:8])}" + ("…" if len(names) > 8 else ""),
            f"板 {b} 有 {len(floating)} 个电源/复位引脚没有网络：{'、'.join(names)}。"
            "同一板出现多个悬空电源脚时，更常见的原因是原理图网络标签与 PCB 网表不一致"
            "（看 DRC 的 Netlist Error）或网表解析缺口，而不是这些脚真的都悬空——先核对网表再逐个确认。",
            {"board": b, "pins": [{"designator": p["designator"], "pin": p["name"],
                                   "number": p["number"], "part": p["component"]["part"]} for p in floating]},
            sorted({p["designator"] for p in floating}), needs_review=True,
            suggested_fix="先在原理图上确认这些脚的网络标签是否与 PCB 一致；确认确实悬空后，按数据手册上拉/下拉/接地。",
            source="netlist",
        ))

    if unpadded:
        names = [f"{p['designator']}.{p['name']}" for p in unpadded]
        out.append(candidate(
            "medium", "连接性",
            f"{len(unpadded)} 个散热焊盘未接地：{'、'.join(names[:8])}" + ("…" if len(names) > 8 else ""),
            f"板 {b}：{'、'.join(names)} 未连接，散热/回流路径可能不足。",
            {"board": b, "pins": [{"designator": p["designator"], "pin": p["name"],
                                   "number": p["number"]} for p in unpadded]},
            sorted({p["designator"] for p in unpadded}), needs_review=False,
            suggested_fix="将散热焊盘接到 GND，并按数据手册布置过孔阵列。",
            source="netlist",
        ))

    # 2) Single-pin nets
    singles: list[tuple[str, dict]] = []
    for net, pins in model.nets.items():
        if len(pins) != 1 or is_ground(net) or is_power_net(net):
            continue
        ref = pins[0]
        if ref["pin"].upper() in ("NC", "DNC"):
            continue
        singles.append((net, ref))

    if len(singles) == 1:
        net, ref = singles[0]
        out.append(candidate(
            "medium", "连接性", f"单点网络 {net} 只连接了 {ref['designator']}.{ref['pin']}",
            f"网络 {net} 只有一个引脚，实际没有形成回路，容易在改板/网表导入后丢失。",
            {"board": b, "net": net, "designator": ref["designator"], "pin": ref["pin"]},
            [ref["designator"]], needs_review=False,
            suggested_fix=f"确认 {net} 的用途：接到目标引脚，或在原理图上放置明确的 no-connect 标记。",
            source="netlist",
        ))
    elif singles:
        nets = [n for n, _ in singles]
        out.append(candidate(
            "medium", "连接性",
            f"{len(singles)} 个单点网络：{'、'.join(nets[:10])}" + ("…" if len(nets) > 10 else ""),
            f"板 {b} 有 {len(singles)} 个只连接一个引脚的网络："
            + "、".join(f"{n}（{r['designator']}.{r['pin']}）" for n, r in singles[:20])
            + ("…" if len(singles) > 20 else "")
            + "。单点网络通常意味着另一端的网络标签与这一端不同名（原理图与 PCB 网表不一致），"
              "或该网络确实只接了一个脚；成片出现时优先查前者。",
            {"board": b, "nets": [{"net": n, "designator": r["designator"], "pin": r["pin"]} for n, r in singles]},
            sorted({r["designator"] for _, r in singles}), needs_review=len(singles) > 5,
            suggested_fix="逐个确认：另一端是否用了不同的网络名（改名或加网络标签统一），或该脚应标 no-connect。",
            source="netlist",
        ))

    # 3) Decoupling per power pin
    reported = set()
    for comp in model.components.values():
        if not is_ic(comp):
            continue
        for pin in comp["pins"]:
            net = pin["net"]
            if not net or not is_power_net(net) or net in reported:
                continue
            if not model.caps_to_ground(net):
                reported.add(net)
                out.append(candidate(
                    "medium", "电源完整性", f"{net} 缺少对地去耦电容",
                    f"{comp['designator']} 的 {pin['name']} 接在 {net} 上，但该网络没有找到对地电容。",
                    {"board": b, "net": net, "designator": comp["designator"], "pin": pin["name"]},
                    [comp["designator"]], needs_review=True,
                    suggested_fix=f"在 {comp['designator']} 的 {pin['name']} 附近增加 100nF（必要时再加 1–10µF）到 GND。",
                    source="netlist",
                ))

    # 4) MCU reset RC
    for comp in model.components.values():
        if not MCU_PART_RE.search(comp.get("part") or ""):
            continue
        for pin in comp["pins"]:
            if not RESET_PIN_RE.match(pin["name"]) or not pin["net"]:
                continue
            net = pin["net"]
            pullups = [r for r in model.resistor_between(net, is_power_net)]
            caps = model.caps_to_ground(net)
            if not pullups:
                out.append(candidate(
                    "high", "复位/启动", f"{comp['designator']} 的 {pin['name']} 没有上拉电阻",
                    f"{net} 只连接了 {comp['designator']}.{pin['name']}，没有到电源的上拉。",
                    {"board": b, "net": net, "designator": comp["designator"], "pin": pin["name"]},
                    [comp["designator"]], needs_review=False,
                    suggested_fix=f"增加 10kΩ 上拉到 3.3V，并按芯片手册增加对地电容。",
                    source="netlist",
                ))
            elif not caps:
                out.append(candidate(
                    "medium", "复位/启动", f"{comp['designator']} 的 {pin['name']} 缺少 RC 延时电容",
                    f"{net} 有上拉 {', '.join(r['designator'] for r in pullups)}，但没有对地电容；"
                    "ESP32-S3 等芯片要求 CHIP_PU/EN 有 10k + 1µF 的 RC 延时，否则电源缓慢上升或按键抖动时可能复位不可靠。",
                    {"board": b, "net": net, "designator": comp["designator"], "pin": pin["name"],
                     "pullups": [r["designator"] for r in pullups]},
                    [comp["designator"]], needs_review=True,
                    suggested_fix="在 EN/CHIP_PU 与 GND 之间增加 1µF（0402/0603），与现有 10k 上拉构成 RC。",
                    source="datasheet-esp32",
                ))

    # 5) ESP32 strapping pins
    for comp in model.components.values():
        if not ESP32_PART_RE.search(comp.get("part") or ""):
            continue
        series = "ESP32-S3" if "S3" in comp["part"].upper() else ("ESP32-S2" if "S2" in comp["part"].upper() else ("ESP32-C3" if "C3" in comp["part"].upper() else "ESP32"))
        wanted = STRAPPING_PINS.get(series, STRAPPING_PINS["ESP32"])
        used = []
        for pin in comp["pins"]:
            if pin["name"].upper() in wanted and pin["net"]:
                others = [p for p in model.nets.get(pin["net"], []) if p["designator"] != comp["designator"]]
                if others:
                    used.append({"pin": pin["name"], "net": pin["net"],
                                 "others": [f"{p['designator']}.{p['pin']}" for p in others[:6]]})
        if used:
            out.append(candidate(
                "medium", "启动/ strap", f"{comp['designator']} 的 strapping 引脚被外设占用",
                "；".join(f"{u['pin']} -> {u['net']}（{', '.join(u['others'])}）" for u in used) +
                "。这些引脚在上电/复位瞬间决定启动模式、VDD_SPI 电压或 ROM 打印，外设按键/下拉可能改变电平。",
                {"board": b, "mcu": comp["designator"], "pins": used},
                [comp["designator"]], needs_review=True,
                suggested_fix="核对上电默认电平；必要时换到非 strapping GPIO，或增加只在复位后生效的隔离/缓冲。",
                source="datasheet-esp32",
            ))

    # 6) I2C pull-ups
    i2c_nets = set()
    for comp in model.components.values():
        for pin in comp["pins"]:
            if pin["name"].upper() in ("SDA", "SCL") and pin["net"]:
                i2c_nets.add(pin["net"])
    for net in sorted(i2c_nets):
        if not model.resistor_between(net, is_power_net):
            out.append(candidate(
                "high", "总线", f"I2C 网络 {net} 没有上拉电阻",
                f"{net} 上没有找到到 3.3V/5V 的上拉电阻；开漏 I2C 无上拉无法通信。",
                {"board": b, "net": net, "pins": [f"{p['designator']}.{p['pin']}" for p in model.nets[net]]},
                sorted({p["designator"] for p in model.nets[net]}), needs_review=False,
                suggested_fix="在 SDA/SCL 上各加 2.2–10kΩ 上拉到对应 IO 电平（3.3V）。",
                source="netlist",
            ))

    # 7) USB-C CC termination / ESD / series resistors
    for usb in model.components_matching(USB_C_RE):
        for pin in usb["pins"]:
            if pin["name"].upper() in ("CC1", "CC2") and pin["net"]:
                net = pin["net"]
                pulldowns = model.resistor_between(net, is_ground)
                ok = False
                for r in pulldowns:
                    v = parse_si(r.get("value"))
                    if v is None or 4000 <= v <= 6000:
                        ok = True
                if not ok:
                    out.append(candidate(
                        "high", "USB", f"USB-C {pin['name']} 缺少 5.1kΩ 下拉",
                        f"{usb['designator']}.{pin['name']} 网络 {net} 没有 4.7–5.6kΩ 到 GND 的 Rd；作为 UFP/受电设备时 CC 无法被识别。",
                        {"board": b, "usb": usb["designator"], "pin": pin["name"], "net": net},
                        [usb["designator"]], needs_review=False,
                        suggested_fix="CC1/CC2 各加 5.1kΩ 到 GND（不要共用一颗）。",
                        source="usb-c-spec",
                    ))
    usb_nets = {p["net"] for c in model.components_matching(USB_C_RE) for p in c["pins"] if p["net"]}
    dp = [n for n in usb_nets if re.search(r"(^D\+$|DP|USB_DP|D_P)", n, re.I)]
    dn = [n for n in usb_nets if re.search(r"(^D-$|DN|USB_DN|D_N)", n, re.I)]
    for label, nets in (("D+", dp), ("D-", dn)):
        for net in nets:
            has_esd = any(TVS_PART_RE.search(c.get("part") or "") for ref in model.nets.get(net, []) for c in [ref["component"]])
            if not has_esd:
                out.append(candidate(
                    "medium", "USB/ESD", f"USB {label}（{net}）缺少 ESD 保护",
                    f"{net} 从连接器直接到主控/串联电阻，没有 TVS/ESD 器件；插拔和人体静电可能损伤 IO。",
                    {"board": b, "net": net, "pins": [f"{p['designator']}.{p['pin']}" for p in model.nets[net]]},
                    sorted({p["designator"] for p in model.nets[net]}), needs_review=True,
                    suggested_fix="在连接器侧增加低电容 USB ESD（如 USBLC6-2SC6 / ESD9B5.0ST5G），靠近连接器放置。",
                    source="usb-esd",
                ))

    # 8) LED series resistor
    for led in [c for c in model.components.values() if is_led(c)]:
        nets = [p["net"] for p in led["pins"] if p["net"]]
        if not nets:
            continue
        if not any(model.resistors_on(n) for n in nets):
            out.append(candidate(
                "medium", "指示/驱动", f"{led['designator']} 没有限流电阻",
                f"{led['designator']}（{led['part']}）两端网络 {', '.join(nets)} 上没有串联电阻，可能过流。",
                {"board": b, "led": led["designator"], "nets": nets},
                [led["designator"]], needs_review=False,
                suggested_fix="按 LED 正向压降和驱动电压计算并串联限流电阻。",
                source="netlist",
            ))

    # 9) Charger TEMP / PROG / CE
    for chg in model.components_matching(CHARGER_PART_RE):
        temp = model.pin(chg["designator"], "TEMP")
        if temp and temp["net"] and is_ground(temp["net"]):
            out.append(candidate(
                "high", "充电", f"{chg['designator']} 的 TEMP 直接接地",
                f"{chg['designator']}（{chg['part']}）TEMP 接 GND。部分充电 IC 在 TEMP 低于阈值时会暂停充电，"
                "也有型号把 TEMP 接地定义为关闭温度检测；必须以数据手册为准。",
                {"board": b, "charger": chg["designator"], "part": chg["part"], "temp_net": temp["net"], "datasheet": chg.get("datasheet")},
                [chg["designator"]], needs_review=True,
                suggested_fix="核对数据手册：若 GND 表示禁用检测则可保留；若表示过温/暂停，改为 NTC 分压或合适偏置。",
                source="datasheet",
            ))
        prog = model.pin(chg["designator"], "PROG")
        if prog and not prog["net"]:
            out.append(candidate(
                "high", "充电", f"{chg['designator']} 的 PROG 悬空",
                f"{chg['designator']}（{chg['part']}）PROG 没有电阻到 GND，充电电流无法设定，可能不充电。",
                {"board": b, "charger": chg["designator"], "part": chg["part"]},
                [chg["designator"]], needs_review=False,
                suggested_fix="按数据手册 Ibat = K/Rprog 选择 Rprog（如 1kΩ 对应约 1A）。",
                source="datasheet",
            ))

    # 10) Battery protection / input fuse (informational)
    battery_nets = {p["net"] for c in model.components.values()
                    if re.search(r"(BAT|电池|XT30|HDR-F_2\.54)", c.get("part", "") + c.get("designator", ""), re.I)
                    for p in c["pins"] if p["net"] and is_power_net(p["net"])}
    for net in sorted(battery_nets):
        has_prot = any(PROTECT_PART_RE.search(c.get("part") or "") for ref in model.nets.get(net, []) for c in [ref["component"]])
        has_fuse = any(FUSE_PART_RE.search(c.get("part") or "") for ref in model.nets.get(net, []) for c in [ref["component"]])
        if not has_prot and not has_fuse:
            out.append(candidate(
                "low", "电池安全", f"{net} 未见电池保护/保险丝",
                f"{net} 上未识别到 DW01/FS312 等保护或保险丝；若使用无保护板的电芯，存在过放/短路风险。",
                {"board": b, "net": net, "pins": [f"{p['designator']}.{p['pin']}" for p in model.nets[net]]},
                sorted({p["designator"] for p in model.nets[net]}), needs_review=True,
                suggested_fix="确认电池是否自带保护板；否则增加保护 IC + 双 MOSFET 或至少可复位保险丝。",
                source="battery-safety",
            ))
    for net in sorted(n for n in model.nets if re.match(r"^(VBUS|\+5V|VIN)$", n, re.I)):
        has_fuse = any(FUSE_PART_RE.search(c.get("part") or "") or TVS_PART_RE.search(c.get("part") or "")
                       for ref in model.nets.get(net, []) for c in [ref["component"]])
        if not has_fuse:
            out.append(candidate(
                "low", "输入保护", f"{net} 输入缺少保险丝/浪涌保护",
                f"{net} 直接来自连接器，未识别到保险丝或 TVS；外部电源异常时可能波及后级。",
                {"board": b, "net": net},
                sorted({p["designator"] for p in model.nets[net]}), needs_review=True,
                suggested_fix="按输入电流选择自恢复保险丝，并在连接器侧加 TVS/瞬态抑制。",
                source="input-protection",
            ))

    # 11) Analog joystick ADC filter
    analog_nets = set()
    for comp in model.components.values():
        if re.search(r"(RKJXV|JOYSTICK)", comp.get("part") or "", re.I):
            for pin in comp["pins"]:
                if pin["net"] and not is_power_net(pin["net"]) and not is_ground(pin["net"]):
                    analog_nets.add(pin["net"])
    for net in sorted(analog_nets):
        if not model.caps_to_ground(net):
            out.append(candidate(
                "low", "模拟/ADC", f"摇杆 ADC 网络 {net} 没有滤波电容",
                f"{net} 直接进 MCU ADC，没有对地电容；电位器滑动噪声会进入采样。",
                {"board": b, "net": net, "pins": [f"{p['designator']}.{p['pin']}" for p in model.nets[net]]},
                sorted({p["designator"] for p in model.nets[net]}), needs_review=True,
                suggested_fix="在 ADC 引脚附近加 10–100nF 到 GND，必要时加 RC（如 1k + 100nF）。",
                source="adc-layout",
            ))

    # 12) BOM hygiene
    missing_supplier = sorted({c["designator"] for c in model.components.values()
                               if not c["supplier"] and c["designator"] and not c["designator"].upper().startswith(("H", "TP", "FPC"))})
    if missing_supplier:
        out.append(candidate(
            "medium", "BOM/制造", f"{len(missing_supplier)} 个元件缺少立创编号",
            "缺少 Supplier Part 的元件无法直接 SMT 下单：" + ", ".join(missing_supplier[:30]) + (" ..." if len(missing_supplier) > 30 else ""),
            {"board": b, "designators": missing_supplier},
            missing_supplier, needs_review=True,
            suggested_fix="在原理图/器件属性中补齐 LCSC 编号，或用同参数有货器件替换。",
            source="bom",
        ))
    missing_fp = sorted({c["designator"] for c in model.components.values() if not c["footprint"]})
    if missing_fp:
        out.append(candidate(
            "high", "BOM/制造", f"{len(missing_fp)} 个元件没有封装",
            "无封装的元件无法转到 PCB：" + ", ".join(missing_fp),
            {"board": b, "designators": missing_fp},
            missing_fp, needs_review=False,
            suggested_fix="为每个器件绑定封装后再导入 PCB。",
            source="bom",
        ))
    ic_no_ds = sorted({c["designator"] for c in model.components.values() if is_ic(c) and not c["datasheet"]})
    if ic_no_ds:
        out.append(candidate(
            "low", "资料", f"{len(ic_no_ds)} 个 IC 缺少数据手册链接",
            "审查/复核时无法快速定位规格：" + ", ".join(ic_no_ds),
            {"board": b, "designators": ic_no_ds},
            ic_no_ds, needs_review=True,
            suggested_fix="在器件属性中补齐 Datasheet URL。",
            source="bom",
        ))

    # 13) Duplicate designators
    counts = Counter(c["designator"] for c in model.components.values() if c["designator"])
    dup = sorted(d for d, n in counts.items() if n > 1)
    if dup:
        out.append(candidate(
            "high", "BOM/制造", f"位号重复：{', '.join(dup)}",
            "同一板内位号重复会导致 BOM/贴片错乱。",
            {"board": b, "designators": dup},
            dup, needs_review=False,
            suggested_fix="重新编号并同步 PCB。",
            source="bom",
        ))

    return out


# ------------------------------------------------------------------- reports
def bom_rows(model: BoardModel) -> list[dict]:
    groups: dict[tuple, dict] = {}
    for comp in model.components.values():
        key = (comp["part"], comp["value"], comp["footprint"], comp["supplier"])
        row = groups.setdefault(key, {
            "part": comp["part"], "value": comp["value"], "footprint": comp["footprint"],
            "supplier": comp["supplier"], "manufacturer": comp["manufacturer"],
            "datasheet": comp["datasheet"], "designators": [], "count": 0,
        })
        if comp["designator"]:
            row["designators"].append(comp["designator"])
            row["count"] += 1
    return sorted(groups.values(), key=lambda r: (-r["count"], r["part"]))


def write_bom(model: BoardModel, path: str) -> None:
    rows = bom_rows(model)
    ensure_dir(Path(path).parent)
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["数量", "位号", "名称/型号", "值", "封装", "立创编号", "制造商", "数据手册"])
        for row in rows:
            writer.writerow([row["count"], " ".join(sorted(row["designators"])), row["part"], row["value"],
                             row["footprint"], row["supplier"], row["manufacturer"], row["datasheet"]])


def board_facts(model: BoardModel) -> dict:
    return {
        "name": model.name,
        "stats": model.stats(),
        "rails": model.rails(),
        "power_tree": model.power_tree(),
        "regulators": model.regulators(),
        "interfaces": model.interfaces(),
        "components": [
            {k: v for k, v in c.items() if k not in ("props", "pins")}
            | {"pins": c["pins"]}
            for c in sorted(model.components.values(), key=lambda c: c["designator"] or "~")
        ],
        "nets": {net: [f"{p['designator']}.{p['pin']}" for p in pins] for net, pins in sorted(model.nets.items())},
    }


def analyze(workdir: str) -> dict:
    wd = Path(workdir)
    tree = read_json(wd / "raw" / "tree.json")
    if isinstance(tree, dict) and tree.get("value") is not None:
        tree = tree["value"]
    if not isinstance(tree, dict):
        raise ReviewError("缺少 raw/tree.json，请先运行 export。")
    manifest = read_json(wd / "manifest.json", default={}) or {}
    index = read_json(wd / "raw" / "netlists" / "index.json", default={}) or {}

    boards: list[dict] = []
    candidates: list[dict] = []
    drc_files = sorted((wd / "raw" / "drc").glob("*.json")) if (wd / "raw" / "drc").exists() else []

    for board in tree.get("data", []) or []:
        if board.get("itemType") != "Board":
            continue
        name = board.get("name") or "Board"
        entry = {
            "name": name,
            "schematic": board.get("schematic"),
            "pcb": board.get("pcb"),
            "facts": None,
        }
        netlist_path = None
        if name in index and index[name].get("path"):
            netlist_path = wd / index[name]["path"]
        else:
            guess = wd / "raw" / "netlists" / f"{slug(name)}.json"
            if guess.exists():
                netlist_path = guess
        if netlist_path and Path(netlist_path).exists():
            data = read_json(netlist_path)
            if isinstance(data, dict) and data.get("netlist") is not None:
                data = data["netlist"]
            if isinstance(data, str):
                data = json.loads(data)
            model = BoardModel(name, data, meta=index.get(name))
            entry["facts"] = board_facts(model)
            entry["bom_rows"] = bom_rows(model)
            candidates.extend(run_checks(model))
            write_bom(model, str(wd / "bom" / f"{slug(name)}-bom.csv"))
        boards.append(entry)

    # DRC files are named <board-slug>-<doc-slug>-<kind>.json; the scope is in the payload.
    for path in drc_files:
        payload = read_json(path)
        if not isinstance(payload, dict):
            continue
        value = payload.get("value", payload)
        if isinstance(value, dict) and "result" in value:
            value = value["result"]
        board = payload.get("board") or path.stem
        scope = payload.get("scope") or ("PCB" if "pcb" in path.stem else "SCH")
        candidates.extend(drc_candidates(board, value, scope))

    # Stable ids in display order: high -> medium -> low, DRC first.
    order = {"high": 0, "medium": 1, "low": 2}
    candidates.sort(key=lambda c: (order.get(c["severity_hint"], 3), c["category"], c["title"]))
    for i, cand in enumerate(candidates, 1):
        cand["id"] = f"cand-{i:03d}"

    facts = {
        "project": {
            "title": (manifest.get("project") or {}).get("title") or tree.get("name") or "",
            "meta": manifest.get("project") or {},
            "tree": tree,
        },
        "boards": boards,
        "candidates": candidates,
        "summary": {
            "boards": len(boards),
            "components": sum((b["facts"] or {}).get("stats", {}).get("components", 0) for b in boards),
            "nets": sum((b["facts"] or {}).get("stats", {}).get("nets", 0) for b in boards),
            "candidates": len(candidates),
            "by_severity": dict(Counter(c["severity_hint"] for c in candidates)),
        },
    }
    write_json(wd / "facts.json", facts)
    write_json(wd / "candidates.json", candidates)
    return facts