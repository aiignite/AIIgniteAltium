"""S2 原生报告接入：报告必须绑定快照版本；解析失败不能当作设计通过。"""

import json

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import settings
from app.services.files import jobs, parse_service
from conftest import auth

PREFIX = "/api/v1"

SNAPSHOT = {
    "schema": "aidrive.snapshot.v1",
    "project": {"name": "native"},
    "stats": {"componentCount": 1, "netCount": 1, "bomRowCount": 1},
    "components": [{"designator": "R1", "value": "10k", "footprint": "0603"}],
    "nets": [{"name": "GND", "terminalCount": 2}],
    "bom": [{"designator": "R1", "value": "10k", "footprint": "0603", "dnp": False}],
    "pcbs": [{"name": "SensorBoard.PcbDoc", "board": {"outlineRectMils": [0, 0, 1000, 800]}}],
    "warnings": [],
    "completeness": "complete",
    "netSemantics": {"connectivityKind": "compiled_netlist", "pinCountAvailable": True},
}

DRC_REPORT = """
Altium Designer Design Rule Check Report
Date : 2026-10-31 09:12:44
Design : SensorBoard.PcbDoc

Violations count : 1

Rule Detail : Clearance Constraint (Gap=0.152mm)
Violation : Between Pad R14-1 (4050mil, 2130mil) on (Top Layer) and Pad U3-7 (4044mil, 2126mil)
Location : (4047mil, 2128mil)
"""


def _factory(db):
    return async_sessionmaker(db.bind, expire_on_commit=False)


async def test_native_report_is_bound_to_snapshot_and_merged_into_review(api, actors, db, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    response = await api.post(
        PREFIX + "/files/projects",
        headers=auth(actors["alice"]),
        data={"name": "native"},
        files={"files": ("native.snapshot.json", json.dumps(SNAPSHOT).encode(), "application/json")},
    )
    project_id = response.json()["id"]
    assert await jobs.process_next(async_sessionmaker(db.bind, expire_on_commit=False), parse_service.run_parse_job) is True

    uploaded = await api.post(
        PREFIX + f"/files/projects/{project_id}/native-reports",
        headers=auth(actors["alice"]),
        json={"name": "SensorBoard.DRC", "content": DRC_REPORT, "expectedDesign": "SensorBoard.PcbDoc"},
    )
    assert uploaded.status_code == 200
    body = uploaded.json()
    assert body["reportKind"] == "drc"
    assert body["contract"]["designBound"] is True
    assert body["contract"]["completeness"] == "complete"
    assert body["snapshotVersion"] == 1

    review = await api.post(PREFIX + f"/files/projects/{project_id}/reviews", headers=auth(actors["alice"]))
    assert review.status_code == 200
    result = review.json()
    native = [f for f in result["findings"] if f["category"] == "native"]
    assert native and native[0]["ruleId"] == "native_drc"
    assert native[0]["evidenceRefs"][0].startswith("report:SensorBoard.DRC#line=")
    assert any(run["ruleId"] == "native_drc" and run["status"] == "fail" for run in result["summary"]["ruleRuns"])
    assert result["summary"]["nativeReports"]["used"][0]["reportName"] == "SensorBoard.DRC"
    assert result["counts"]["error"] >= 1

    listed = await api.get(PREFIX + f"/files/projects/{project_id}/native-reports", headers=auth(actors["alice"]))
    assert len(listed.json()) == 1
    assert (await api.get(
        PREFIX + f"/files/projects/{project_id}/native-reports", headers=auth(actors["bob"])
    )).status_code == 404

    assert (await api.delete(
        PREFIX + f"/files/projects/{project_id}/native-reports/{body['id']}", headers=auth(actors["alice"])
    )).status_code == 200
    after = await api.post(PREFIX + f"/files/projects/{project_id}/reviews", headers=auth(actors["alice"]))
    assert not [f for f in after.json()["findings"] if f["category"] == "native"]


async def test_unbound_native_report_is_not_used_as_evidence(api, actors, db, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    response = await api.post(
        PREFIX + "/files/projects",
        headers=auth(actors["alice"]),
        data={"name": "native"},
        files={"files": ("native.snapshot.json", json.dumps(SNAPSHOT).encode(), "application/json")},
    )
    project_id = response.json()["id"]
    assert await jobs.process_next(async_sessionmaker(db.bind, expire_on_commit=False), parse_service.run_parse_job) is True

    uploaded = await api.post(
        PREFIX + f"/files/projects/{project_id}/native-reports",
        headers=auth(actors["alice"]),
        json={"name": "Other.DRC", "content": DRC_REPORT, "expectedDesign": "OtherBoard.PcbDoc"},
    )
    assert uploaded.status_code == 200
    contract = uploaded.json()["contract"]
    assert contract["designBound"] is False and contract["evidenceUsable"] is False

    review = await api.post(PREFIX + f"/files/projects/{project_id}/reviews", headers=auth(actors["alice"]))
    result = review.json()
    assert not [f for f in result["findings"] if f["category"] == "native"]
    assert result["summary"]["nativeReports"]["skipped"]
