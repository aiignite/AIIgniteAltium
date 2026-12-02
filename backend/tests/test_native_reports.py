"""原生 ERC/DRC 报告适配器：核心风险是「解析失败被当成设计通过」，测试锁定该行为。"""

from __future__ import annotations

from app.services.files.native_reports import (
    native_findings,
    native_rule_run,
    parse_rule_report,
)

DRC_REPORT = """
------------------------------------------------------------
Altium Designer Design Rule Check Report
Date : 2026-10-31 09:12:44
Design : SensorBoard.PcbDoc
Rules : All
------------------------------------------------------------

Violations count : 2

** Error Report **
Rule Detail : Clearance Constraint (Gap=0.152mm) (Between all), (To=all)
Violation : Between Pad R14-1 (4050mil, 2130mil) on (Top Layer) and Pad U3-7 (4044mil, 2126mil) on (Top Layer)
Location : (4047mil, 2128mil)

Rule Detail : Short-Circuit Test (Conditions-All) on (Top Layer)
Violation : Between Pad C2-2 on Net GND and Track on Net 5V on (Top Layer)
Location : (1200mil, 3300mil)
"""

ERC_REPORT = """
------------------------------------------------------------
Electrical Rules Check report
Date : 2026-10-30 18:02:10
Design : SensorBoard.PrjPcb
------------------------------------------------------------

Violations count : 1

Warning : Net has only one pin (Net : /SPI_CLK)
Rule : Net Voltage Level (No Driver)
Location : (0mil, 0mil)
"""


def test_drc_report_parses_violations_and_binds_design():
    parsed = parse_rule_report(DRC_REPORT, report_name="SensorBoard.DRC",
                               expected_designs=["SensorBoard.PcbDoc"])

    assert parsed["reportKind"] == "drc"
    assert parsed["declaredViolationCount"] == 2
    assert len(parsed["violations"]) == 2
    assert parsed["contract"]["completeness"] == "complete"
    assert parsed["contract"]["assertionAllowed"] is True
    assert parsed["contract"]["designBound"] is True
    assert parsed["generatedAt"] == "2026-10-31 09:12:44"


def test_findings_carry_objects_and_report_line_provenance():
    parsed = parse_rule_report(DRC_REPORT, report_name="SensorBoard.DRC")
    findings = native_findings(parsed, snapshot_id="p1:v3")

    assert len(findings) == 2
    first = findings[0]
    assert first["category"] == "native"
    assert first["ruleId"] == "native_drc"
    assert first["snapshotId"] == "p1:v3"
    assert "R14-1" in first["objectRefs"] and "U3-7" in first["objectRefs"]
    assert first["evidenceRefs"][0].startswith("report:SensorBoard.DRC#line=")
    assert first["provenance"]["design"] == "SensorBoard.PcbDoc"
    # 无对象可提取时退化为行锚点，绝不静默丢弃
    assert all(f["objectRefs"] for f in findings)


def test_erc_report_is_separate_kind():
    parsed = parse_rule_report(ERC_REPORT, report_name="SensorBoard.ERC")
    run = native_rule_run(parsed)

    assert parsed["reportKind"] == "erc"
    assert len(parsed["violations"]) == 1
    assert parsed["violations"][0]["severity"] == "warning"
    assert run["ruleId"] == "native_erc"
    assert run["status"] == "fail"


def test_unrecognizable_text_never_claims_pass():
    parsed = parse_rule_report("some exported nonsense\nnot a rule report\n", report_name="junk.txt")
    run = native_rule_run(parsed)

    assert parsed["violations"] == []
    assert parsed["contract"]["completeness"] == "unsupported"
    assert parsed["contract"]["assertionAllowed"] is False
    assert run["status"] == "insufficient_data"
    assert native_findings(parsed) == []


def test_declared_count_mismatch_downgrades_to_partial():
    truncated_report = DRC_REPORT.replace("Violations count : 2", "Violations count : 37")
    parsed = parse_rule_report(truncated_report, report_name="SensorBoard.DRC")
    run = native_rule_run(parsed)

    assert len(parsed["violations"]) == 2
    assert parsed["contract"]["completeness"] == "partial"
    assert parsed["contract"]["assertionAllowed"] is False
    # 少解析不等于没证据：已解析出的违规仍然要出现在 findings 里
    assert parsed["contract"]["evidenceUsable"] is True
    assert len(native_findings(parsed)) == 2
    assert run["status"] == "fail"
    assert "报告声明 37 条" in run["reason"]


