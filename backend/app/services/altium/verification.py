"""写后即查（Post-Action Verification，ADR-001 管线⑤ / llm-max-assist §2.3）。

每次确认写命令成功后，用确定性引擎读回受影响对象的当前状态，与"命令本应达成的结果"
比对，判断写入是否真的落地（而不是只信 gateway 返回的 ok）。结果内嵌进审计的
``result.verification``，并回喂到后续对话上下文，供模型自我修正——这是 L2→L3 的门槛。

不调用模型、不做几何推断：只做「意图 vs 实际」的一致性核验。
"""

from __future__ import annotations

from typing import Any

_CONTROL_KEYS = frozenset({"dry_run", "dryRun", "confirmed", "confirm", "requestId", "request_id"})
_READBACK_UNITS = {"x": "mils", "y": "mils", "rotation": "degree"}


def _same_value(expected: Any, actual: Any) -> bool:
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)) and not isinstance(expected, bool):
        return abs(float(expected) - float(actual)) < 1e-3
    return str(expected).strip().lower() == str(actual).strip().lower()


def _expected_from_params(command: str, params: dict[str, Any]) -> dict[str, Any]:
    """写命令成功后设计应呈现的状态（= 命令的目标参数）。"""
    if command == "altium_move_component":
        return {k: params[k] for k in ("x", "y") if params.get(k) is not None}
    if command == "altium_rotate_component":
        return {"rotation": params["rotation"]} if params.get("rotation") is not None else {}
    return {}


def _diff(expected: dict[str, Any], actual: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    for key, value in expected.items():
        if key not in actual:
            issues.append(f"{key}: 读回缺少该字段")
        elif not _same_value(value, actual[key]):
            issues.append(f"{key}: 期望 {value}，实际 {actual[key]}")
    return issues


def _not_checked(reason: str) -> dict[str, Any]:
    """未核验不是通过：读不到必要状态时必须显式标记 unverified。"""
    return {"checked": False, "ok": False, "state": "unverified", "issues": [], "note": reason}


async def _read_back(client, command: str, params: dict[str, Any]) -> dict[str, Any] | None:
    """用 dry_run 预览读回对象当前状态；读不到（不支持/异常）返回 None，不误报失败。"""
    query = {k: v for k, v in params.items() if k not in _CONTROL_KEYS} | {"dry_run": True}
    try:
        preview = await client.command(command, query)
    except Exception:  # noqa: BLE001 —— 读回失败降级为「未核验」，不阻断写结果
        return None
    if not isinstance(preview, dict) or not preview.get("ok", True):
        return None
    current = preview.get("current")
    return dict(current) if isinstance(current, dict) else None


async def verify_write(client, command: str, params: dict[str, Any]) -> dict[str, Any]:
    """核验写命令是否真的落地。高亮等纯视觉操作无对象状态可回读，标记为未核验。"""
    expected = _expected_from_params(command, params)
    if not expected:
        if command == "altium_highlight_net":
            return _not_checked("高亮为视觉操作，无设计状态可回读核验")
        return _not_checked("该命令暂无可回读的目标状态，未做一致性核验")
    actual = await _read_back(client, command, params)
    if actual is None:
        return _not_checked("gateway 未提供该对象的状态读回，跳过核验")
    issues = _diff(expected, actual)
    result: dict[str, Any] = {
        "checked": True,
        "ok": not issues,
        "state": "verified" if not issues else "verification_failed",
        "expected": expected,
        "actual": {k: actual.get(k) for k in expected},
        "issues": issues,
        "units": dict(_READBACK_UNITS),
    }
    if issues:
        result["note"] = "写入返回成功但回读状态与目标不一致，可能未生效或被后续改动覆盖"
    return result


async def reconcile_state(client, command: str, params: dict[str, Any],
                          before: dict[str, Any] | None = None) -> dict[str, Any]:
    """对账读回：把对象当前状态同时与「命令目标」和「执行前状态」比对。

    ``outcome`` 只有五种结论：

    - ``applied``：当前状态等于目标状态，写入确实落地。
    - ``unchanged``：当前状态仍等于执行前状态，写入没有生效。
    - ``drift``：既不是目标也不是执行前，期间还有人改动过设计。
    - ``inconclusive``：读到了状态，但没有可对照的执行前快照，不做归因。
    - ``unreadable``：读不到状态。此时**不做任何推断**，未知继续保持未知。
    """
    expected = _expected_from_params(command, params)
    if not expected:
        return {"outcome": "unreadable", "expected": {},
                "reason": "该命令没有可回读的设计状态，无法用读回对账"}
    actual = await _read_back(client, command, params)
    if actual is None:
        return {"outcome": "unreadable", "expected": expected,
                "reason": "gateway 未提供该对象的状态读回"}
    observed = {k: actual.get(k) for k in expected}
    issues = _diff(expected, actual)
    payload = {"expected": expected, "actual": observed, "units": dict(_READBACK_UNITS)}
    if not issues:
        return {"outcome": "applied", **payload}
    comparable = bool(before) and all(k in before for k in expected)
    if not comparable:
        # 没有可对照的执行前状态，就无权断言「未生效」或「被改动」
        return {"outcome": "inconclusive",
                "reason": "缺少完整的执行前状态快照，读回又与目标不一致，无法判定是未生效还是被后续改动",
                **payload}
    if all(_same_value(before[k], observed[k]) for k in expected):
        return {"outcome": "unchanged", **payload}
    return {"outcome": "drift", "issues": issues, **payload}


def verification_state(verification: dict[str, Any] | None) -> str:
    """verified / unverified / verification_failed。checked=false 永远不是通过。"""
    verification = verification or {}
    if not verification.get("checked"):
        return "unverified"
    return "verified" if verification.get("ok") else "verification_failed"


def verification_status(rows: list[Any]) -> list[dict[str, Any]]:
    """从审计记录里挑出「写后核验未通过/未验证」的条目，供下一轮对话回喂模型自我修正。"""
    flagged: list[dict[str, Any]] = []
    for audit in rows:
        verification = (audit.result or {}).get("verification") or {}
        state = verification.get("state") or verification_state(verification)
        if state in ("verification_failed", "unverified") or getattr(audit, "status", "") in ("unknown", "unverified", "verification_failed"):
            flagged.append({
                "command": audit.command,
                "params": audit.params or {},
                "issues": verification.get("issues") or [verification.get("note") or "结果未验证"],
                "auditId": str(audit.id),
                "state": state,
                "auditStatus": getattr(audit, "status", ""),
            })
    return flagged


def verification_to_context(flagged: list[dict[str, Any]]) -> str:
    if not flagged:
        return ""
    lines = ["【写后即查·未通过或未验证】以下写操作的结果不可确认，请核对后决定是否重新执行、撤销或人工对账："]
    for item in flagged[:5]:
        refs = item["params"].get("designator") or item["params"].get("net") or ""
        state = item.get("state") or item.get("auditStatus") or ""
        issues = "；".join(item["issues"])
        lines.append(f"  - {item['command']} {refs} [{state}]：{issues}")
    lines.append(
        "  （这类状态会阻断同一对象的后续写入；请让用户先读回对账 "
        "POST /api/v1/altium/connections/{connection_id}/commands/audit/{audit_id}/reconcile，或撤销该操作，"
        "不要自动重发写命令）"
    )
    return "\n".join(lines)
