import json

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import settings
from app.services.files import jobs, parse_service
from conftest import auth

PREFIX = "/api/v1"
SNAPSHOT = {
    "schema": "aidrive.snapshot.v0",
    "project": {"name": "review"},
    "stats": {"componentCount": 3, "netCount": 2, "bomRowCount": 1},
    "components": [
        {"designator": "R1", "value": "10k", "footprint": ""},
        {"designator": "R1", "value": "", "footprint": "R0603"},
        {"designator": "C1", "value": "100nF", "footprint": "C0603"},
    ],
    "nets": [{"name": "N$1", "terminalCount": 1}, {"name": "GND", "terminals": [1, 2, 3]}],
    "bom": [{"designator": "R1", "value": "10k", "footprint": "R0603", "dnp": True}],
    "pcbs": [
        {"name": "Board1", "board": {}},
        {"name": "Board2", "board": {"outlineRectMils": [0, 0, 0, 0]}},
    ],
    "warnings": ["原理图渲染降级"],
}
EXPECTED_RULES = {
    "duplicate_designator",
    "missing_footprint",
    "missing_value",
    "bom_missing_row",
    "single_terminal_net",
    "net_auto_named",
    "dnp_bom_rows",
    "parse_warnings",
    "board_outline_missing",
    "board_outline_invalid",
}


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    return tmp_path


@pytest.fixture
def factory(db):
    return async_sessionmaker(db.bind, expire_on_commit=False)


async def create_project(api, actor, snapshot=None):
    response = await api.post(
        PREFIX + "/files/projects",
        headers=auth(actor),
        data={"name": "demo"},
        files={"files": ("demo.snapshot.json", json.dumps(snapshot or SNAPSHOT).encode(), "application/json")},
    )
    assert response.status_code == 200
    return response.json()["id"]


async def test_review_requires_ready_snapshot(api, actors):
    project_id = await create_project(api, actors["alice"])
    response = await api.post(PREFIX + f"/files/projects/{project_id}/reviews", headers=auth(actors["alice"]))
    assert response.status_code == 409


async def test_review_findings_are_deterministic_and_versioned(api, actors, db, factory):
    project_id = await create_project(api, actors["alice"])
    assert await jobs.process_next(factory, parse_service.run_parse_job) is True

    first = await api.post(PREFIX + f"/files/projects/{project_id}/reviews", headers=auth(actors["alice"]))
    assert first.status_code == 200
    body = first.json()
    assert body["snapshotVersion"] == 1
    assert body["rulesetVersion"] == "p3.0"
    assert body["status"] == "completed"
    assert body["counts"] == {"error": 2, "warning": 5, "info": 3}
    assert body["summary"]["ruleRuns"]
    assert {run["ruleId"] for run in body["summary"]["ruleRuns"]} >= EXPECTED_RULES
    assert body["dataSource"]["sourceKind"] == "offline_snapshot"
    assert {f["rule"] for f in body["findings"]} == EXPECTED_RULES
    assert all(f.get("findingId") and f.get("objectRefs") and f.get("evidenceRefs") for f in body["findings"])
    assert [f["severity"] for f in body["findings"]].index("error") == 0
    findings = {f["rule"]: f for f in body["findings"]}
    assert findings["bom_missing_row"]["refs"] == ["C1"]
    assert findings["net_auto_named"]["refs"] == ["N$1"]

    second = await api.post(PREFIX + f"/files/projects/{project_id}/reviews", headers=auth(actors["alice"]))
    assert second.json()["findings"] == body["findings"]

    listing = await api.get(PREFIX + f"/files/projects/{project_id}/reviews", headers=auth(actors["alice"]))
    assert listing.status_code == 200 and len(listing.json()) == 2
    detail = await api.get(PREFIX + f"/files/projects/{project_id}/reviews/{body['id']}", headers=auth(actors["alice"]))
    assert detail.json()["findings"] == body["findings"]

    updated = {**SNAPSHOT, "components": [{"designator": "U1", "value": "MCU", "footprint": "QFP48"}],
               "nets": [{"name": "GND", "terminals": [1, 2]}],
               "bom": [{"designator": "U1", "value": "MCU", "footprint": "QFP48", "dnp": False}],
               "pcbs": [], "warnings": []}
    (parse_service.project_upload_dir(project_id) / "demo.snapshot.json").write_text(json.dumps(updated))
    assert (await api.post(PREFIX + f"/files/projects/{project_id}/reparse", headers=auth(actors["alice"]))).status_code == 200
    assert await jobs.process_next(factory, parse_service.run_parse_job) is True

    third = await api.post(PREFIX + f"/files/projects/{project_id}/reviews", headers=auth(actors["alice"]))
    assert third.status_code == 200
    assert third.json()["snapshotVersion"] == 2
    assert third.json()["findings"] == []


