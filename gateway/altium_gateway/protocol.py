"""桥协议（v2）：行式文本协议，专为 DelphiScript 侧无 JSON 解析器设计。

请求文件  requests/request.txt：
    PROTO|2
    OP|<op_name>|<k>=<typed-value>|k=v...
    OP|...
    END|<request_id>

响应文件  responses/response.txt（写完后由桥写 responses/response.done 完成标记）：
    RES|<op_index>|OK|<k>=<v>|...
    RES|<op_index>|ITEM|<k>=<v>|...   （同一 op 可多行，聚合为 items）
    RES|<op_index>|ERR|<message>
    END|<request_id>

v2 编码规则（v1 行式语法不变，新增可验证的类型前缀与字节转义）：
- 参数值编码为 ``<type>:<escaped-value>``，type ∈ {s, i, f, b}。
  这样网络名 ``001`` 不会被误解析成整数，竖线/等号/百分号/换行也能往返。
- 响应值允许不带类型前缀（兼容旧 DelphiScript）。无前缀时按 key 白名单判断
  数值（count/x/y/rotation…），其余一律按文本处理。
- ``END|<request_id>`` 是完整帧标志：缺少 END 或 ID 不匹配都视为不完整响应，
  即使响应文件已存在也不能当作完成。

本模块是纯函数，便于单元测试；不依赖 parity 之外的第三方库。
"""

from __future__ import annotations

import string
from dataclasses import dataclass, field
from typing import Any

PROTOCOL_VERSION = 2
SUPPORTED_PROTOCOL_VERSIONS = (1, 2)

# 只有这些 key 在旧式（无类型前缀）响应中允许自动转成数值。
# 其余 key 一律保留字符串，避免 ``name=001`` 被解析成 1。
_NUMERIC_KEYS = frozenset({
    "count", "matched", "returned", "truncated", "components", "pads", "tracks",
    "vias", "nets", "layers", "left", "bottom", "right", "top", "x", "y",
    "old_x", "old_y", "rotation", "old_rotation", "labeloccurrencecount",
    "label_occurrence_count", "min_terminals", "max_terminals", "limit",
    "op_count", "protocol", "version", "pin_count_available", "mode",
})

_SAFE = frozenset(string.ascii_letters + string.digits + "_.-:/+@")
_ESCAPE = frozenset({"%", "|", "=", "\r", "\n"})


def escape_value(value: str) -> str:
    """UTF-8 字节级百分号转义：保留可打印 ASCII 安全字符。"""
    out: list[str] = []
    for byte in str(value).encode("utf-8"):
        ch = chr(byte)
        if byte < 0x80 and ch in _SAFE and ch not in _ESCAPE:
            out.append(ch)
        elif byte < 0x80 and ch in _ESCAPE:
            out.append(f"%{byte:02X}")
        else:
            out.append(f"%{byte:02X}")
    return "".join(out)


def unescape_value(text: str) -> str:
    data = text.encode("utf-8") if isinstance(text, str) else bytes(text)
    out = bytearray()
    i = 0
    while i < len(data):
        if data[i] == 0x25 and i + 2 < len(data):  # '%'
            try:
                out.append(int(data[i + 1:i + 3], 16))
                i += 3
                continue
            except ValueError:
                pass
        out.append(data[i])
        i += 1
    return out.decode("utf-8", "replace")


def encode_value(value: Any) -> str:
    if isinstance(value, bool):
        return "b:1" if value else "b:0"
    if isinstance(value, int):
        return f"i:{value}"
    if isinstance(value, float):
        return f"f:{value!r}"
    return "s:" + escape_value(str(value))


def decode_value(raw: str, key: str = "") -> Any:
    """解码带类型前缀的值；无前缀时按 key 白名单做向后兼容推断。"""
    if len(raw) >= 2 and raw[1] == ":":
        kind, _, body = raw.partition(":")
        if kind == "s":
            return unescape_value(body)
        if kind == "i":
            try:
                return int(body)
            except ValueError:
                return body
        if kind == "f":
            try:
                return float(body)
            except ValueError:
                return body
        if kind == "b":
            return body not in ("0", "", "false", "False")
    if key.lower() in _NUMERIC_KEYS:
        try:
            return int(raw)
        except ValueError:
            pass
        try:
            return float(raw)
        except ValueError:
            pass
    return unescape_value(raw)


