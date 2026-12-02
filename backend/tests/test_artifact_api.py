"""产物清单接口：制造输出只有在磁盘上真实存在时才算就绪。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import settings
from app.models.files.uploaded_project import UploadedProject
from app.services.files import jobs, parse_service
from conftest import auth

PREFIX = "/api/v1"
SNAPSHOT = {
    "schema": "aidrive.snapshot.v0",
    "project": {"name": "artifact", "filename": "demo.PrjPcb"},
    "stats": {"componentCount": 1, "netCount": 1, "bomRowCount": 1},
    "components": [{"designator": "R1", "value": "10k", "footprint": "R0603", "sheet": "Sheet1"}],
    "nets": [{"name": "GND", "terminalCount": 1, "terminals": [{"designator": "R1", "pin": "1"}]}],
    "bom": [{"designator": "R1", "value": "10k", "footprint": "R0603", "dnp": False}],
    "pcbs": [{"name": "demo.PcbDoc", "stats": {"pads": 8}, "board": {"outlineRectMils": [0, 0, 1000, 500]}}],
    "warnings": [],
}


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    return tmp_path


@pytest.fixture
def factory(db):
    return async_sessionmaker(db.bind, expire_on_commit=False)


async def _ready_project(api, actors, factory) -> str:
    response = await api.post(
        PREFIX + "/files/projects",
        headers=auth(actors["alice"]),
        data={"name": "demo"},
        files={"files": ("demo.snapshot.json", json.dumps(SNAPSHOT).encode(), "application/json")},
    )
    assert response.status_code == 200
    project_id = response.json()["id"]
    assert await jobs.process_next(factory, parse_service.run_parse_job) is True
    return project_id


async def _storage_dir(db, project_id: str) -> Path:
    project = (await db.execute(
        select(UploadedProject).where(UploadedProject.id == project_id)
    )).scalar_one()
    return Path(project.storage_dir)


async def test_artifacts_endpoint_requires_resolved_project(api, actors, factory, db):
    project_id = await _ready_project(api, actors, factory)
    storage = await _storage_dir(db, project_id)

    manifest = await api.get(PREFIX + f"/files/projects/{project_id}/exports/artifacts",
                             headers=auth(actors["alice"]))
    assert manifest.status_code == 200
    body = manifest.json()
    assert body["releaseReady"] is False
    assert set(body["missingKinds"]) == {"gerber", "nc_drill", "pick_place"}
    # 上传的快照 JSON 是设计源文件，不是制造产物
    assert body["counts"] == {"design_source": 1}
    assert body["contract"]["completeness"] == "partial"
    assert body["snapshotVersion"] == 1
    assert str(storage) not in manifest.text  # 不向外泄露服务器绝对路径


async def test_outjob_config_download_is_not_manufacturing_output(api, actors, factory, db):
    project_id = await _ready_project(api, actors, factory)
    storage = await _storage_dir(db, project_id)
    (storage / "manufacturing.OutJob").write_text("[OutJob]\r\n", encoding="utf-8")

    body = (await api.get(PREFIX + f"/files/projects/{project_id}/exports/artifacts",
                          headers=auth(actors["alice"]))).json()
    assert body["releaseReady"] is False
    assert body["counts"]["outjob_config"] == 1
    assert "配置不等于 Gerber/钻孔已生成" in " ".join(body["reasons"])


async def test_generated_files_make_release_ready(api, actors, factory, db):
    project_id = await _ready_project(api, actors, factory)
    storage = await _storage_dir(db, project_id)
    outputs = storage / "outputs"
    outputs.mkdir(parents=True, exist_ok=True)
    for name in ("demo.GTL", "demo.GBL", "demo-Round.TXT", "demo_pnp.csv"):
        (outputs / name).write_text("G04 *\n", encoding="utf-8")

    body = (await api.get(PREFIX + f"/files/projects/{project_id}/exports/artifacts",
                          headers=auth(actors["alice"]))).json()

    assert body["releaseReady"] is True
    assert {a["relativePath"] for a in body["artifacts"]} >= {"outputs/demo.GTL", "outputs/demo_pnp.csv"}
    assert all(a["sha256"] for a in body["artifacts"])
    assert "manufacturing_gerber" in body["contract"]["capabilities"]
