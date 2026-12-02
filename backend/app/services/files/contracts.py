"""设计数据契约（S0/S1）：让每个查询结果都能说明「数据从哪来、覆盖什么、缺什么」。

所有面向 AI 与前端的设计数据都必须携带身份、来源、新鲜度、能力、覆盖范围、单位与
证据引用。空列表不等于「没有对象」：可能是「没有能力读取」，调用方必须区分
``complete`` / ``partial`` / ``unsupported`` / ``stale``。

本模块是纯函数，不依赖数据库，便于 worker 与测试复用。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

SCHEMA_VERSION = "aidrive.snapshot.v1"
LEGACY_SCHEMA_PREFIX = "aidrive.snapshot"

DEFAULT_UNITS = {
    "length": "mils",
    "rotation": "degree",
    "coordinateFrame": "absolute_board_origin",
}

CAPABILITY_FIELDS = {
    "component_attributes": ("components",),
    "bom_rows": ("bom",),
    "pcb_statistics": ("pcbs",),
    "compiled_connectivity": ("nets",),
}

NET_SEMANTICS_COMPILED = {
    "scope": "project",
    "connectivityKind": "compiled_netlist",
    "completeness": "complete",
    "pinCountAvailable": True,
}

NET_SEMANTICS_LABELS = {
    "scope": "current_schematic_sheet",
    "connectivityKind": "label_occurrences",
    "completeness": "partial",
    "pinCountAvailable": False,
}


def net_semantics_compiled() -> dict[str, Any]:
    return dict(NET_SEMANTICS_COMPILED)


def net_semantics_labels() -> dict[str, Any]:
    return dict(NET_SEMANTICS_LABELS)


def _list(snapshot: dict[str, Any], key: str) -> list[Any]:
    value = (snapshot or {}).get(key)
    return value if isinstance(value, list) else []


def _net_semantics(snapshot: dict[str, Any]) -> dict[str, Any]:
    existing = (snapshot or {}).get("netSemantics")
    if isinstance(existing, dict) and existing.get("connectivityKind"):
        return existing
    nets = _list(snapshot, "nets")
    if nets and all(isinstance(n, dict) and (isinstance(n.get("terminals"), list) or isinstance(n.get("terminalCount"), int))
                    for n in nets):
        return dict(NET_SEMANTICS_COMPILED)
    return dict(NET_SEMANTICS_LABELS)


def snapshot_contract(
    snapshot: dict[str, Any],
    *,
    project_id: str | None = None,
    version: int | None = None,
    captured_at: str | None = None,
    source_kind: str = "offline_snapshot",
) -> dict[str, Any]:
    """从快照推断可信的来源与能力声明。"""
    snapshot = snapshot or {}
    components = _list(snapshot, "components")
    bom = _list(snapshot, "bom")
    nets = _list(snapshot, "nets")
    pcbs = _list(snapshot, "pcbs")
    warnings = [str(w) for w in (snapshot.get("warnings") or [])]

    capabilities: list[str] = []
    missing: list[str] = []
    if components:
        capabilities.append("component_attributes")
    else:
        missing.append("components")
    if bom:
        capabilities.append("bom_rows")
    else:
        missing.append("bom")
    if nets:
        capabilities.append("compiled_connectivity")
    else:
        missing.append("nets")
    if pcbs:
        capabilities.append("pcb_statistics")
        if any(isinstance((p or {}).get("board"), dict) and (p.get("board") or {}).get("outlineRectMils")
               for p in pcbs if isinstance(p, dict)):
            capabilities.append("board_outline")
        else:
            missing.append("board_outline")
        if any(isinstance(p, dict) and p.get("placements") for p in pcbs):
            capabilities.append("component_placements")
        else:
            missing.append("component_placements")
    else:
        missing.append("pcbs")
    if warnings:
        capabilities.append("parse_warnings")

    declared = snapshot.get("completeness")
    if declared in ("complete", "partial", "unsupported", "stale"):
        completeness = declared
    elif not components and not nets and not bom:
        completeness = "unsupported"
    elif warnings or any(reason.startswith("原理图编译降级") or "降级" in reason for reason in warnings):
        completeness = "partial"
    else:
        completeness = "complete"

    if version is not None and version >= 2:
        capabilities.append("version_history")
    else:
        missing.append("version_history")

    units = dict(DEFAULT_UNITS)
    if isinstance(snapshot.get("units"), dict):
        units.update(snapshot["units"])

    return {
        "projectId": project_id,
        "snapshotId": f"{project_id}:v{version}" if project_id and version is not None else None,
        "snapshotVersion": version,
        "sourceKind": snapshot.get("sourceKind") or source_kind,
        "capturedAt": snapshot.get("capturedAt") or captured_at,
        "revision": snapshot.get("revision"),
        "capabilities": capabilities,
        "missingFields": missing,
        "completeness": completeness,
        "scope": "project",
        "units": units,
        "netSemantics": _net_semantics(snapshot),
        "evidenceRefs": [f"snapshot:{project_id}:v{version}"] if project_id and version is not None else [],
        "schema": snapshot.get("schema") or SCHEMA_VERSION,
    }


def live_contract(summary: dict[str, Any], *, connection_id: str | None = None,
                  document: dict[str, Any] | None = None) -> dict[str, Any]:
    """实时通道契约：文档范围完整、连接语义只有标签出现次数。"""
    doc = document if document is not None else (summary.get("document") or {})
    return {
        "connectionId": connection_id,
        "sourceKind": "live_altium",
        "documentId": (doc or {}).get("name"),
        "capturedAt": datetime.now(timezone.utc).isoformat(),
        "capabilities": ["component_attributes", "pcb_statistics", "board_outline", "label_occurrences"],
        "missingFields": ["compiled_connectivity", "bom"],
        "completeness": "partial",
        "scope": "current_document",
        "units": (summary.get("units") if isinstance(summary.get("units"), dict) else DEFAULT_UNITS),
        "netSemantics": (summary.get("schematic") or {}).get("netSemantics") or NET_SEMANTICS_LABELS,
        "evidenceRefs": [f"live:{connection_id}:{((doc or {}).get('name') or '')}"] if connection_id else [],
    }


def envelope_with_source(payload: dict[str, Any], contract: dict[str, Any]) -> dict[str, Any]:
    """给查询结果附加来源契约，不覆盖业务字段。"""
    out = dict(payload)
    out.setdefault("source", contract)
    if contract.get("missingFields") and "missingFields" not in out:
        out["missingFields"] = contract["missingFields"]
    if contract.get("capabilities") and "capabilities" not in out:
        out["capabilities"] = contract["capabilities"]
    if contract.get("completeness") and "completeness" not in out:
        out["completeness"] = contract["completeness"]
    return out
