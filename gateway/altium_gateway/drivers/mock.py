"""mock 驱动：内置演示数据（jlink 风格），供无 Altium 环境开发联调与演示。"""

import base64
import time
from typing import Any

from .base import AltiumDriver

_STARTED_AT = time.time()

_MOCK_COMPONENTS = [
    {"designator": "U1", "value": "AMS1117 3.3", "footprint": "SOT-223"},
    {"designator": "U2", "value": "STM32F103C8T6", "footprint": "LQFP48_N"},
    {"designator": "Y1", "value": "8MHz", "footprint": "JZ"},
    {"designator": "OUT1", "value": "SWD", "footprint": "HDR1X4"},
    {"designator": "USB_Mini", "value": "USB", "footprint": "USB Mini"},
]

_MOCK_SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="640" height="360" viewBox="0 0 640 360">
<rect width="640" height="360" fill="#101418"/>
<text x="20" y="40" fill="#7ee787" font-family="monospace" font-size="20">AIDriveAltium MOCK</text>
<rect x="40" y="80" width="160" height="120" fill="#1f6feb" opacity="0.8"/>
<rect x="240" y="80" width="160" height="120" fill="#238636" opacity="0.8"/>
<rect x="440" y="80" width="160" height="120" fill="#bf3989" opacity="0.8"/>
<text x="70" y="150" fill="#fff" font-family="monospace">U2 MCU</text>
<text x="270" y="150" fill="#fff" font-family="monospace">U1 LDO</text>
<text x="470" y="150" fill="#fff" font-family="monospace">Y1 XTAL</text>
<text x="20" y="330" fill="#8b949e" font-family="monospace" font-size="14">mock screenshot at {t}</text>
</svg>"""


def _svg_png_data_uri() -> str:
    raw = _MOCK_SVG.format(t=int(time.time() - _STARTED_AT)).encode("utf-8")
    return "data:image/svg+xml;base64," + base64.b64encode(raw).decode("ascii")


def _coord(value: Any) -> int | float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return int(number) if number.is_integer() else number


def _precondition_conflict(params: dict[str, Any], place: dict[str, Any]) -> str:
    """桥侧邻接前置检查：期望状态与当前状态不一致时拒绝执行。"""
    checks = (("expect_x", "x"), ("expect_y", "y"), ("expect_rotation", "rotation"))
    for param_key, field in checks:
        expected = params.get(param_key)
        if expected is None:
            continue
        try:
            if abs(float(expected) - float(place.get(field, 0))) >= 1e-3:
                return f"{field}: 期望 {expected}，实际 {place.get(field)}"
        except (TypeError, ValueError):
            return f"{field}: 非法期望值 {expected}"
    return ""


class MockAltiumDriver(AltiumDriver):
    """内置演示驱动。

    PCB 上的坐标/角度是**可变状态**：移动与旋转会真的改写它，后续读取能看到结果。
    这样 dry-run 预览、执行、撤销前置校验在脱离 Altium 的环境下同样成立。
    """

    def __init__(self) -> None:
        self._places: dict[str, dict[str, Any]] = {}
        for i, c in enumerate(_MOCK_COMPONENTS):
            self._places[str(c["designator"]).upper()] = {
                "x": 2000 + i * 400,
                "y": 1500 + i * 300,
                "rotation": (i * 90) % 360,
            }

    def execute(self, ops: list[tuple[str, dict[str, Any]]],
                request_id: str | None = None) -> list[dict[str, Any]]:
        return [self._run(op, params) for op, params in ops]

    def _run(self, op: str, params: dict[str, Any]) -> dict[str, Any]:
        if op == "ping":
            return {"ok": True, "reply": "PONG", "driver": "mock"}
        if op == "get_project_info":
            return {
                "ok": True,
                "name": "Mock JLink Demo",
                "path": "C:\\Demo\\MockJLink.PrjPcb",
                "document_kind": "PCB",
                "document_name": "mock_pcb.PcbDoc",
                "server_online": True,
            }
        if op == "sch_components":
            return {"ok": True, "count": len(_MOCK_COMPONENTS), "items": [dict(c) for c in _MOCK_COMPONENTS], "document": "mock_sch.SchDoc"}
        if op == "sch_nets":
            nets = [
                {"name": "VCC", "labelOccurrenceCount": 14},
                {"name": "GND", "labelOccurrenceCount": 22},
                {"name": "USB_DP", "labelOccurrenceCount": 2},
                {"name": "USB_DM", "labelOccurrenceCount": 2},
                {"name": "NetC4_1", "labelOccurrenceCount": 1},
            ]
            return {
                "ok": True, "count": len(nets), "items": nets, "document": "mock_sch.SchDoc",
                "scope": "current_schematic_sheet", "connectivity_kind": "label_occurrences",
                "completeness": "partial", "pin_count_available": 0,
            }
        if op == "pcb_components":
            items = []
            for c in _MOCK_COMPONENTS:
                item = dict(c)
                place = self._places.get(str(c["designator"]).upper()) or {}
                item["x"] = place.get("x", 0)
                item["y"] = place.get("y", 0)
                item["rotation"] = place.get("rotation", 0)
                items.append(item)
            return {"ok": True, "count": len(items), "items": items, "document": "mock_pcb.PcbDoc"}
        if op == "pcb_stats":
            return {
                "ok": True,
                "components": 5,
                "pads": 62,
                "tracks": 310,
                "vias": 24,
                "nets": 29,
                "left": 0,
                "bottom": 0,
                "right": 17952,
                "top": 9253,
                "unit": "mil/10",
                "layers": 4,
            }
        if op == "get_stackup":
            return {
                "ok": True,
                "count": 4,
                "items": [
                    {"name": "Top Layer", "kind": "signal"},
                    {"name": "Mid Layer 1", "kind": "signal"},
                    {"name": "Bottom Overlay", "kind": "overlay"},
                    {"name": "Bottom Layer", "kind": "signal"},
                ],
            }
        if op == "take_screenshot":
            return {"ok": True, "format": "svg", "data": _svg_png_data_uri()}
        if op == "pcb_highlight_net":
            net = str(params.get("net") or "")
            if not net:
                return {"ok": False, "error": "missing net param"}
            return {"ok": True, "count": 1, "net": net, "mode": 1 if str(params.get("mode", "1")) != "0" else 0}
        if op == "pcb_move_component":
            designator = str(params.get("designator") or "")
            if not designator:
                return {"ok": False, "error": "missing designator/x/y params"}
            x, y = _coord(params.get("x")), _coord(params.get("y"))
            if x is None or y is None:
                return {"ok": False, "error": "missing designator/x/y params"}
            place = self._places.get(designator.upper())
            if place is None:
                return {"ok": False, "error": f"mock 中未找到元件 {designator}"}
            conflict = _precondition_conflict(params, place)
            if conflict:
                return {"ok": False, "error": "precondition_changed: " + conflict,
                        "document_kind": "PCB", "document_name": "mock_pcb.PcbDoc"}
            old = dict(place)
            place["x"], place["y"] = x, y
            return {"ok": True, "designator": designator, "x": x, "y": y,
                    "old_x": old["x"], "old_y": old["y"],
                    "document_kind": "PCB", "document_name": "mock_pcb.PcbDoc"}
        if op == "pcb_rotate_component":
            designator = str(params.get("designator") or "")
            if not designator:
                return {"ok": False, "error": "missing designator/rotation params"}
            rotation = _coord(params.get("rotation"))
            if rotation is None:
                return {"ok": False, "error": "missing designator/rotation params"}
            place = self._places.get(designator.upper())
            if place is None:
                return {"ok": False, "error": f"mock 中未找到元件 {designator}"}
            conflict = _precondition_conflict(params, place)
            if conflict:
                return {"ok": False, "error": "precondition_changed: " + conflict,
                        "document_kind": "PCB", "document_name": "mock_pcb.PcbDoc"}
            old = dict(place)
            place["rotation"] = rotation % 360
            return {"ok": True, "designator": designator, "rotation": rotation,
                    "old_rotation": old["rotation"],
                    "document_kind": "PCB", "document_name": "mock_pcb.PcbDoc"}
        return {"ok": False, "error": f"mock driver 未实现 op: {op}"}

    def is_alive(self) -> bool:
        return True