async def test_review_report_markdown(api, actors, db, factory):
    project_id = await create_project(api, actors["alice"])
    assert await jobs.process_next(factory, parse_service.run_parse_job) is True
    run = (await api.post(PREFIX + f"/files/projects/{project_id}/reviews", headers=auth(actors["alice"]))).json()

    url = PREFIX + f"/files/projects/{project_id}/reviews/{run['id']}/report.md"
    response = await api.get(url, headers=auth(actors["alice"]))
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/markdown")
    assert "filename*=UTF-8''" in response.headers["content-disposition"]
    text = response.content.decode("utf-8")
    assert text.startswith("# demo 设计审查报告")
    assert "快照版本：v1" in text
    assert "规则集：p3.0" in text
    assert "结论：错误 2、警告 5、提示 3" in text
    assert "运行状态：已完成" in text
    assert "duplicate_designator" in text and "位号重复" in text

    for actor in ("bob", "admin"):
        assert (await api.get(url, headers=auth(actors[actor]))).status_code == 404
    assert (await api.get(url)).status_code == 401


async def test_reviews_are_owner_only(api, actors, db, factory):
    project_id = await create_project(api, actors["alice"])
    assert await jobs.process_next(factory, parse_service.run_parse_job) is True
    run = (await api.post(PREFIX + f"/files/projects/{project_id}/reviews", headers=auth(actors["alice"]))).json()
    for actor in ("bob", "admin"):
        assert (await api.post(PREFIX + f"/files/projects/{project_id}/reviews", headers=auth(actors[actor]))).status_code == 404
        assert (await api.get(PREFIX + f"/files/projects/{project_id}/reviews", headers=auth(actors[actor]))).status_code == 404
        assert (await api.get(
            PREFIX + f"/files/projects/{project_id}/reviews/{run['id']}", headers=auth(actors[actor])
        )).status_code == 404


async def test_review_config_controls_enabled_rules_and_severity(api, actors, db, factory):
    project_id = await create_project(api, actors["alice"])
    assert await jobs.process_next(factory, parse_service.run_parse_job) is True

    config = await api.put(
        PREFIX + f"/files/projects/{project_id}/review-config",
        headers=auth(actors["alice"]),
        json={
            "enabledRules": [], "disabledRules": ["missing_footprint", "net_auto_named"],
            "severity": {"duplicate_designator": "warning"},
            "thresholds": {},
        },
    )
    assert config.status_code == 200
    assert config.json()["config"]["disabledRules"] == ["missing_footprint", "net_auto_named"]

    listed = await api.get(PREFIX + f"/files/projects/{project_id}/review-config", headers=auth(actors["alice"]))
    assert listed.status_code == 200
    assert {r["ruleId"] for r in listed.json()["rules"]} >= EXPECTED_RULES

    body = (await api.post(PREFIX + f"/files/projects/{project_id}/reviews", headers=auth(actors["alice"]))).json()
    rules = {f["rule"] for f in body["findings"]}
    assert "missing_footprint" not in rules and "net_auto_named" not in rules
    duplicate = next(f for f in body["findings"] if f["rule"] == "duplicate_designator")
    assert duplicate["severity"] == "warning"
    assert body["counts"] == {"error": 1, "warning": 5, "info": 2}
    assert body["summary"]["ruleConfig"]["disabledRules"] == ["missing_footprint", "net_auto_named"]

    invalid = await api.put(
        PREFIX + f"/files/projects/{project_id}/review-config",
        headers=auth(actors["alice"]), json={"disabledRules": ["not_a_rule"]},
    )
    assert invalid.status_code == 400


