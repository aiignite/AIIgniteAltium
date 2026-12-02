"""制造产物清单：核心价值是「不把 OutJob 配置当 Gerber」，测试围绕该判定。"""

from __future__ import annotations

import os
import time
from pathlib import Path

from app.services.files.artifacts import classify, collect_artifacts

FAB_SET = [
    "SensorBoard.GTL",
    "SensorBoard.GBL",
    "SensorBoard.GTO",
    "SensorBoard-Round.TXT",
    "SensorBoard-Round.DRR",
    "SensorBoard_pnp.csv",
    "manufacturing.OutJob",
]


def _populate(root: Path, names: list[str], *, content: str = "G04 test*\n") -> None:
    for name in names:
        (root / name).write_text(content, encoding="utf-8")


def test_classification_prefers_filename_hints():
    assert classify("SensorBoard-Round.TXT") == "nc_drill"
    assert classify("SensorBoard-Round.DRR") == "drill_report"
    assert classify("SensorBoard.GTL") == "gerber"
    assert classify("positions.csv") == "pick_place"
    assert classify("manufacturing.OutJob") == "outjob_config"
    assert classify("Board.pdf") == "report"


def test_full_fabrication_set_is_release_ready(tmp_path: Path):
    _populate(tmp_path, FAB_SET)
    manifest = collect_artifacts(tmp_path, snapshot_version=3)

    assert manifest["releaseReady"] is True
    assert manifest["missingKinds"] == []
    assert set(manifest["contract"]["capabilities"]) == {
        "manufacturing_gerber", "manufacturing_nc_drill", "manufacturing_pick_place",
    }
    assert manifest["contract"]["completeness"] == "complete"
    assert all(a["sha256"] and a["hashed"] for a in manifest["artifacts"])


def test_outjob_config_alone_is_not_manufacturing_output(tmp_path: Path):
    _populate(tmp_path, ["manufacturing.OutJob"])
    manifest = collect_artifacts(tmp_path, snapshot_version=3)

    assert manifest["releaseReady"] is False
    assert "目录里只有 OutJob 配置：配置不等于 Gerber/钻孔已生成" in manifest["reasons"]
    assert set(manifest["missingKinds"]) == {"gerber", "nc_drill", "pick_place"}
    assert manifest["contract"]["completeness"] == "partial"


def test_missing_drill_blocks_release(tmp_path: Path):
    _populate(tmp_path, ["SensorBoard.GTL", "SensorBoard.GBL", "board_pnp.csv"])
    manifest = collect_artifacts(tmp_path)

    assert manifest["missingKinds"] == ["nc_drill"]
    assert manifest["releaseReady"] is False
    assert "缺少下单必需产物" in " ".join(manifest["reasons"])


def test_artifact_older_than_snapshot_is_not_bound_to_this_version(tmp_path: Path):
    _populate(tmp_path, FAB_SET)
    past = time.time() - 3600
    for name in FAB_SET:
        os.utime(tmp_path / name, (past, past))
    manifest = collect_artifacts(tmp_path, snapshot_version=4, snapshot_captured_at=time.time())

    assert manifest["releaseReady"] is False
    assert any(a["staleAgainstSnapshot"] for a in manifest["artifacts"])
    assert "可能来自上一版设计" in " ".join(manifest["reasons"])


def test_empty_directory_reports_no_evidence(tmp_path: Path):
    manifest = collect_artifacts(tmp_path)

    assert manifest["artifacts"] == []
    assert manifest["releaseReady"] is False
    assert manifest["contract"]["completeness"] == "unsupported"


def test_missing_directory_is_unsupported(tmp_path: Path):
    manifest = collect_artifacts(tmp_path / "nope")

    assert manifest["artifacts"] == []
    assert manifest["contract"]["completeness"] == "unsupported"
    assert "产物目录不存在" in " ".join(manifest["reasons"])


def test_symlink_escape_is_ignored(tmp_path: Path):
    secret = tmp_path.parent / "outside.txt"
    secret.write_text("not a fabrication file", encoding="utf-8")
    inner = tmp_path / "outputs"
    inner.mkdir()
    _populate(inner, ["SensorBoard.GTL"])
    (inner / "leak.TXT").symlink_to(secret)

    manifest = collect_artifacts(tmp_path)

    names = {a["relativePath"] for a in manifest["artifacts"]}
    assert "outputs/SensorBoard.GTL" in names
    assert "leak.TXT" not in names


def test_subdirectory_outputs_are_included_with_relative_paths(tmp_path: Path):
    inner = tmp_path / "outputs"
    inner.mkdir()
    _populate(inner, ["SensorBoard.GTL", "SensorBoard-Round.TXT"])
    manifest = collect_artifacts(tmp_path)

    assert {a["relativePath"] for a in manifest["artifacts"]} == {
        "outputs/SensorBoard.GTL", "outputs/SensorBoard-Round.TXT",
    }
    assert manifest["contract"]["evidenceRefs"][0].startswith("artifact:outputs/")
