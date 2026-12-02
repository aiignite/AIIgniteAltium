"""结构化审查输出校验：模型只能引用分析器事实，不能改写测量值/状态/来源。"""

from app.services.files.review_output import OUTPUT_SCHEMA, validate_design_review_output

FINDINGS = [
    {
        "findingId": "missing_value:abc123",
        "ruleId": "missing_value",
        "ruleVersion": "1.0.0",
        "severity": "warning",
        "objectRefs": ["R1"],
        "evidenceRefs": ["snapshot:p1:v1#missing_value"],
        "actual": 1,
        "expected": 0,
        "unit": "count",
        "snapshotId": "p1:v1",
    }
]


def test_valid_output_referencing_real_findings():
    payload = {
        "status": "completed",
        "findings": [
            {"findingId": "missing_value:abc123", "ruleId": "missing_value",
             "ruleVersion": "1.0.0", "severity": "warning", "objectRefs": ["R1"],
             "evidenceRefs": ["snapshot:p1:v1#missing_value"], "actual": 1, "expected": 0,
             "explanation": "R1 未填写值"},
        ],
        "conclusion": "需补充 R1 的阻值",
    }
    result = validate_design_review_output(payload, FINDINGS, snapshot_id="p1:v1")
    assert result["valid"] is True and result["schema"] == OUTPUT_SCHEMA
    assert result["checkedFindings"] == 1


def test_unknown_finding_is_rejected():
    payload = {"status": "completed", "findings": [{"findingId": "made-up:1"}]}
    result = validate_design_review_output(payload, FINDINGS, snapshot_id="p1:v1")
    assert result["valid"] is False
    assert result["unknownFindingIds"] == ["made-up:1"]


def test_model_cannot_rewrite_severity_measurement_or_evidence():
    payload = {
        "status": "completed",
        "findings": [{
            "findingId": "missing_value:abc123",
            "severity": "info",
            "actual": 0,
            "objectRefs": ["R1", "U9"],
            "evidenceRefs": ["snapshot:p1:v1#missing_value", "report:fake"],
        }],
    }
    errors = " | ".join(validate_design_review_output(payload, FINDINGS, snapshot_id="p1:v1")["errors"])
    assert "severity" in errors
    assert "actual" in errors
    assert "objectRefs" in errors and "U9" in errors
    assert "evidenceRefs" in errors and "report:fake" in errors


def test_duplicate_and_malformed_items_are_reported():
    payload = {"status": "unknown", "findings": [
        "not-an-object",
        {"findingId": "missing_value:abc123"},
        {"findingId": "missing_value:abc123"},
    ]}
    result = validate_design_review_output(payload, FINDINGS, snapshot_id="p1:v1")
    errors = " | ".join(result["errors"])
    assert "status 非法" in errors
    assert "必须是对象" in errors
    assert "重复" in errors