async def test_structured_review_output_validation_endpoint(api, actors, db, factory):
    project_id = await create_project(api, actors["alice"])
    assert await jobs.process_next(factory, parse_service.run_parse_job) is True
    run = (await api.post(PREFIX + f"/files/projects/{project_id}/reviews", headers=auth(actors["alice"]))).json()
    finding = run["findings"][0]
    payload = {"status": run["status"], "findings": [{
        "findingId": finding["findingId"], "ruleId": finding["rule"], "ruleVersion": finding["ruleVersion"],
        "severity": finding["severity"], "objectRefs": finding["objectRefs"],
        "evidenceRefs": finding["evidenceRefs"], "actual": finding["actual"], "expected": finding["expected"],
        "explanation": "模型解释，不改变测量值",
    }]}
    url = PREFIX + f"/files/projects/{project_id}/reviews/{run['id']}/validate"
    valid = await api.post(url, headers=auth(actors["alice"]), json={"payload": payload})
    assert valid.status_code == 200 and valid.json()["valid"] is True

    payload["findings"][0]["severity"] = "info"
    payload["findings"][0]["actual"] = "model-invented"
    invalid = await api.post(url, headers=auth(actors["alice"]), json={"payload": payload})
    assert invalid.json()["valid"] is False
    assert any("severity" in e for e in invalid.json()["errors"])
    assert any("actual" in e for e in invalid.json()["errors"])
    assert (await api.post(url, headers=auth(actors["bob"]), json={"payload": payload})).status_code == 404


async def test_review_exemptions_bind_object_version_reason_and_approver(api, actors, db, factory):
    project_id = await create_project(api, actors["alice"])
    assert await jobs.process_next(factory, parse_service.run_parse_job) is True
    base = PREFIX + f"/files/projects/{project_id}/review-exemptions"

    created = await api.post(base, headers=auth(actors["alice"]), json={
        "ruleId": "missing_footprint", "objectRef": "R1",
        "reason": "该封装由客户指定，已在评审会议确认",
    })
    assert created.status_code == 200
    exemption = created.json()
    assert exemption["snapshotVersion"] == 1 and exemption["status"] == "active"
    assert exemption["approvedById"] == str(actors["alice"].id)

    review = (await api.post(PREFIX + f"/files/projects/{project_id}/reviews", headers=auth(actors["alice"]))).json()
    rules = {f["rule"] for f in review["findings"]}
    assert "missing_footprint" not in rules
    run = next(r for r in review["summary"]["ruleRuns"] if r["ruleId"] == "missing_footprint")
    assert run["status"] == "pass" and run["exemptedCount"] == 1 and "豁免" in run["reason"]
    assert review["summary"]["exemptionsApplied"]

    # 设计变更后旧豁免失效：新版本必须重新审查/批准
    stale = await api.post(base, headers=auth(actors["alice"]), json={
        "ruleId": "missing_footprint", "objectRef": "R1", "snapshotVersion": 0,
        "reason": "试图绑定到旧版本",
    })
    assert stale.status_code == 409
    unknown_object = await api.post(base, headers=auth(actors["alice"]), json={
        "ruleId": "missing_footprint", "objectRef": "NOT_EXIST", "reason": "对象不存在测试",
    })
    assert unknown_object.status_code == 400
    short_reason = await api.post(base, headers=auth(actors["alice"]), json={
        "ruleId": "missing_footprint", "objectRef": "R1", "reason": "短",
    })
    assert short_reason.status_code == 400

    listed = await api.get(base, headers=auth(actors["alice"]))
    assert len(listed.json()) >= 1
    revoked = await api.delete(base + f"/{exemption['id']}", headers=auth(actors["alice"]))
    assert revoked.status_code == 200
    after = (await api.post(PREFIX + f"/files/projects/{project_id}/reviews", headers=auth(actors["alice"]))).json()
    assert "missing_footprint" in {f["rule"] for f in after["findings"]}
