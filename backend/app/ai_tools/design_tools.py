"""离线设计快照查询工具（渐进披露第二层）。

系统提示词只给概览，明细由模型通过这些工具按需拉取：避免整板数据一次性入 prompt，
也避免模型在看不见对象的情况下猜测位号/网络。所有查询都限定在当前对话关联的工程，
并按所有者校验（``get_owned_project``），模型无法指定工程 ID 或地址。
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select

from app.ai_tools import ToolContext, current_tool_context

DEFAULT_LIMIT = 20
MAX_LIMIT = 60
PREVIEW_TERMINALS = 6

OPTIONAL = {"required": False}


def _text(value: Any) -> str:
    return str(value if value is not None else "").strip()


def _matched(haystack: str, needle: str) -> bool:
    return not needle or needle.lower() in haystack.lower()


def _limit(value: Any) -> int:
    try:
        size = int(value) if value is not None else DEFAULT_LIMIT
    except (TypeError, ValueError):
        size = DEFAULT_LIMIT
    return max(1, min(size, MAX_LIMIT))


async def _snapshot(context: ToolContext) -> tuple[dict[str, Any], str, UUID, dict[str, Any]]:
    from app.database import async_session_maker
    from app.services.files.access import get_owned_project
    from app.services.files.contracts import snapshot_contract

    if context.project_id is None or context.user_id is None:
        return {}, "当前对话未关联离线工程，无法查询设计数据", UUID(int=0), {}
    async with async_session_maker() as db:
        try:
            project = await get_owned_project(db, context.project_id, context.user_id)
        except HTTPException as exc:
            return {}, f"工程不可访问：{exc.detail}", UUID(int=0), {}
        snapshot = project.snapshot or {}
        if not snapshot:
            return {}, "工程尚未解析完成，暂无可查询的快照数据", project.id, {}
        contract = snapshot_contract(snapshot, project_id=str(project.id),
                                     version=project.current_version)
        return snapshot, "", project.id, contract


def _as_list(snapshot: dict[str, Any], key: str) -> list[dict[str, Any]]:
    rows = snapshot.get(key)
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _envelope(items: list[dict[str, Any]], limit: int, extra: dict[str, Any] | None = None,
              source: dict[str, Any] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "success": True,
        "matched": len(items),
        "returned": min(len(items), limit),
        "items": items[:limit],
        "truncated": len(items) > limit,
    }
    if source:
        payload["source"] = source
        payload["capabilities"] = source.get("capabilities") or []
        payload["missingFields"] = source.get("missingFields") or []
        payload["completeness"] = source.get("completeness")
    if extra:
        payload.update(extra)
    if payload["truncated"]:
        payload["hint"] = "结果已截断，请收紧过滤条件或提高 limit"
    return payload


async def find_components(*, designator: str = "", value: str = "", footprint: str = "",
                         missing_footprint: bool = False, missing_value: bool = False,
                         limit: int = DEFAULT_LIMIT, **_ignored: Any) -> dict[str, Any]:
    snapshot, error, _, source = await _snapshot(current_tool_context())
    if error:
        return {"success": False, "error": error}
    rows = []
    for c in _as_list(snapshot, "components"):
        des = _text(c.get("designator"))
        val = _text(c.get("value") or c.get("comment"))
        fp = _text(c.get("footprint"))
        if not _matched(des, designator) or not _matched(val, value) or not _matched(fp, footprint):
            continue
        if missing_footprint and fp:
            continue
        if missing_value and val:
            continue
        rows.append({"designator": des, "value": val, "footprint": fp,
                     "description": _text(c.get("description")), "sheet": _text(c.get("sheet"))})
    return _envelope(rows, _limit(limit), {"filters": {
        "designator": designator, "value": value, "footprint": footprint,
        "missingFootprint": bool(missing_footprint), "missingValue": bool(missing_value)}}, source)


async def get_component(*, designator: str, **_ignored: Any) -> dict[str, Any]:
    snapshot, error, _, source = await _snapshot(current_tool_context())
    if error:
        return {"success": False, "error": error}
    target = _text(designator).upper()
    component = next((c for c in _as_list(snapshot, "components")
                      if _text(c.get("designator")).upper() == target), None)
    if component is None:
        return {"success": False, "error": f"快照中没有位号 {designator}"}
    connections = []
    for net in _as_list(snapshot, "nets"):
        for t in net.get("terminals") or []:
            if isinstance(t, dict) and _text(t.get("designator")).upper() == target:
                connections.append({"net": _text(net.get("name")), "pin": _text(t.get("pin")),
                                    "pinName": _text(t.get("pinName")), "pinType": _text(t.get("pinType")),
                                    "netTerminalCount": _net_terminal_count(net)})
    bom = next((b for b in _as_list(snapshot, "bom")
                if _text(b.get("designator")).upper() == target), None)
    return {"success": True, "component": component, "connections": connections,
            "connectionCount": len(connections), "bomRow": bom,
            "singlePinNets": [c["net"] for c in connections if c["netTerminalCount"] <= 1],
            "source": source, "completeness": source.get("completeness")}


def _net_terminal_count(net: dict[str, Any]) -> int:
    if isinstance(net.get("terminalCount"), int):
        return net["terminalCount"]
    terminals = net.get("terminals")
    return len(terminals) if isinstance(terminals, list) else 0


async def find_nets(*, name: str = "", min_terminals: int | None = None,
                    max_terminals: int | None = None, limit: int = DEFAULT_LIMIT,
                    **_ignored: Any) -> dict[str, Any]:
    snapshot, error, _, source = await _snapshot(current_tool_context())
    if error:
        return {"success": False, "error": error}
    rows = []
    for net in _as_list(snapshot, "nets"):
        net_name = _text(net.get("name"))
        count = _net_terminal_count(net)
        if not _matched(net_name, name):
            continue
        if min_terminals is not None and count < int(min_terminals):
            continue
        if max_terminals is not None and count > int(max_terminals):
            continue
        terminals = [t for t in (net.get("terminals") or []) if isinstance(t, dict)]
        rows.append({"name": net_name, "terminalCount": count,
                     "terminals": [_text(t.get("designator")) for t in terminals[:PREVIEW_TERMINALS]]})
    semantics = source.get("netSemantics") or {}
    extra = {"filters": {"name": name, "minTerminals": min_terminals, "maxTerminals": max_terminals},
             "netSemantics": semantics}
    if semantics.get("connectivityKind") != "compiled_netlist":
        extra["warning"] = "该快照没有完整编译网表，terminalCount 可能不可靠；不要据此判定悬空"
    return _envelope(rows, _limit(limit), extra, source)


async def get_net(*, name: str, **_ignored: Any) -> dict[str, Any]:
    snapshot, error, _, source = await _snapshot(current_tool_context())
    if error:
        return {"success": False, "error": error}
    target = _text(name).upper()
    net = next((n for n in _as_list(snapshot, "nets") if _text(n.get("name")).upper() == target), None)
    if net is None:
        close = [_text(n.get("name")) for n in _as_list(snapshot, "nets")
                 if target and target[:3] in _text(n.get("name")).upper()][:8]
        message = f"快照中没有网络 {name}"
        if close:
            message += f"，相近网络：{', '.join(close)}"
        return {"success": False, "error": message}
    terminals = [t for t in (net.get("terminals") or []) if isinstance(t, dict)]
    return {"success": True, "name": _text(net.get("name")), "terminalCount": _net_terminal_count(net),
            "terminals": [{"designator": _text(t.get("designator")), "pin": _text(t.get("pin")),
                           "pinName": _text(t.get("pinName")), "pinType": _text(t.get("pinType"))}
                          for t in terminals[:MAX_LIMIT]],
            "returned": min(len(terminals), MAX_LIMIT), "truncated": len(terminals) > MAX_LIMIT,
            "source": source, "netSemantics": source.get("netSemantics") or {}}


async def get_bom_rows(*, designator: str = "", value: str = "", footprint: str = "",
                       dnp_only: bool = False, limit: int = DEFAULT_LIMIT, **_ignored: Any) -> dict[str, Any]:
    snapshot, error, _, source = await _snapshot(current_tool_context())
    if error:
        return {"success": False, "error": error}
    rows = []
    for b in _as_list(snapshot, "bom"):
        des = _text(b.get("designator"))
        val = _text(b.get("value"))
        fp = _text(b.get("footprint"))
        if not _matched(des, designator) or not _matched(val, value) or not _matched(fp, footprint):
            continue
        if dnp_only and not b.get("dnp"):
            continue
        rows.append({"designator": des, "value": val, "footprint": fp, "dnp": bool(b.get("dnp"))})
    return _envelope(rows, _limit(limit), {"filters": {"designator": designator, "value": value,
                                                       "footprint": footprint, "dnpOnly": bool(dnp_only)}}, source)


async def get_design_capabilities(**_ignored: Any) -> dict[str, Any]:
    """返回当前离线快照的来源/能力/缺失数据声明，供模型判断能否做某项分析。"""
    snapshot, error, _, source = await _snapshot(current_tool_context())
    if error:
        return {"success": False, "error": error}
    return {
        "success": True,
        "source": source,
        "capabilities": source.get("capabilities") or [],
        "missingFields": source.get("missingFields") or [],
        "completeness": source.get("completeness"),
        "netSemantics": source.get("netSemantics") or {},
        "stats": snapshot.get("stats") or {},
        "warnings": (snapshot.get("warnings") or [])[:10],
    }


async def get_review_findings(*, rule: str = "", severity: str = "", designator: str = "",
                              analyzers: str = "",
                              limit: int = DEFAULT_LIMIT, **_ignored: Any) -> dict[str, Any]:
    """最近一次确定性审查结果；没有记录时按同一规则集即时计算（不落库、不调用模型）。

    返回值包含运行状态与规则运行状态：``status=partial`` 表示部分规则证据不足，
    不能把「没有 finding」解释为「设计没有问题」。
    """
    from app.database import async_session_maker
    from app.models.files.review_run import ReviewRun
    from app.services.files.review import run_review

    context = current_tool_context()
    snapshot, error, project_id, source = await _snapshot(context)
    if error:
        return {"success": False, "error": error}
    source_name = "latest_run"
    async with async_session_maker() as db:
        run = (await db.execute(
            select(ReviewRun).where(ReviewRun.project_id == project_id).order_by(ReviewRun.created_at.desc()).limit(1)
        )).scalars().first()
        from app.models.files.native_report import NativeReport
        from app.models.files.review_exemption import ReviewExemption
        from app.models.files.uploaded_project import UploadedProject

        project_row = await db.get(UploadedProject, project_id)
        review_config = dict((project_row.review_config if project_row is not None else {}) or {})
        version = project_row.current_version if project_row else 0
        native_rows = (await db.execute(
            select(NativeReport).where(
                NativeReport.project_id == project_id,
                NativeReport.snapshot_version == version,
                NativeReport.is_deleted.is_(False),
            )
        )).scalars().all()
        exemption_rows = (await db.execute(
            select(ReviewExemption).where(
                ReviewExemption.project_id == project_id,
                ReviewExemption.snapshot_version == version,
                ReviewExemption.status == "active",
            )
        )).scalars().all()
    if run is not None and not analyzers:
        findings = run.findings or []
        ruleset = run.ruleset_version
        status = run.status
        summary = run.summary or {}
        missing_fields = summary.get("missingFields") or []
        data_source = run.data_source or source
    else:
        from app.services.files.native_reports import merge_native_reports

        result = run_review(snapshot, snapshot_id=source.get("snapshotId") or "",
                            analyzer_ids=[a.strip() for a in analyzers.split(",") if a.strip()] or None,
                            config=review_config,
                            exemptions=[{"ruleId": e.rule_id, "objectRef": e.object_ref,
                                         "reason": e.reason, "approvedById": str(e.approved_by_id),
                                         "status": e.status} for e in exemption_rows])
        result = merge_native_reports(result, [row.parsed or {} for row in native_rows])
        findings, ruleset, source_name = result["findings"], result["rulesetVersion"], "computed"
        status = result["status"]
        summary = {"ruleRuns": result["ruleRuns"], "runSummary": result["summary"]}
        missing_fields = result.get("missingFields") or []
        data_source = source

    rows = []
    for f in findings:
        if not isinstance(f, dict):
            continue
        refs = [_text(r) for r in (f.get("objectRefs") or f.get("refs") or [])]
        if rule and _text(f.get("ruleId") or f.get("rule")).lower() != rule.lower():
            continue
        if severity and _text(f.get("severity")).lower() != severity.lower():
            continue
        if designator and designator.upper() not in [r.upper() for r in refs]:
            continue
        rows.append({
            "findingId": _text(f.get("findingId")),
            "rule": _text(f.get("ruleId") or f.get("rule")),
            "ruleVersion": _text(f.get("ruleVersion")),
            "category": _text(f.get("category")),
            "severity": _text(f.get("severity")),
            "title": _text(f.get("title")), "detail": _text(f.get("detail")),
            "count": f.get("count", len(refs)), "refs": refs[:20],
            "evidenceRefs": (f.get("evidenceRefs") or [])[:20],
            "actual": f.get("actual"), "expected": f.get("expected"), "unit": _text(f.get("unit")),
        })
    return _envelope(rows, _limit(limit), {
        "status": status,
        "rulesetVersion": ruleset,
        "source": source_name,
        "ruleRuns": summary.get("ruleRuns") or [],
        "runSummary": summary.get("runSummary") or {},
        "missingFields": missing_fields,
        "dataSource": data_source,
    })


def _placements(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for pcb in _as_list(snapshot, "pcbs"):
        for placement in pcb.get("placements") or []:
            if not isinstance(placement, dict):
                continue
            rows.append({**placement, "pcb": _text(pcb.get("name"))})
    return rows


async def get_pcb_placements(*, designator: str = "", layer: str = "",
                             limit: int = DEFAULT_LIMIT, **_ignored: Any) -> dict[str, Any]:
    snapshot, error, _, source = await _snapshot(current_tool_context())
    if error:
        return {"success": False, "error": error}
    rows = [
        row for row in _placements(snapshot)
        if _matched(_text(row.get("designator")), designator)
        and _matched(_text(row.get("layer")), layer)
    ]
    payload = _envelope(rows, _limit(limit), {
        "filters": {"designator": designator, "layer": layer},
        "units": {"x": "mils", "y": "mils", "rotation": "degree"},
        "unitsVerified": False,
        "category": "heuristic",
        "geometry": {
            "source": "pcb_component_origin",
            "unitsVerified": False,
            "note": "元件位姿来自离线解析；未经 Altium 独立对照，不能单独作为电气/制造结论",
        },
    }, source)
    return payload


async def distance_between_components(*, first: str, second: str, **_ignored: Any) -> dict[str, Any]:
    snapshot, error, _, source = await _snapshot(current_tool_context())
    if error:
        return {"success": False, "error": error}
    first_key, second_key = _text(first).upper(), _text(second).upper()
    rows = {_text(row.get("designator")).upper(): row for row in _placements(snapshot)}
    a, b = rows.get(first_key), rows.get(second_key)
    if a is None or b is None:
        missing = [name for name, row in ((first, a), (second, b)) if row is None]
        return {"success": False, "error": f"快照中没有元件位姿：{', '.join(missing)}；需重新解析含 PCB 元件的工程"}
    dx = float(b["x"]) - float(a["x"])
    dy = float(b["y"]) - float(a["y"])
    distance = (dx * dx + dy * dy) ** 0.5
    return {
        "success": True,
        "first": {"designator": a.get("designator"), "x": a.get("x"), "y": a.get("y")},
        "second": {"designator": b.get("designator"), "x": b.get("x"), "y": b.get("y")},
        "dxMils": round(dx, 4), "dyMils": round(dy, 4),
        "distanceMils": round(distance, 4),
        "metric": "component_origin_center_distance",
        "category": "heuristic",
        "note": "元件中心距离只是布局启发式，不代表焊盘间距、爬电距离或电气结论",
        "units": {"length": "mils"},
        "source": source,
        "unitsVerified": False,
    }


async def find_components_near(*, x: float, y: float, radius_mils: float = 500.0,
                               limit: int = DEFAULT_LIMIT, **_ignored: Any) -> dict[str, Any]:
    snapshot, error, _, source = await _snapshot(current_tool_context())
    if error:
        return {"success": False, "error": error}
    radius = max(1.0, float(radius_mils))
    rows = []
    for row in _placements(snapshot):
        try:
            distance = ((float(row["x"]) - float(x)) ** 2 + (float(row["y"]) - float(y)) ** 2) ** 0.5
        except (TypeError, ValueError, KeyError):
            continue
        if distance <= radius:
            rows.append({**row, "distanceMils": round(distance, 4)})
    rows.sort(key=lambda item: item["distanceMils"])
    return _envelope(rows, _limit(limit), {
        "center": {"x": x, "y": y}, "radiusMils": radius,
        "units": {"length": "mils"},
        "category": "heuristic",
        "note": "只按元件原点中心筛选，未考虑封装尺寸、焊盘、层与障碍物",
    }, source)


async def get_version_diff(*, base_version: int, target_version: int,
                           limit: int = DEFAULT_LIMIT, **_ignored: Any) -> dict[str, Any]:
    """两个明确快照版本的确定性差异；不接受模糊的「最新版本」比较。"""
    from app.database import async_session_maker
    from app.models.files.snapshot_version import SnapshotVersion
    from app.services.files.access import get_owned_project
    from app.services.files.diff import diff_snapshots

    context = current_tool_context()
    if context.project_id is None or context.user_id is None:
        return {"success": False, "error": "当前对话未关联离线工程，无法比较版本"}
    size = _limit(limit)
    async with async_session_maker() as db:
        try:
            project = await get_owned_project(db, context.project_id, context.user_id)
        except HTTPException as exc:
            return {"success": False, "error": f"工程不可访问：{exc.detail}"}
        rows = {
            row.version: row
            for row in (await db.execute(
                select(SnapshotVersion).where(SnapshotVersion.project_id == project.id)
            )).scalars()
        }
    for version in (base_version, target_version):
        if version not in rows:
            return {"success": False,
                    "error": f"工程没有快照 v{version}；可选版本：{', '.join(str(v) for v in sorted(rows)) or '无'}"}
    if base_version == target_version:
        return {"success": False, "error": "baseVersion 与 targetVersion 必须不同"}
    diff = diff_snapshots(rows[base_version].snapshot or {}, rows[target_version].snapshot or {})

    def trim(section: dict[str, Any]) -> dict[str, Any]:
        return {key: (value[:size] if isinstance(value, list) else value) for key, value in section.items()}

    return {
        "success": True,
        "baseVersion": base_version,
        "targetVersion": target_version,
        "baseSnapshotId": f"{project.id}:v{base_version}",
        "targetSnapshotId": f"{project.id}:v{target_version}",
        "summary": diff.get("summary") or {},
        "components": trim(diff.get("components") or {}),
        "nets": trim(diff.get("nets") or {}),
        "bom": trim(diff.get("bom") or {}),
        "boards": trim(diff.get("boards") or {}),
        "truncated": any(len(value) > size for section in (diff.get("components") or {},
                                                           diff.get("nets") or {},
                                                           diff.get("bom") or {},
                                                           diff.get("boards") or {})
                         for value in section.values() if isinstance(value, list)),
        "hint": "按位号/网络名用 find_components/get_net 取明细；不要用『最新版本』代替明确版本",
        "source": {
            "sourceKind": "snapshot_versions",
            "projectId": str(project.id),
            "scope": "two_explicit_versions",
            "completeness": "complete" if base_version in rows and target_version in rows else "partial",
            "evidenceRefs": [f"snapshot:{project.id}:v{base_version}",
                             f"snapshot:{project.id}:v{target_version}"],
        },
    }


_SCHEMAS: dict[str, dict[str, Any]] = {
    "find_components": {
        "designator": {**OPTIONAL, "type": "string", "description": "位号包含的片段，如 R1、C"},
        "value": {**OPTIONAL, "type": "string", "description": "值/型号包含的片段"},
        "footprint": {**OPTIONAL, "type": "string", "description": "封装包含的片段"},
        "missing_footprint": {**OPTIONAL, "type": "boolean", "description": "只返回缺少封装的元件"},
        "missing_value": {**OPTIONAL, "type": "boolean", "description": "只返回缺少值/型号的元件"},
        "limit": {**OPTIONAL, "type": "integer", "description": "最多返回条数，默认 20，上限 60"},
    },
    "get_component": {"designator": {"type": "string", "description": "完整位号，如 C12"}},
    "find_nets": {
        "name": {**OPTIONAL, "type": "string", "description": "网络名包含的片段，如 VCC、SPI"},
        "min_terminals": {**OPTIONAL, "type": "integer", "description": "最小连接端子数"},
        "max_terminals": {**OPTIONAL, "type": "integer", "description": "最大连接端子数（找单端/悬空网络用 1）"},
        "limit": {**OPTIONAL, "type": "integer", "description": "最多返回条数，默认 20，上限 60"},
    },
    "get_net": {"name": {"type": "string", "description": "完整网络名"}},
    "get_bom_rows": {
        "designator": {**OPTIONAL, "type": "string", "description": "位号包含的片段"},
        "value": {**OPTIONAL, "type": "string", "description": "值包含的片段"},
        "footprint": {**OPTIONAL, "type": "string", "description": "封装包含的片段"},
        "dnp_only": {**OPTIONAL, "type": "boolean", "description": "只返回 DNP 行"},
        "limit": {**OPTIONAL, "type": "integer", "description": "最多返回条数，默认 20，上限 60"},
    },
    "get_review_findings": {
        "rule": {**OPTIONAL, "type": "string", "description": "规则 ID，如 single_terminal_net"},
        "severity": {**OPTIONAL, "type": "string", "description": "error / warning / info"},
        "designator": {**OPTIONAL, "type": "string", "description": "只看涉及该位号/网络的条目"},
        "analyzers": {**OPTIONAL, "type": "string",
                      "description": "逗号分隔的可信分析器 ID，如 bom_consistency_v1,connectivity_consistency_v1"},
        "limit": {**OPTIONAL, "type": "integer", "description": "最多返回条数，默认 20，上限 60"},
    },
    "get_design_capabilities": {},
    "get_pcb_placements": {
        "designator": {**OPTIONAL, "type": "string", "description": "位号包含的片段"},
        "layer": {**OPTIONAL, "type": "string", "description": "层包含的片段，如 top/bottom"},
        "limit": {**OPTIONAL, "type": "integer", "description": "最多返回条数，默认 20，上限 60"},
    },
    "distance_between_components": {
        "first": {"type": "string", "description": "第一个元件位号，如 U1"},
        "second": {"type": "string", "description": "第二个元件位号，如 C12"},
    },
    "get_version_diff": {
        "base_version": {"type": "integer", "description": "基线快照版本"},
        "target_version": {"type": "integer", "description": "目标快照版本"},
        "limit": {**OPTIONAL, "type": "integer", "description": "每类差异最多返回条数，默认 20，上限 60"},
    },
    "find_components_near": {
        "x": {"type": "number", "description": "中心 x（mils）"},
        "y": {"type": "number", "description": "中心 y（mils）"},
        "radius_mils": {**OPTIONAL, "type": "number", "description": "半径（mils），默认 500"},
        "limit": {**OPTIONAL, "type": "integer", "description": "最多返回条数，默认 20，上限 60"},
    },
}

_DESCRIPTIONS = {
    "find_components": "按位号/值/封装过滤查询离线快照元件列表（工程规模大时优先用它，而不是要求全量数据）",
    "get_component": "查询单个元件的完整信息：属性、所在网络与引脚、对应 BOM 行",
    "find_nets": "按网络名片段与端子数过滤查询网络列表；仅在编译网表可用时 terminalCount 才可作引脚数",
    "get_net": "查询单个网络的完整连接明细（引脚级），网络名支持模糊提示",
    "get_bom_rows": "按位号/值/封装/DNP 过滤查询 BOM 行",
    "get_review_findings": "读取本工程的确定性审查结果（含运行状态、规则状态与证据引用），回答设计问题时优先引用它",
    "get_design_capabilities": "查看当前离线快照具备哪些数据能力、缺少哪些字段；缺失数据时不要判定为『没有问题』",
    "get_pcb_placements": "查询 PCB 元件位姿（位号/坐标/旋转/层）；位姿单位未经 Altium 独立对照，仅用于局部布局参考",
    "distance_between_components": "计算两个元件原点的中心距离（mils）；这是布局启发式，不代表焊盘间距或电气结论",
    "find_components_near": "按坐标半径筛选附近元件（仅按元件原点中心，不考虑封装尺寸/焊盘/障碍物）",
    "get_version_diff": "比较两个明确快照版本的元件/网络/BOM/板框差异（不接受『最新版本』这种模糊目标）",
}


def register_design_tools(registry) -> None:  # noqa: ANN001 - 接收 ToolRegistry 实例，避免循环导入注解
    handlers = {
        "find_components": find_components,
        "get_component": get_component,
        "find_nets": find_nets,
        "get_net": get_net,
        "get_bom_rows": get_bom_rows,
        "get_review_findings": get_review_findings,
        "get_design_capabilities": get_design_capabilities,
        "get_pcb_placements": get_pcb_placements,
        "distance_between_components": distance_between_components,
        "find_components_near": find_components_near,
        "get_version_diff": get_version_diff,
    }
    for name, handler in handlers.items():
        if registry.get(name) is not None:
            continue
        registry.register(
            name=name,
            description=_DESCRIPTIONS[name],
            category="design",
            handler=handler,
            params_schema=_SCHEMAS[name],
        )
