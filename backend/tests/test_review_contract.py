"""S1 审查契约：运行状态、规则状态、证据字段与缺失数据语义。"""

from app.services.files.review import ANALYZERS, RULESET_VERSION, run_review

DEFECT = {
    "components": [
        {"designator": "R1", "value": "", "footprint": "0603"},
        {"designator": "R1", "value": "10k", "footprint": ""},
        {"designator": "C1", "value": "100n", "footprint": "0603"},
    ],
    "nets": [{"name": "N$1", "terminalCount": 1}],
    "bom": [{"designator": "R1", "value": "10k", "footprint": "0603", "dnp": True}],
    "pcbs": [{"name": "B.PcbDoc", "board": {"outlineRectMils": [0, 0, 1000, 800]}}],
    "warnings": [],
    "netSemantics": {"connectivityKind": "compiled_netlist", "pinCountAvailable": True},
}


def test_run_review_completed_with_evidence_fields():
    result = run_review(DEFECT, snapshot_id="proj:v1")
    assert result["status"] == "completed"
    assert result["rulesetVersion"] == RULESET_VERSION
    assert result["summary"]["fail"] > 0
    for finding in result["findings"]:
        assert finding["findingId"].startswith(finding["ruleId"])
        assert finding["ruleVersion"]
        assert finding["category"] in ("deterministic", "heuristic", "advisory")
        assert finding["objectRefs"] and finding["evidenceRefs"]
        assert finding["snapshotId"] == "proj:v1"
        assert finding["proposalRef"] is None


def test_rule_runs_distinguish_pass_fail_not_applicable_and_insufficient():
    result = run_review(DEFECT, snapshot_id="proj:v1")
    by_rule = {run["ruleId"]: run for run in result["ruleRuns"]}
    assert by_rule["duplicate_designator"]["status"] == "fail"
    assert by_rule["board_outline_missing"]["status"] == "pass"
    assert by_rule["single_terminal_net"]["status"] == "fail"

    label_snapshot = {
        "components": [{"designator": "U1", "value": "MCU", "footprint": "LQFP"}],
        "nets": [{"name": "VCC", "labelOccurrenceCount": 1}],
        "bom": [{"designator": "U1", "value": "MCU", "footprint": "LQFP"}],
        "pcbs": [],
        "netSemantics": {"connectivityKind": "label_occurrences", "pinCountAvailable": False},
    }
    label_result = run_review(label_snapshot, snapshot_id="proj:v2")
    label_runs = {run["ruleId"]: run for run in label_result["ruleRuns"]}
    assert label_runs["single_terminal_net"]["status"] == "insufficient_data"
    assert "非编译网表" in label_runs["single_terminal_net"]["reason"]
    assert label_result["status"] == "partial"
    # 证据不足时不能产出「单端网络」finding
    assert not any(f["ruleId"] == "single_terminal_net" for f in label_result["findings"])

    partial = {**DEFECT, "netSemantics": {"connectivityKind": "partial_netlist", "pinCountAvailable": False}}
    partial_result = run_review(partial, snapshot_id="proj:v3")
    partial_runs = {run["ruleId"]: run for run in partial_result["ruleRuns"]}
    assert partial_runs["single_terminal_net"]["status"] == "insufficient_data"
    assert "partial_netlist" in partial_runs["single_terminal_net"]["reason"]


def test_missing_snapshot_fields_block_rules_instead_of_passing():
    result = run_review({"project": {"name": "empty"}}, snapshot_id="proj:v0")
    assert result["status"] in ("partial", "blocked")
    statuses = {run["ruleId"]: run["status"] for run in result["ruleRuns"]}
    assert statuses["duplicate_designator"] == "insufficient_data"
    assert statuses["bom_missing_row"] == "insufficient_data"
    assert statuses["single_terminal_net"] == "insufficient_data"
    # 解析告警规则没有必需数据，仍可执行
    assert statuses["parse_warnings"] == "pass"
    assert result["findings"] == []


def test_analyzer_subsets_are_registered_and_selectable():
    assert set(ANALYZERS["bom_consistency_v1"]["rules"]) >= {"bom_missing_row", "missing_value"}
    result = run_review(DEFECT, snapshot_id="proj:v1", analyzer_ids=["bom_consistency_v1"])
    assert {run["ruleId"] for run in result["ruleRuns"]} == set(ANALYZERS["bom_consistency_v1"]["rules"])
    assert {f["ruleId"] for f in result["findings"]} <= set(ANALYZERS["bom_consistency_v1"]["rules"])


def test_report_marks_partial_review_as_not_pass():
    from app.services.files.review import report_markdown

    result = run_review({"components": [], "nets": [], "bom": [], "pcbs": []}, snapshot_id="p:v1")
    text = report_markdown(
        "demo", snapshot_version=1, ruleset_version=result["rulesetVersion"],
        counts=result["counts"], findings=result["findings"], created_at="2026-11-05T00:00:00",
        status=result["status"], rule_runs=result["ruleRuns"], data_source={"completeness": "partial"},
    )
    assert "运行状态：" in text
    assert "不能视为「无问题」结论" in text or "没有可判定的问题" in text
