"""原生 ERC/DRC 报告适配器（S2）：把 Altium 自己的规则检查结果并入统一 findings。

平台不自建全量 DRC 引擎，因此「设计规则被检查过」只能由 Altium 原生报告证明。
本模块的纪律：

- 解析不出结构 = 没有证据，绝不等于「没有违规」。此时 ``contract.assertionAllowed`` 为
  ``False``，调用方不得据此宣称设计通过。
- 报告声明的违规数与实际解析出的条数必须对账；不一致降级为 ``partial`` 并说明原因。
- 每条发现携带 provenance（报告名、行号、检查器版本、报告时间、目标设计），设计名与当前
  快照对不上时禁止把结论绑定到本版本。
- 各 Altium 版本的字段拼写不同，未知键名不丢弃而是记入 ``unrecognizedKeys``，
  等真机样本确认后收敛，这里不假装语法已经确定。
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

ADAPTER_VERSION = "aidrive.native_report.v1"
MAX_VIOLATIONS = 200

_KEY_LINE = re.compile(r"^\s*(?P<key>[A-Za-z][^:\n]{0,48}?)\s*[:：]\s*(?P<value>.*)$")
_BARE_COUNT = re.compile(r"(?P<count>\d+)\s*(?:violations|violation)", re.IGNORECASE)
_PAD_REF = re.compile(r"\bpad\s+([A-Za-z][A-Za-z0-9_./-]*)\s*-\s*(\d+)", re.IGNORECASE)
_VIA_REF = re.compile(r"\bvia\b\s*\(?([A-Za-z0-9_./-]+)?", re.IGNORECASE)
_TRACK_REF = re.compile(r"\b(track|arc|fill|region|pour)\b", re.IGNORECASE)
_COMPONENT_REF = re.compile(r"\b([A-Z]{1,4}\d+)\b")
_NET_REF = re.compile(r"\bnet\s+([A-Za-z0-9_$/+.\-]+)", re.IGNORECASE)
_COORD = re.compile(r"\(\s*(-?[\d.]+)\s*(?:mil|mm|inch|in)?\s*[,;]\s*(-?[\d.]+)\s*\)")
_CLEAR_MARKER = re.compile(
    r"rule is clear|is clear|no violations?|violation[s]? count\s*[:：]?\s*0|checked and clear"
    r"|无违规|未发现问题",
    re.IGNORECASE,
)

RULE_KEYS = {"rule", "rule detail", "rule type", "rule name", "constraint", "规则", "约束"}
VIOLATION_KEYS = {"violation", "violations", "error", "errors", "warning", "warnings",
                  "message", "detail", "description", "info", "违规", "错误", "警告", "信息"}
LOCATION_KEYS = {"location", "position", "coordinate", "坐标"}
LAYER_KEYS = {"layer", "on layer", "layers", "层"}
NET_KEYS = {"net", "nets"}
SEVERITY_KEYS = {"severity", "error type", "kind", "级别"}
COUNT_KEYS = {"violations count", "violation count", "total violations",
              "number of violations", "违规数量", "违规总数"}
DATE_KEYS = {"date", "date/time", "generated", "generated at", "time", "时间"}
DESIGN_KEYS = {"design", "document", "target", "pcb", "schematic", "board", "设计", "文档"}
CHECKER_KEYS = {"product", "version", "tool", "application", "checker", "altium designer",
                "program version", "软件版本"}
KIND_KEYS = {"report", "report type", "check", "type", "run", "rules"}

_SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}


def _norm_key(raw: str) -> str:
    return re.sub(r"\s+", " ", raw).strip().lower().rstrip(":").removeprefix("*").strip("* ")


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _looks_like_border(line: str) -> bool:
    stripped = line.strip()
    return len(stripped) >= 8 and bool(re.fullmatch(r"[-=*#_ ]+", stripped))


def _classify_kind(haystack: str) -> str:
    text = haystack.lower()
    if "electrical rules" in text or "erc" in text or "schematic rule" in text:
        return "erc"
    if "design rule" in text or "drc" in text or "clearance" in text or "unrouted" in text:
        return "drc"
    return "unknown"


def _severity_of(block: dict[str, Any], default: str) -> str:
    declared = _clean(str(block.get("severity") or "")).lower()
    if "fatal" in declared or "error" in declared:
        return "error"
    if "warning" in declared or "warn" in declared:
        return "warning"
    if "info" in declared:
        return "info"
    for key in ("violation", "rule"):
        text = str(block.get(key) or "").lower()
        if "warning" in text:
            return "warning"
        if key == "violation" and ("error" in text or "violation" in text):
            return default
    return default


def _refs_of(block: dict[str, Any], line_number: int) -> list[str]:
    text = " ".join(str(block.get(k) or "") for k in ("rule", "violation", "layer", "net"))
    refs: list[str] = []
    for match in _PAD_REF.finditer(text):
        refs.append(f"{match.group(1)}-{match.group(2)}")
    for match in _NET_REF.finditer(text):
        refs.append(f"net:{match.group(1)}")
    for match in _VIA_REF.finditer(text):
        refs.append(match.group(1) or "via")
    if _TRACK_REF.search(text):
        refs.append("track/arc/copper")
    for match in _COMPONENT_REF.finditer(text):
        refs.append(match.group(1))
    seen: list[str] = []
    for ref in refs:
        if ref not in seen:
            seen.append(ref)
    if not seen:
        # 行锚点而不是丢弃：宁可引用不精确，也不能让一条原生违规凭空消失
        seen.append(f"report:line:{line_number}")
    return seen[:20]


def _is_clear_text(*values: str) -> bool:
    joined = " ".join(v for v in values if v)
    return bool(_CLEAR_MARKER.search(joined))


def _parse_blocks(lines: list[str], default_severity: str) -> dict[str, Any]:
    """切分报告块：违规 / 已检查且无违规 / 无法判定，外加已识别与未识别键名。"""
    recognized: set[str] = set()
    unrecognized: set[str] = set()
    result: dict[str, Any] = {"violations": [], "cleared": [], "ambiguous": [],
                              "recognized": recognized, "unrecognized": unrecognized}
    block: dict[str, Any] = {}
    block_line = 0

    def flush() -> None:
        nonlocal block, block_line
        rule = str(block.get("rule") or "")
        message = str(block.get("violation") or block.get("detail") or "")
        if message and _is_clear_text(message):
            result["cleared"].append({"rule": rule or message, "lineNumber": block_line})
        elif rule or message:
            if block.get("violation"):
                entry = dict(block)
            elif _is_clear_text(rule):
                result["cleared"].append({"rule": rule, "lineNumber": block_line})
                block = {}
                block_line = 0
                return
            else:
                # 只有规则名、既无违规描述也无「无违规」标记：不能替 Altium 猜结论
                result["ambiguous"].append({"rule": rule, "detail": message, "lineNumber": block_line})
                block = {}
                block_line = 0
                return
            entry["lineNumber"] = block_line
            entry["severity"] = _severity_of(entry, default_severity)
            entry["objectRefs"] = _refs_of(entry, block_line)
            result["violations"].append(entry)
        block = {}
        block_line = 0

    for number, raw in enumerate(lines, start=1):
        if _looks_like_border(raw):
            continue
        match = _KEY_LINE.match(raw)
        if not match:
            if raw.strip() and block:
                # 续行：Altium 的长违规描述经常折行
                key = "violation" if "violation" in block else "detail"
                block[key] = f"{block.get(key, '')} {raw.strip()}".strip()
            continue
        key, value = _norm_key(match.group("key")), _clean(match.group("value"))
        if not value:
            continue
        if key in RULE_KEYS:
            if block.get("violation") or block.get("rule"):
                flush()
            block["rule"] = value
            block_line = block_line or number
            recognized.add(key)
        elif key in VIOLATION_KEYS:
            if re.fullmatch(r"\d+", value):
                flush()  # 「Warnings : 12」是汇总计数，不是违规条目
                continue
            block["violation"] = value if key != "detail" else f"{block.get('violation', '')} {value}".strip()
            block_line = block_line or number
            recognized.add(key)
        elif key in LOCATION_KEYS:
            block["location"] = value
            recognized.add(key)
        elif key in LAYER_KEYS:
            block["layer"] = value
            recognized.add(key)
        elif key in NET_KEYS:
            block["net"] = value
            recognized.add(key)
        elif key in SEVERITY_KEYS:
            block["severity"] = value
            recognized.add(key)
        elif key in COUNT_KEYS or key in DATE_KEYS or key in DESIGN_KEYS or key in CHECKER_KEYS:
            flush()  # 元信息意味着上一个违规块结束
        elif block:
            flush()
            unrecognized.add(key)
        else:
            unrecognized.add(key)
    flush()
    return result


def _metadata(lines: list[str]) -> dict[str, Any]:
    meta: dict[str, Any] = {"generatedAt": None, "design": None, "checker": None,
                            "declaredViolationCount": None, "declaredErrors": None,
                            "declaredWarnings": None, "kindHint": None}
    for raw in lines:
        match = _KEY_LINE.match(raw)
        if not match:
            bare = _BARE_COUNT.search(raw)
            if bare and meta["declaredViolationCount"] is None:
                meta["declaredViolationCount"] = int(bare.group("count"))
            continue
        key, value = _norm_key(match.group("key")), _clean(match.group("value"))
        if not value:
            continue
        if key in DATE_KEYS and meta["generatedAt"] is None:
            meta["generatedAt"] = value
        elif key in DESIGN_KEYS and meta["design"] is None:
            meta["design"] = value
        elif key in CHECKER_KEYS and meta["checker"] is None:
            meta["checker"] = value
        elif key in KIND_KEYS and meta["kindHint"] is None:
            meta["kindHint"] = value
        elif key in COUNT_KEYS:
            meta["declaredViolationCount"] = _leading_int(value)
        elif "error" in key:
            meta["declaredErrors"] = _leading_int(value)
        elif "warning" in key:
            meta["declaredWarnings"] = _leading_int(value)
    return meta


def _leading_int(value: str) -> int | None:
    found = re.search(r"\d+", value)
    return int(found.group()) if found else None


def parse_rule_report(
    text: str,
    *,
    report_name: str = "",
    expected_design: str = "",
    expected_designs: list[str] | None = None,
) -> dict[str, Any]:
    """解析原生规则检查报告文本；结构不明时显式声明「无证据」，不返回空结果冒充通过。"""
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    wanted = [d for d in (expected_designs or []) if str(d).strip()]
    if expected_design.strip() and expected_design.strip() not in wanted:
        wanted.insert(0, expected_design.strip())
    meta = _metadata(lines)
    kind = _classify_kind(" ".join(x for x in (meta.get("kindHint"), meta.get("design"), text[:4000]) if x))
    default_severity = "error" if kind == "drc" else "warning"
    blocks = _parse_blocks(lines, default_severity)
    violations = blocks["violations"]
    cleared = blocks["cleared"]
    ambiguous = blocks["ambiguous"]
    recognized = blocks["recognized"]
    unrecognized = blocks["unrecognized"]
    truncated = len(violations) > MAX_VIOLATIONS

    declared = meta.get("declaredViolationCount")
    reasons: list[str] = []
    structure_seen = bool(recognized) or bool(meta.get("design")) or declared is not None or bool(cleared)
    coverage_declared = declared == 0 or bool(cleared)
    if not violations and not coverage_declared:
        reasons.append("未解析到违规条目，报告也没有声明总数或逐条「无违规」的规则，无法判定「无违规」")
    if not violations and declared:
        reasons.append(f"报告声明 {declared} 条违规，但没有任何条目可解析")
    if declared is not None and declared != len(violations):
        reasons.append(f"报告声明 {declared} 条，实际解析 {len(violations)} 条")
    if ambiguous:
        reasons.append(f"{len(ambiguous)} 个规则块既无违规描述也无「无违规」标记，未计入任何结论")
    allowed = [_basename(d).lower() for d in wanted if _basename(d)]
    report_design = _basename(str(meta["design"])).lower() if meta.get("design") else ""
    if allowed and meta.get("design") and report_design not in allowed:
        reasons.append(f"报告目标为 {meta['design']}，与当前版本任一文档都不一致（{', '.join(allowed)}）")
    elif allowed and not meta.get("design"):
        reasons.append("报告未声明目标设计，无法绑定到当前快照版本")
    if truncated:
        reasons.append(f"违规条数超过 {MAX_VIOLATIONS}，仅保留前 {MAX_VIOLATIONS} 条")

    if not structure_seen:
        completeness = "unsupported"
    elif reasons:
        completeness = "partial"
    else:
        completeness = "complete"

    unbound = any(r.startswith(("报告目标为", "报告未声明目标设计")) for r in reasons)
    design_bound = not unbound
    # evidenceUsable：已解析条目可以作为证据引用；assertionAllowed：报告覆盖范围已与声明对账
    evidence_usable = completeness != "unsupported" and design_bound
    assertion_allowed = completeness == "complete" and design_bound

    stats = {
        "lines": len(lines),
        "violationBlocks": len(violations),
        "clearedRuleCount": len(cleared),
        "ambiguousBlockCount": len(ambiguous),
        "recognizedKeys": sorted(recognized),
        "unrecognizedKeys": sorted(unrecognized)[:20],
    }
    return {
        "adapter": ADAPTER_VERSION,
        "reportName": report_name,
        "reportKind": kind,
        "generatedAt": meta.get("generatedAt"),
        "design": meta.get("design"),
        "checker": meta.get("checker"),
        "declaredViolationCount": declared,
        "declaredErrors": meta.get("declaredErrors"),
        "declaredWarnings": meta.get("declaredWarnings"),
        "violations": violations[:MAX_VIOLATIONS],
        "clearedRules": cleared[:MAX_VIOLATIONS],
        "ambiguousBlocks": ambiguous[:MAX_VIOLATIONS],
        "truncated": truncated,
        "stats": stats,
        "contract": {
            "sourceKind": "native_rule_report",
            "adapter": ADAPTER_VERSION,
            "reportKind": kind,
            "completeness": completeness,
            "capabilities": ["native_rule_report"] if completeness != "unsupported" else [],
            "missingFields": [] if completeness == "complete" else ["native_rule_violations"],
            "evidenceUsable": evidence_usable,
            "assertionAllowed": assertion_allowed,
            "designBound": design_bound,
            "reasons": reasons,
            "evidenceRefs": [f"report:{report_name or 'inline'}"] if report_name else ["report:inline"],
        },
    }


def _basename(value: str) -> str:
    return str(value).replace("\\", "/").rstrip("/").split("/")[-1]


def native_findings(parsed: dict[str, Any], *, snapshot_id: str = "") -> list[dict[str, Any]]:
    """原生违规条目 → 统一 findings（category=native，不参与确定性规则计数）。"""
    contract = parsed.get("contract") or {}
    if not contract.get("evidenceUsable"):
        return []
    kind = str(parsed.get("reportKind") or "unknown")
    report = str(parsed.get("reportName") or "inline")
    findings: list[dict[str, Any]] = []
    for index, violation in enumerate(parsed.get("violations") or []):
        rule_name = _clean(str(violation.get("rule") or "")) or kind.upper()
        message = _clean(str(violation.get("violation") or ""))
        line_number = violation.get("lineNumber")
        severity = str(violation.get("severity") or "warning")
        refs = [str(r) for r in (violation.get("objectRefs") or [])]
        digest = hashlib.sha1(
            f"{report}|{line_number}|{rule_name}|{message}".encode("utf-8")
        ).hexdigest()[:12]
        findings.append({
            "findingId": f"native_{kind}:{digest}",
            "ruleId": f"native_{kind}",
            "rule": f"native_{kind}",
            "ruleVersion": ADAPTER_VERSION,
            "category": "native",
            "severity": severity,
            "title": f"原生 {kind.upper()}：{rule_name}"[:200],
            "detail": (message or "报告未提供描述")[:1000],
            "refs": refs,
            "objectRefs": refs,
            "evidenceRefs": [f"report:{report}#line={line_number}"],
            "snapshotId": snapshot_id,
            "count": 1,
            "actual": message or None,
            "expected": None,
            "unit": "",
            "nativeRule": rule_name,
            "location": violation.get("location"),
            "layer": violation.get("layer"),
            "provenance": {
                "sourceKind": "native_rule_report",
                "adapter": ADAPTER_VERSION,
                "report": report,
                "line": line_number,
                "checker": parsed.get("checker"),
                "generatedAt": parsed.get("generatedAt"),
                "design": parsed.get("design"),
                "index": index,
            },
            "proposalRef": None,
        })
    findings.sort(key=lambda f: (_SEVERITY_ORDER.get(f["severity"], 9), f["title"]))
    return findings


def native_rule_run(parsed: dict[str, Any]) -> dict[str, Any]:
    """把适配器结果表达成一条「规则运行」，让 partial/blocked 与「通过」区分开。"""
    contract = parsed.get("contract") or {}
    completeness = str(contract.get("completeness") or "unsupported")
    kind = str(parsed.get("reportKind") or "unknown")
    count = len(parsed.get("violations") or [])
    declared = parsed.get("declaredViolationCount")
    notes = "；".join(contract.get("reasons") or [])
    if not contract.get("evidenceUsable"):
        status = "insufficient_data"
        reason = notes or "报告结构无法识别，未执行任何原生检查结论判定"
    elif count:
        status = "fail"
        reason = f"原生报告给出 {count} 条违规" + (f"（报告声明 {declared} 条）" if declared != count else "")
    elif contract.get("assertionAllowed"):
        status = "pass"
        cleared_count = len(parsed.get("clearedRules") or [])
        basis = f"报告声明 0 条违规" if declared == 0 else f"{cleared_count} 条规则标记为无违规"
        reason = f"原生报告已解析且与声明对账（{basis}）"
    else:
        status = "insufficient_data"
        reason = notes or "报告未声明违规总数，无法判定「无违规」"
    return {
        "ruleId": f"native_{kind}",
        "ruleVersion": ADAPTER_VERSION,
        "category": "native",
        "severity": "error",
        "title": f"Altium 原生 {'DRC' if kind == 'drc' else 'ERC' if kind == 'erc' else '规则'}检查报告",
        "status": status,
        "count": count,
        "reason": reason,
        "requires": ["native_rule_report"],
        "parameters": {
            "reportName": parsed.get("reportName"),
            "generatedAt": parsed.get("generatedAt"),
            "design": parsed.get("design"),
            "checker": parsed.get("checker"),
            "declaredViolationCount": parsed.get("declaredViolationCount"),
            "clearedRuleCount": len(parsed.get("clearedRules") or []),
            "ambiguousBlockCount": len(parsed.get("ambiguousBlocks") or []),
            "completeness": completeness,
            "unrecognizedKeys": (parsed.get("stats") or {}).get("unrecognizedKeys") or [],
        },
    }


def merge_native_reports(result: dict[str, Any], reports: list[dict[str, Any]]) -> dict[str, Any]:
    """把已解析的原生报告并入统一审查结果（findings/counts/ruleRuns）。

    规则：
    - ``evidenceUsable=false`` 的报告仍记录在 nativeReports.skipped，但不产生 findings；
    - 只要有报告存在且 ``assertionAllowed=false``，运行状态最多为 ``partial``，
      不能把「报告没给出可核对结论」当成「原生检查通过」；
    - 确定性规则与原生规则分别保留 category，不混成同一来源。
    """
    if not reports:
        result["nativeReports"] = {"used": [], "skipped": []}
        return result
    findings = list(result.get("findings") or [])
    rule_runs = list(result.get("ruleRuns") or [])
    counts = {"error": 0, "warning": 0, "info": 0}
    for finding in findings:
        counts[finding.get("severity", "info")] = counts.get(finding.get("severity", "info"), 0) + 1
    used: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    native_assertion = True
    snapshot_id = str(result.get("snapshotId") or "")
    for report in reports:
        contract = report.get("contract") or {}
        meta = {
            "reportName": report.get("reportName") or "",
            "reportKind": report.get("reportKind") or "unknown",
            "design": report.get("design") or "",
            "generatedAt": report.get("generatedAt") or "",
            "declaredViolationCount": report.get("declaredViolationCount"),
            "parsedViolationCount": len(report.get("violations") or []),
            "completeness": contract.get("completeness"),
            "assertionAllowed": bool(contract.get("assertionAllowed")),
            "designBound": bool(contract.get("designBound")),
            "reasons": contract.get("reasons") or [],
        }
        if not contract.get("evidenceUsable"):
            skipped.append(meta)
            continue
        if not contract.get("assertionAllowed"):
            native_assertion = False
        used.append(meta)
        report_findings = native_findings(report, snapshot_id=snapshot_id)
        findings.extend(report_findings)
        for finding in report_findings:
            counts[finding.get("severity", "info")] = counts.get(finding.get("severity", "info"), 0) + 1
        rule_runs.append(native_rule_run(report))
    findings.sort(key=lambda f: (_SEVERITY_ORDER.get(f.get("severity", "info"), 9),
                                 str(f.get("ruleId") or "")))
    result["findings"] = findings
    result["counts"] = counts
    result["ruleRuns"] = rule_runs
    run_summary = {"pass": 0, "fail": 0, "notApplicable": 0, "insufficientData": 0}
    for run in rule_runs:
        key = {"pass": "pass", "fail": "fail", "not_applicable": "notApplicable",
               "insufficient_data": "insufficientData"}.get(str(run.get("status")), "insufficientData")
        run_summary[key] += 1
    result["summary"] = run_summary
    result["nativeReports"] = {"used": used, "skipped": skipped}
    if result.get("status") == "completed" and (any(not r["assertionAllowed"] for r in used) or skipped):
        result["status"] = "partial"
    if not native_assertion and result.get("status") == "completed":
        result["status"] = "partial"
    return result
