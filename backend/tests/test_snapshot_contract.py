"""S0 数据契约：来源、能力、缺失字段、网络语义与单位。"""

from app.services.files.contracts import (
    live_contract,
    net_semantics_compiled,
    net_semantics_labels,
    snapshot_contract,
)


SNAPSHOT = {
    "schema": "aidrive.snapshot.v1",
    "sourceKind": "offline_snapshot",
    "capturedAt": "2026-11-05T00:00:00+00:00",
    "completeness": "partial",
    "components": [{"designator": "U1", "value": "MCU", "footprint": "LQFP"}],
    "nets": [{"name": "VCC", "terminalCount": 3, "terminals": [{"designator": "U1", "pin": "1"}]}],
    "bom": [{"designator": "U1", "value": "MCU", "footprint": "LQFP"}],
    "pcbs": [{"name": "B.PcbDoc", "board": {"outlineRectMils": [0, 0, 1000, 800]}}],
    "warnings": ["PCB 渲染降级"],
}


def test_snapshot_contract_declares_source_capabilities_and_missing_fields():
    contract = snapshot_contract(SNAPSHOT, project_id="p1", version=3)
    assert contract["snapshotId"] == "p1:v3"
    assert contract["sourceKind"] == "offline_snapshot"
    assert contract["completeness"] == "partial"
    assert "compiled_connectivity" in contract["capabilities"]
    assert "board_outline" in contract["capabilities"]
    assert "component_placements" in contract["missingFields"]
    assert contract["netSemantics"]["connectivityKind"] == "compiled_netlist"
    assert contract["netSemantics"]["pinCountAvailable"] is True
    assert contract["units"]["length"] == "mils"
    assert contract["evidenceRefs"] == ["snapshot:p1:v3"]


def test_snapshot_contract_flags_label_semantics_and_missing_connectivity():
    snapshot = {
        "components": [{"designator": "U1"}],
        "nets": [{"name": "VCC", "labelOccurrenceCount": 1}],
        "bom": [],
        "pcbs": [],
        "warnings": [],
    }
    contract = snapshot_contract(snapshot, project_id="p2", version=1)
    assert contract["netSemantics"]["connectivityKind"] == "label_occurrences"
    assert contract["netSemantics"]["pinCountAvailable"] is False
    assert "bom" in contract["missingFields"]
    assert "pcbs" in contract["missingFields"]


def test_empty_snapshot_is_unsupported_not_complete():
    contract = snapshot_contract({}, project_id="p3", version=1)
    assert contract["completeness"] == "unsupported"
    assert set(contract["missingFields"]) >= {"components", "bom", "nets", "pcbs"}


def test_live_contract_never_offers_pin_counts():
    contract = live_contract({"document": {"name": "B.PcbDoc"}, "schematic": {}}, connection_id="c1")
    assert contract["sourceKind"] == "live_altium"
    assert contract["completeness"] == "partial"
    assert contract["netSemantics"]["connectivityKind"] == "label_occurrences"
    assert contract["netSemantics"]["pinCountAvailable"] is False
    assert "compiled_connectivity" in contract["missingFields"]


def test_semantics_constants_are_explicit():
    assert net_semantics_compiled()["pinCountAvailable"] is True
    assert net_semantics_labels()["pinCountAvailable"] is False