def encode_op(op: str, **params: Any) -> str:
    parts = ["OP", op] + [f"{k}={encode_value(v)}" for k, v in params.items() if v is not None]
    return "|".join(parts)


def encode_request(request_id: str, ops: list[tuple[str, dict[str, Any]]],
                   protocol: int = PROTOCOL_VERSION) -> str:
    lines = [f"PROTO|{protocol}"]
    lines += [encode_op(op, **params) for op, params in ops]
    lines.append(f"END|{escape_value(request_id)}")
    return "\n".join(lines) + "\n"


def _parse_kv(pairs: list[str]) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for pair in pairs:
        if "=" in pair:
            key, _, value = pair.partition("=")
            data[key] = decode_value(value, key)
    return data


@dataclass
class OpResult:
    index: int
    ok: bool
    data: dict[str, Any] = field(default_factory=dict)
    items: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""

    def to_payload(self) -> dict[str, Any]:
        if not self.ok:
            return {"ok": False, "error": self.error or "op failed"}
        payload = {"ok": True, **self.data}
        if self.items:
            payload["items"] = self.items
        return payload


@dataclass
class ResponseFrame:
    protocol_version: int = 1
    request_id: str = ""
    complete: bool = False
    error: str = ""

    def to_payload(self) -> dict[str, Any]:
        return {
            "protocolVersion": self.protocol_version,
            "requestId": self.request_id,
            "complete": self.complete,
            "frameError": self.error,
        }


def parse_frame(text: str, expected_ops: int, expected_id: str | None = None) -> tuple[bool, list[OpResult], ResponseFrame]:
    """解析响应并校验完整帧。

    - 必须有 END 行；``expected_id`` 给出时必须与之严格匹配（迟到/错配响应不算完成）。
    - 缺失 op、op 报错、协议版本不支持均导致整体失败。
    """
    results: dict[int, OpResult] = {}
    end_id: str | None = None
    protocol_version = 1
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("|")
        kind = parts[0].upper()
        if kind == "PROTO" and len(parts) > 1:
            try:
                protocol_version = int(parts[1])
            except ValueError:
                protocol_version = 0
        elif kind == "END":
            end_id = unescape_value(parts[1]) if len(parts) > 1 else ""
        elif kind == "RES" and len(parts) >= 3:
            try:
                index = int(parts[1])
            except ValueError:
                continue
            status = parts[2].upper()
            result = results.setdefault(index, OpResult(index=index, ok=True))
            if status == "ITEM":
                result.items.append(_parse_kv(parts[3:]))
            elif status == "OK":
                result.data.update(_parse_kv(parts[3:]))
            elif status == "ERR":
                result.ok = False
                result.error = unescape_value("|".join(parts[3:])) or "unknown error"

    ordered: list[OpResult] = []
    for i in range(expected_ops):
        ordered.append(results.get(i) or OpResult(index=i, ok=False, error="no response for op"))

    frame = ResponseFrame(protocol_version=protocol_version, request_id=end_id or "", complete=end_id is not None)
    if end_id is None or end_id == "":
        frame.error = "incomplete_frame: missing END"
    elif expected_id is not None and end_id != expected_id:
        frame.error = f"request_id_mismatch: expected {expected_id}, got {end_id}"
    elif protocol_version not in SUPPORTED_PROTOCOL_VERSIONS:
        frame.error = f"unsupported_protocol: {protocol_version}"
    overall_ok = frame.complete and not frame.error and all(r.ok for r in ordered)
    return overall_ok, ordered, frame


def parse_response(text: str, expected_ops: int,
                   expected_id: str | None = None) -> tuple[bool, list[OpResult]]:
    """向后兼容入口：只返回 (整体是否成功, 逐 op 结果)。"""
    ok, ordered, _ = parse_frame(text, expected_ops, expected_id)
    return ok, ordered


def execute_ops_via_protocol(ops: list[tuple[str, dict[str, Any]]], raw_response: str) -> list[dict[str, Any]]:
    _, ordered, _ = parse_frame(raw_response, len(ops))
    return [r.to_payload() for r in ordered]
