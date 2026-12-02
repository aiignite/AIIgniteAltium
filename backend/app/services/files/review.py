"""确定性设计审查：基于归一化快照的规则检查，结果可复现、不调用模型。

S1 契约要点：
- 运行状态（completed/partial/blocked/failed）与单条发现分开，避免「没有发现」掩盖「没有检查」。
- 每条规则有 id/version/category/severity/requires，并记录 pass/fail/not_applicable/insufficient_data。
- 每条发现带 findingId、objectRefs、evidenceRefs、snapshotId、actual/expected/unit。
- 必需数据缺失时返回 insufficient_data，绝不把「没读到」当成「没有问题」。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any
from uuid import NAMESPACE_URL, uuid5

RULESET_VERSION = "p3.0"
MAX_REFS = 50
AUTO_NET_PATTERN = re.compile(r"^(N\$|Net[A-Za-z]*_?\d+$|Net\d+$)")

SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}
SEVERITY_LABELS = {"error": "错误", "warning": "警告", "info": "提示"}
RUN_STATUS_LABELS = {"completed": "已完成", "partial": "部分完成", "blocked": "被阻断", "failed": "失败"}
RULE_STATUS_LABELS = {
    "pass": "通过", "fail": "未通过", "not_applicable": "不适用", "insufficient_data": "证据不足",
}


@dataclass(frozen=True)
class RuleDef:
    id: str
    version: str
    category: str  # deterministic | heuristic | advisory
    severity: str
    title: str
    requires: tuple[str, ...] = ()
    description: str = ""
    unit: str = ""
    parameters: dict[str, Any] = field(default_factory=dict)


RULES: dict[str, RuleDef] = {
    "no_components": RuleDef(
        "no_components", "1.0.0", "deterministic", "warning", "快照未包含元件",
        requires=("components",), description="无法执行元件级检查，请确认原理图已成功解析",
    ),
    "duplicate_designator": RuleDef(
        "duplicate_designator", "1.0.0", "deterministic", "error", "位号重复",
        requires=("components",), description="同一工程内多个元件使用相同位号",
    ),
    "missing_footprint": RuleDef(
        "missing_footprint", "1.0.0", "deterministic", "warning", "元件缺少封装",
        requires=("components",), description="缺少封装将影响 PCB 布局与 BOM 准确性",
    ),
    "missing_value": RuleDef(
        "missing_value", "1.0.0", "deterministic", "warning", "元件缺少值/型号",
        requires=("components",), description="建议补充值或型号，便于 BOM 与替代料管理",
    ),
    "bom_missing_row": RuleDef(
        "bom_missing_row", "1.0.0", "deterministic", "warning", "元件缺少 BOM 行",
        requires=("components", "bom"), description="BOM 中找不到对应位号，导出的采购与贴装清单将遗漏该元件",
    ),
    "bom_orphan_row": RuleDef(
        "bom_orphan_row", "1.0.0", "deterministic", "warning", "BOM 行缺少元件",
        requires=("components", "bom"), description="BOM 中的位号在元件列表中不存在，可能来自过期或未同步的 BOM",
    ),
    "single_terminal_net": RuleDef(
        "single_terminal_net", "1.0.0", "heuristic", "warning", "单端网络",
        requires=("nets",), description="仅一个连接端子的网络通常是悬空或未完成布线；单标签出现不算引脚数",
    ),
    "net_auto_named": RuleDef(
        "net_auto_named", "1.0.0", "heuristic", "info", "自动命名网络",
        requires=("nets",), description="默认网络名通常表示未手动命名，建议确认连接关系与可读性",
    ),
    "dnp_bom_rows": RuleDef(
        "dnp_bom_rows", "1.0.0", "deterministic", "info", "BOM 含 DNP 行",
        requires=("bom",), description="DNP 元件不参与贴装，请确认是否符合预期",
    ),
    "parse_warnings": RuleDef(
        "parse_warnings", "1.0.0", "deterministic", "info", "解析告警",
        requires=(), description="解析过程中出现降级或告警，结果可能不完整",
    ),
    "board_outline_missing": RuleDef(
        "board_outline_missing", "1.0.0", "deterministic", "warning", "缺少板框",
        requires=("pcbs",), description="PCB 未检测到矩形板框，尺寸与布局检查不可用",
    ),
    "board_outline_invalid": RuleDef(
        "board_outline_invalid", "1.0.0", "deterministic", "error", "板框尺寸无效",
        requires=("pcbs",), description="板框宽高必须为正数", unit="mils",
    ),
    "board_outline_off_origin": RuleDef(
        "board_outline_off_origin", "1.0.0", "heuristic", "info", "板框未对齐原点",
        requires=("pcbs",), description="板框起点非零不天然是制造错误，属于企业约定类提示", unit="mils",
    ),
}

# 技能可引用的可信分析器 → 规则子集（规则算法本身仍在受审查的 Python 实现中）
ANALYZERS: dict[str, dict[str, Any]] = {
    "bom_consistency_v1": {
        "version": "1.0.0",
        "rules": ["duplicate_designator", "missing_footprint", "missing_value",
                  "bom_missing_row", "bom_orphan_row", "dnp_bom_rows"],
    },
    "connectivity_consistency_v1": {
        "version": "1.0.0",
        "rules": ["no_components", "single_terminal_net", "net_auto_named"],
    },
    "board_consistency_v1": {
        "version": "1.0.0",
        "rules": ["board_outline_missing", "board_outline_invalid", "board_outline_off_origin"],
    },
    "parse_integrity_v1": {
        "version": "1.0.0",
        "rules": ["parse_warnings"],
    },
}


def _refs(values: list[str], limit: int = MAX_REFS) -> list[str]:
    seen: list[str] = []
    for value in values:
        if value not in seen:
            seen.append(value)
        if len(seen) >= limit:
            break
    return seen


def _finding(
    rule: str,
    severity: str,
    title: str,
    refs: list[str],
    detail: str = "",
    *,
    snapshot_id: str = "",
    actual: Any = None,
    expected: Any = None,
    unit: str = "",
    evidence_refs: list[str] | None = None,
) -> dict[str, Any] | None:
    unique = _refs(refs)
    if not unique:
        return None
    meta = RULES[rule]
    digest = hashlib.sha1(("|".join(unique) + "|" + snapshot_id).encode("utf-8")).hexdigest()[:12]
    return {
        "findingId": f"{rule}:{digest}",
        "ruleId": rule,
        "rule": rule,  # 兼容旧前端/报告
        "ruleVersion": meta.version,
        "category": meta.category,
        "severity": severity,
        "title": title,
        "detail": detail,
        "refs": unique,  # 兼容旧前端/报告
        "objectRefs": unique,
        "evidenceRefs": evidence_refs or [f"snapshot:{snapshot_id}#{rule}"],
        "snapshotId": snapshot_id,
        "count": len(refs),
        "actual": actual,
        "expected": expected,
        "unit": unit,
        "proposalRef": None,
    }


def _terminal_count(net: dict[str, Any]) -> int:
    if isinstance(net.get("terminalCount"), int):
        return net["terminalCount"]
    terminals = net.get("terminals")
    return len(terminals) if isinstance(terminals, list) else 0


def _net_has_pin_semantics(net: dict[str, Any]) -> bool:
    if isinstance(net.get("terminalCount"), int):
        return True
    terminals = net.get("terminals")
    return isinstance(terminals, list) and len(terminals) > 0


def _list(snapshot: dict[str, Any], key: str) -> list[dict[str, Any]]:
    rows = snapshot.get(key)
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _has_key(snapshot: dict[str, Any], key: str) -> bool:
    return isinstance(snapshot.get(key), list)


def _declared_missing(snapshot: dict[str, Any]) -> set[str]:
    return {str(x) for x in (snapshot.get("missingFields") or [])}


def _data_status(snapshot: dict[str, Any], field_name: str) -> str:
    """返回 available / insufficient / not_applicable。

    components/bom 即使为空也算「已读取」：空 BOM 与空元件本身就是要报告的发现。
    nets 为空则要看连通性语义：只有声明 compiled_netlist 才能判定「确实没有网络」。
    pcbs 为空表示该设计没有 PCB 文档，属于不适用而不是缺数据。
    """
    if not _has_key(snapshot, field_name):
        return "insufficient"
    rows = snapshot.get(field_name) or []
    if field_name == "pcbs":
        return "available" if rows else "not_applicable"
    if field_name == "nets":
        if rows:
            return "available"
        semantics = snapshot.get("netSemantics") or {}
        return "available" if semantics.get("connectivityKind") == "compiled_netlist" else "insufficient"
    return "available"


def _rule_status(snapshot: dict[str, Any], rule: RuleDef) -> tuple[str, str]:
    """规则适用性：返回 (data_status, reason)。"""
    statuses = [_data_status(snapshot, name) for name in rule.requires]
    if any(s == "insufficient" for s in statuses):
        missing = [name for name in rule.requires if _data_status(snapshot, name) == "insufficient"]
        return "insufficient_data", f"缺少必要数据：{', '.join(missing)}"
    if statuses and all(s == "not_applicable" for s in statuses):
        return "not_applicable", "设计中没有该类对象"
    return "available", ""


def _evaluate(snapshot: dict[str, Any], snapshot_id: str,
              thresholds: dict[str, Any] | None = None) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str]]:
    """执行全部规则，返回 {rule: findings} 与 {rule: reason}。"""
    thresholds = thresholds or {}
    try:
        max_single_terminal = int(thresholds.get("singleTerminalMax", 1))
    except (TypeError, ValueError):
        max_single_terminal = 1
    components = _list(snapshot, "components")
    nets = _list(snapshot, "nets")
    bom = _list(snapshot, "bom")
    pcbs = _list(snapshot, "pcbs")
    warnings = [str(w) for w in snapshot.get("warnings") or []]

    designators = [str(c.get("designator") or "?") for c in components]
    counts: dict[str, int] = {}
    for designator in designators:
        counts[designator] = counts.get(designator, 0) + 1
    component_designators = set(designators)
    bom_designators = {str(r.get("designator") or "?") for r in bom}
    net_names = [str(n.get("name") or "?") for n in nets]

    findings: dict[str, list[dict[str, Any]]] = {
        "no_components": [f for f in [_finding(
            "no_components", "warning", "快照未包含元件",
            [] if components else ["snapshot"], RULES["no_components"].description,
            snapshot_id=snapshot_id,
        )] if f],
        "duplicate_designator": [f for f in [_finding(
            "duplicate_designator", "error", "位号重复",
            [d for d in counts if counts[d] > 1], RULES["duplicate_designator"].description,
            snapshot_id=snapshot_id, actual=sum(1 for d in counts if counts[d] > 1), expected=0,
        )] if f],
        "missing_footprint": [f for f in [_finding(
            "missing_footprint", "warning", "元件缺少封装",
            [str(c.get("designator") or "?") for c in components if not str(c.get("footprint") or "").strip()],
            RULES["missing_footprint"].description, snapshot_id=snapshot_id,
        )] if f],
        "missing_value": [f for f in [_finding(
            "missing_value", "warning", "元件缺少值/型号",
            [str(c.get("designator") or "?") for c in components
             if not str(c.get("value") or c.get("comment") or "").strip()],
            RULES["missing_value"].description, snapshot_id=snapshot_id,
        )] if f],
        "bom_missing_row": [f for f in [_finding(
            "bom_missing_row", "warning", "元件缺少 BOM 行",
            sorted(component_designators - bom_designators), RULES["bom_missing_row"].description,
            snapshot_id=snapshot_id,
        )] if f],
        "bom_orphan_row": [f for f in [_finding(
            "bom_orphan_row", "warning", "BOM 行缺少元件",
            sorted(bom_designators - component_designators), RULES["bom_orphan_row"].description,
            snapshot_id=snapshot_id,
        )] if f],
        "single_terminal_net": [f for f in [_finding(
            "single_terminal_net", "warning", "单端网络",
            [str(n.get("name") or "?") for n in nets if _terminal_count(n) <= max_single_terminal],
            RULES["single_terminal_net"].description, snapshot_id=snapshot_id,
            actual=sum(1 for n in nets if _terminal_count(n) <= max_single_terminal),
            expected=max_single_terminal + 1,
        )] if f],
        "net_auto_named": [f for f in [_finding(
            "net_auto_named", "info", "自动命名网络",
            [name for name in net_names if AUTO_NET_PATTERN.match(name)],
            RULES["net_auto_named"].description, snapshot_id=snapshot_id,
        )] if f],
        "dnp_bom_rows": [f for f in [_finding(
            "dnp_bom_rows", "info", "BOM 含 DNP 行",
            [str(r.get("designator") or "?") for r in bom if r.get("dnp")],
            RULES["dnp_bom_rows"].description, snapshot_id=snapshot_id,
        )] if f],
        "parse_warnings": [f for f in [_finding(
            "parse_warnings", "info", "解析告警", warnings, RULES["parse_warnings"].description,
            snapshot_id=snapshot_id,
        )] if f],
    }
    reasons: dict[str, str] = {}

    # 仅当网络数据具备引脚语义时才允许「单端网络」判定；标签出现次数不能当引脚数。
    net_data = _data_status(snapshot, "nets")
    if net_data == "available" and nets and not all(_net_has_pin_semantics(n) for n in nets):
        findings["single_terminal_net"] = []
        reasons["single_terminal_net"] = "网络数据没有引脚/端子语义（可能是标签出现次数），不能判定悬空"

    board_missing: list[dict[str, Any]] = []
    board_invalid: list[dict[str, Any]] = []
    board_off_origin: list[dict[str, Any]] = []
    for pcb in pcbs:
        name = str(pcb.get("name") or "?")
        rect = (pcb.get("board") or {}).get("outlineRectMils")
        if not isinstance(rect, list) or len(rect) != 4:
            board_missing.append(_finding(
                "board_outline_missing", "warning", "缺少板框", [name],
                RULES["board_outline_missing"].description, snapshot_id=snapshot_id,
            ))
            continue
        width, height = rect[2] - rect[0], rect[3] - rect[1]
        if width <= 0 or height <= 0:
            board_invalid.append(_finding(
                "board_outline_invalid", "error", "板框尺寸无效", [name],
                f"板框宽高为 {width} x {height} mil", snapshot_id=snapshot_id,
                actual=f"{width}x{height}", expected=">0", unit="mil",
            ))
            continue
        if rect[0] != 0 or rect[1] != 0:
            board_off_origin.append(_finding(
                "board_outline_off_origin", "info", "板框未对齐原点", [name],
                f"板框起点为 ({rect[0]}, {rect[1]}) mil，建议对齐原点以便制造与拼板",
                snapshot_id=snapshot_id, actual=f"({rect[0]}, {rect[1]})", expected="(0, 0)", unit="mil",
            ))
    findings["board_outline_missing"] = [f for f in board_missing if f]
    findings["board_outline_invalid"] = [f for f in board_invalid if f]
    findings["board_outline_off_origin"] = [f for f in board_off_origin if f]
    return findings, reasons


def run_review(
    snapshot: dict[str, Any],
    *,
    snapshot_id: str = "",
    ruleset_version: str = RULESET_VERSION,
    analyzer_ids: list[str] | None = None,
    enabled_rules: list[str] | None = None,
    config: dict[str, Any] | None = None,
    exemptions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """执行审查并返回完整结果（状态 + 规则运行状态 + findings）。

    ``config`` 是项目级规则配置：``enabledRules`` / ``disabledRules`` /
    ``severity``（严重级别覆盖）/ ``thresholds``（阈值）。算法仍在受审查的 Python
    实现中，配置只控制启用、级别与参数。
    """
    snapshot = snapshot or {}
    config = config if isinstance(config, dict) else {}
    disabled_rules = {str(r) for r in (config.get("disabledRules") or [])}
    configured_enabled = [str(r) for r in (config.get("enabledRules") or []) if str(r) in RULES]
    effective_enabled = configured_enabled or enabled_rules
    severity_overrides = {
        str(k): str(v) for k, v in (config.get("severity") or {}).items()
        if str(k) in RULES and str(v) in SEVERITY_LABELS
    }
    thresholds = config.get("thresholds") if isinstance(config.get("thresholds"), dict) else {}
    if analyzer_ids:
        selected = set().union(*(set(ANALYZERS[a]["rules"]) for a in analyzer_ids if a in ANALYZERS))
    elif effective_enabled is not None:
        selected = set(effective_enabled)
    else:
        selected = set(RULES)
    selected -= disabled_rules
    exemption_map: dict[str, dict[str, dict[str, Any]]] = {}
    for exemption in exemptions or []:
        if str(exemption.get("status") or "active") != "active":
            continue
        rule = str(exemption.get("ruleId") or "")
        ref = str(exemption.get("objectRef") or "")
        if rule in RULES and ref:
            exemption_map.setdefault(rule, {})[ref] = exemption

    try:
        findings_by_rule, reasons = _evaluate(snapshot, snapshot_id, thresholds)
    except Exception as exc:  # noqa: BLE001 —— 规则异常必须显式暴露为 failed
        return {
            "status": "failed",
            "rulesetVersion": ruleset_version,
            "snapshotId": snapshot_id,
            "findings": [],
            "counts": {"error": 0, "warning": 0, "info": 0},
            "ruleRuns": [],
            "summary": {"pass": 0, "fail": 0, "notApplicable": 0, "insufficientData": 0},
            "error": str(exc)[:1000],
        }

    rule_runs: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []
    counts = {"error": 0, "warning": 0, "info": 0}
    summary = {"pass": 0, "fail": 0, "notApplicable": 0, "insufficientData": 0}
    exemptions_applied: list[dict[str, Any]] = []
    for rule_id, meta in RULES.items():
        if rule_id not in selected:
            continue
        data_status, data_reason = _rule_status(snapshot, meta)
        if rule_id == "single_terminal_net":
            kind = (snapshot.get("netSemantics") or {}).get("connectivityKind")
            if kind and kind != "compiled_netlist":
                data_status = "insufficient_data"
                data_reason = f"连通性语义为 {kind}（非编译网表），不能判定单端/悬空"
            elif reasons.get(rule_id):
                data_status, data_reason = "insufficient_data", reasons[rule_id]
        if data_status == "insufficient_data":
            status, reason = "insufficient_data", data_reason
        elif data_status == "not_applicable":
            status, reason = "not_applicable", data_reason
        else:
            rule_findings = [f for f in findings_by_rule.get(rule_id) or [] if f]
            applied: list[dict[str, Any]] = []
            exempted_refs = exemption_map.get(rule_id, {})
            kept_findings: list[dict[str, Any]] = []
            for finding in rule_findings:
                finding["severity"] = severity_overrides.get(rule_id, finding["severity"])
                refs = [str(r) for r in (finding.get("objectRefs") or [])]
                kept = [r for r in refs if r not in exempted_refs]
                removed = [r for r in refs if r in exempted_refs]
                for ref in removed:
                    applied.append({
                        "ruleId": rule_id, "objectRef": ref,
                        "reason": str(exempted_refs[ref].get("reason") or ""),
                        "approvedBy": str(exempted_refs[ref].get("approvedById") or ""),
                    })
                if not kept:
                    continue
                finding["objectRefs"] = kept
                finding["refs"] = kept
                finding["count"] = len(kept)
                finding["exemptedRefs"] = removed
                kept_findings.append(finding)
            rule_findings = kept_findings
            exemptions_applied.extend(applied)
            status = "fail" if rule_findings else "pass"
            reason = reasons.get(rule_id, "")
            if applied and not rule_findings:
                reason = "; ".join(filter(None, [reason, f"{len(applied)} 项已按批准豁免"]))
            elif applied:
                reason = "; ".join(filter(None, [reason, f"{len(applied)} 项已按批准豁免"]))
            findings.extend(rule_findings)
            for finding in rule_findings:
                counts[finding["severity"]] = counts.get(finding["severity"], 0) + 1
        key = {"pass": "pass", "fail": "fail", "not_applicable": "notApplicable",
               "insufficient_data": "insufficientData"}[status]
        summary[key] += 1
        rule_runs.append({
            "ruleId": rule_id,
            "ruleVersion": meta.version,
            "category": meta.category,
            "severity": severity_overrides.get(rule_id, meta.severity),
            "title": meta.title,
            "status": status,
            "count": len([f for f in findings if f["ruleId"] == rule_id]),
            "reason": reason,
            "requires": list(meta.requires),
            "parameters": dict(meta.parameters),
            "exemptedCount": sum(1 for item in exemptions_applied if item["ruleId"] == rule_id),
        })

    findings.sort(key=lambda f: (SEVERITY_ORDER.get(f["severity"], 9), f["ruleId"]))
    if not rule_runs:
        status = "blocked"
    elif any(run["status"] == "insufficient_data" for run in rule_runs):
        status = "partial"
    elif all(run["status"] == "not_applicable" for run in rule_runs):
        status = "blocked"
    else:
        status = "completed"
    return {
        "status": status,
        "rulesetVersion": ruleset_version,
        "snapshotId": snapshot_id,
        "findings": findings,
        "counts": counts,
        "ruleRuns": rule_runs,
        "summary": summary,
        "completeness": snapshot.get("completeness") or "complete",
        "capabilities": snapshot.get("capabilities") or [],
        "missingFields": snapshot.get("missingFields") or [],
        "netSemantics": snapshot.get("netSemantics") or {},
        "exemptionsApplied": exemptions_applied,
    }


def review_snapshot(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """兼容入口：只返回 findings（旧调用方/评测继续使用）。"""
    return run_review(snapshot)["findings"]


def summarize(findings: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"error": 0, "warning": 0, "info": 0}
    for finding in findings:
        counts[finding["severity"]] = counts.get(finding["severity"], 0) + 1
    return counts


def _cell(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip() or "-"


def report_markdown(
    project_name: str,
    *,
    snapshot_version: int,
    ruleset_version: str,
    counts: dict[str, int],
    findings: list[dict[str, Any]],
    created_at: str,
    status: str = "completed",
    rule_runs: list[dict[str, Any]] | None = None,
    data_source: dict[str, Any] | None = None,
) -> str:
    lines = [
        f"# {project_name} 设计审查报告",
        "",
        f"- 工程：{project_name}",
        f"- 快照版本：v{snapshot_version}",
        f"- 规则集：{ruleset_version}",
        f"- 审查时间：{created_at}",
        f"- 运行状态：{RUN_STATUS_LABELS.get(status, status)}",
        f"- 结论：错误 {counts.get('error', 0)}、警告 {counts.get('warning', 0)}、提示 {counts.get('info', 0)}",
    ]
    source = data_source or {}
    if source:
        lines.append(
            f"- 数据来源：{source.get('sourceKind', '?')}（完整性 {source.get('completeness', '?')}）"
        )
        if source.get("missingFields"):
            lines.append(f"- 缺失数据：{', '.join(source['missingFields'])}")
    lines += ["", "## 审查结果", ""]
    if status == "partial":
        lines.append("> 部分规则因必要数据缺失未执行，本报告不能视为「无问题」结论。")
        lines.append("")
    if not findings:
        lines.append("未发现问题。" if status == "completed" else "没有可判定的问题；请先补齐上述缺失数据。")
    else:
        lines.extend(["| 级别 | 问题 | 规则 | 对象 | 说明 |", "| --- | --- | --- | --- | --- |"])
        for finding in findings:
            refs = finding.get("objectRefs") or finding.get("refs") or []
            ref_text = "、".join(refs)
            if finding.get("count", len(refs)) > len(refs):
                ref_text += f"（共 {finding['count']} 项）"
            lines.append(
                "| " + " | ".join([
                    _cell(SEVERITY_LABELS.get(finding.get("severity"), finding.get("severity"))),
                    _cell(finding.get("title")),
                    _cell(f"{finding.get('ruleId', finding.get('rule'))}@{finding.get('ruleVersion', '?')}"),
                    _cell(ref_text),
                    _cell(finding.get("detail")),
                ]) + " |"
            )
    if rule_runs:
        lines += ["", "## 规则运行状态", "", "| 规则 | 版本 | 状态 | 命中 | 说明 |", "| --- | --- | --- | --- | --- |"]
        for run in rule_runs:
            lines.append(
                "| " + " | ".join([
                    _cell(run.get("ruleId")),
                    _cell(run.get("ruleVersion")),
                    _cell(RULE_STATUS_LABELS.get(run.get("status"), run.get("status"))),
                    _cell(run.get("count")),
                    _cell(run.get("reason")),
                ]) + " |"
            )
    native = [r for r in (rule_runs or []) if r.get("category") == "native"]
    lines += ["", "## 说明", ""]
    if native:
        for run in native:
            params = run.get("parameters") or {}
            lines.append(
                f"- 原生检查证据：{run.get('title')} → {RULE_STATUS_LABELS.get(run.get('status'), run.get('status'))}；"
                f"报告 {params.get('reportName') or '内联文本'}"
                f"（生成时间 {params.get('generatedAt') or '未声明'}，"
                f"目标设计 {params.get('design') or '未声明'}，"
                f"声明违规 {params.get('declaredViolationCount') if params.get('declaredViolationCount') is not None else '未声明'} 条）。"
                "平台不重新执行原生检查，只并入报告已给出的条目。"
            )
    lines.extend([
        "本报告由平台基于离线解析快照的确定性规则生成，不调用模型；规则结果可复现。",
        "请结合原理图/PCB 实际连接与设计要求确认整改方案。",
        "",
    ])
    return "\n".join(lines)
