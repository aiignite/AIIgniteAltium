"""structured output 校验（design_review_v1）。

模型可以解释和排序发现，但**不能改写**分析器返回的 findingId、规则版本、严重级别、
测量值与证据引用。本模块提供可复用的 schema + 引用存在性校验；调用方在展示结构化
审查输出前必须通过校验，否则展示失败/部分结果，而不是把自由文本当成测量结论。
"""

from __future__ import annotations

from typing import Any

OUTPUT_SCHEMA = "design_review_v1"
SEVERITIES = {"error", "warning", "info"}
RUN_STATUSES = {"completed", "partial", "blocked", "failed"}


def _same(expected: Any, actual: Any) -> bool:
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)) \
            and not isinstance(expected, bool) and not isinstance(actual, bool):
        return abs(float(expected) - float(actual)) < 1e-6
    return expected == actual


def validate_design_review_output(
    payload: Any,
    findings: list[dict[str, Any]],
    *,
    snapshot_id: str = "",
) -> dict[str, Any]:
    """校验模型的结构化审查输出；返回错误列表，不修改输入。"""
    errors: list[str] = []
    if not isinstance(payload, dict):
        return {"valid": False, "schema": OUTPUT_SCHEMA, "snapshotId": snapshot_id,
                "errors": ["输出必须是 JSON 对象"]}
    status = payload.get("status")
    if status is not None and status not in RUN_STATUSES:
        errors.append(f"status 非法：{status}")
    items = payload.get("findings")
    if not isinstance(items, list):
        errors.append("findings 必须是数组")
        items = []

    by_id = {str(f.get("findingId")): f for f in findings if isinstance(f, dict) and f.get("findingId")}
    seen: set[str] = set()
    unknown: list[str] = []
    for index, item in enumerate(items):
        prefix = f"findings[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix} 必须是对象")
            continue
        finding_id = str(item.get("findingId") or "")
        if not finding_id:
            errors.append(f"{prefix} 缺少 findingId")
            continue
        if finding_id in seen:
            errors.append(f"{prefix} findingId 重复：{finding_id}")
            continue
        seen.add(finding_id)
        source = by_id.get(finding_id)
        if source is None:
            unknown.append(finding_id)
            errors.append(f"{prefix} 引用了不存在的 findingId：{finding_id}")
            continue
        for field in ("ruleId", "ruleVersion", "severity"):
            if field in item and item[field] != source.get(field):
                errors.append(
                    f"{prefix}.{field} 与分析器不一致：模型 {item[field]!r}，分析器 {source.get(field)!r}"
                )
        if item.get("severity") and item["severity"] not in SEVERITIES:
            errors.append(f"{prefix}.severity 非法：{item['severity']}")
        for field in ("objectRefs", "evidenceRefs"):
            if field in item:
                value = item[field]
                if not isinstance(value, list):
                    errors.append(f"{prefix}.{field} 必须是数组")
                    continue
                allowed = set(source.get(field) or [])
                extra = [ref for ref in value if ref not in allowed]
                if extra:
                    errors.append(f"{prefix}.{field} 包含分析器未返回的引用：{', '.join(map(str, extra))[:300]}")
        for field in ("actual", "expected", "unit"):
            if field in item and not _same(item[field], source.get(field)):
                errors.append(
                    f"{prefix}.{field} 被改写：模型 {item[field]!r}，分析器 {source.get(field)!r}"
                )
        if source.get("snapshotId") and snapshot_id and source["snapshotId"] != snapshot_id:
            errors.append(f"{prefix} 的 snapshotId 与当前快照不一致")

    return {
        "valid": not errors,
        "schema": OUTPUT_SCHEMA,
        "snapshotId": snapshot_id,
        "checkedFindings": len(items),
        "unknownFindingIds": unknown,
        "errors": errors,
    }