def test_per_rule_clear_marker_counts_as_declared_coverage():
    report = """
Design : SensorBoard.PcbDoc
Rule Detail : Clearance Constraint (Gap=0.152mm)
Rule is Clear
Rule Detail : Short-Circuit Test
Rule is Clear
"""
    parsed = parse_rule_report(report, report_name="SensorBoard.DRC",
                               expected_designs=["SensorBoard.PcbDoc"])
    run = native_rule_run(parsed)

    assert parsed["violations"] == []
    assert len(parsed["clearedRules"]) == 2
    assert parsed["contract"]["completeness"] == "complete"
    assert run["status"] == "pass"


def test_rule_block_without_verdict_is_neither_violation_nor_pass():
    report = """
Design : SensorBoard.PcbDoc
Rule Detail : Clearance Constraint (Gap=0.152mm)
Rule Detail : Width Constraint (Min=0.152mm)
"""
    parsed = parse_rule_report(report, report_name="SensorBoard.DRC",
                               expected_designs=["SensorBoard.PcbDoc"])
    run = native_rule_run(parsed)

    # 既没标 clear 也没给违规文本：不能替 Altium 猜结论
    assert parsed["violations"] == []
    assert parsed["clearedRules"] == []
    assert len(parsed["ambiguousBlocks"]) == 2
    assert run["status"] == "insufficient_data"


def test_summary_counts_are_not_mistaken_for_violations():
    report = """
Design : SensorBoard.PcbDoc
Rule Detail : Clearance Constraint (Gap=0.152mm)
Errors : 0
Warnings : 0
"""
    parsed = parse_rule_report(report, report_name="SensorBoard.DRC")

    assert parsed["violations"] == []
    assert parsed["clearedRules"] == []


def test_empty_report_is_not_a_pass():
    parsed = parse_rule_report("", report_name="SensorBoard.DRC")
    assert parsed["contract"]["completeness"] == "unsupported"
    assert native_rule_run(parsed)["status"] == "insufficient_data"


def test_report_without_design_is_unbound_to_snapshot():
    parsed = parse_rule_report(DRC_REPORT.replace("Design : SensorBoard.PcbDoc\n", ""),
                               report_name="SensorBoard.DRC", expected_designs=["SensorBoard.PcbDoc"])

    assert parsed["contract"]["designBound"] is False
    assert parsed["contract"]["evidenceUsable"] is False
    assert native_findings(parsed) == []


def test_report_from_other_design_is_not_bound_to_this_version():
    parsed = parse_rule_report(DRC_REPORT, report_name="SensorBoard.DRC",
                               expected_designs=["OtherBoard.PcbDoc"])
    findings = native_findings(parsed)
    run = native_rule_run(parsed)

    assert parsed["contract"]["designBound"] is False
    assert parsed["contract"]["assertionAllowed"] is False
    assert findings == []
    assert run["status"] == "insufficient_data"


def test_clean_report_without_violations_is_a_real_pass():
    report = DRC_REPORT.split("** Error Report **")[0] + "\nViolations count : 0\nRule is Clear\n"
    parsed = parse_rule_report(report, report_name="SensorBoard.DRC",
                               expected_designs=["SensorBoard.PcbDoc"])
    run = native_rule_run(parsed)

    assert parsed["violations"] == []
    assert parsed["contract"]["completeness"] == "complete"
    assert run["status"] == "pass"


def test_report_binds_when_any_snapshot_document_matches():
    parsed = parse_rule_report(DRC_REPORT, report_name="SensorBoard.DRC",
                               expected_designs=["Board.PcbDoc", "sensorboard.pcbdoc"])

    assert parsed["contract"]["designBound"] is True
    assert parsed["contract"]["completeness"] == "complete"


def test_unrecognized_keys_are_reported_instead_of_dropped():
    report = DRC_REPORT + "\nOwner Field : somebody\nSheet Number : 3\n"
    parsed = parse_rule_report(report, report_name="SensorBoard.DRC")

    assert "owner field" in parsed["stats"]["unrecognizedKeys"]
    assert "sheet number" in parsed["stats"]["unrecognizedKeys"]
