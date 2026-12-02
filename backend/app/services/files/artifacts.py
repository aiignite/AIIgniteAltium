"""制造产物清单（S2）：登记 OutJob 在磁盘上真实产出的制造文件，可核对、可绑定版本。

平台不生成 Gerber/钻孔：生成的 `manufacturing.OutJob` 只是配置，必须在 Altium 里运行。
本模块因此只做两件事，并且都只陈述能被磁盘证据支持的部分：

- 分类并哈希目录里确实存在的产物（含穿越/软链逃逸防护）；
- 把「缺哪一类产物」「产物早于当前快照」显式写成结论阻碍项，避免把 OutJob 配置下载
  当成制造输出就绪。
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ARTIFACT_SCHEMA = "aidrive.artifacts.v1"
MAX_HASH_BYTES = 64 * 1024 * 1024
MAX_ARTIFACTS = 500
SCAN_DEPTH = 3

KIND_LABELS = {
    "gerber": "Gerber (RS-274X)",
    "nc_drill": "NC 钻孔",
    "drill_report": "钻孔报告",
    "pick_place": "贴片坐标",
    "bom": "BOM",
    "report": "报告/文档",
    "archive": "打包文件",
    "outjob_config": "OutJob 配置",
    "design_source": "设计源文件",
    "unclassified": "未分类",
}

# 判定为「可以下单」所必需的产物类别
RELEASE_REQUIRED = ("gerber", "nc_drill", "pick_place")
# 只有制造类产物的时间戳才参与「是否属于本版本」判断
MANUFACTURING_KINDS = ("gerber", "nc_drill", "pick_place", "drill_report")

DESIGN_SOURCE_EXTS = {".json", ".prjpcb", ".schdoc", ".pcbdoc", ".schlib", ".pcblib",
                      ".intlib", ".difflib", ".libpkg"}

GERBER_EXTS = {".gbr", ".gtl", ".gbl", ".gts", ".gbs", ".gto", ".gbo", ".gtp", ".gbp",
               ".gml", ".gko", ".gg1", ".gg2", ".gd1", ".gd2", ".art", ".pho", ".job"}
DRILL_EXTS = {".drd", ".xdr", ".exc", ".xln", ".txt", ".nc"}
DRILL_REPORT_EXTS = {".drr", ".xrr"}
PICK_EXTS = {".pos", ".pnp"}
DOC_EXTS = {".pdf", ".htm", ".html", ".rep", ".rpt", ".txt", ".docx", ".xlsx"}


def classify(filename: str) -> str:
    """按文件名与扩展名判定产物类别；提示词优先于扩展名，因为 .txt 同时用于钻孔与坐标。"""
    lowered = filename.lower()
    if any(lowered.endswith(e) for e in DESIGN_SOURCE_EXTS):
        return "design_source"
    if lowered.endswith(".outjob"):
        return "outjob_config"
    if any(h in lowered for h in ("pick", "place", "pnp", "position", "coordinate")) or \
            any(lowered.endswith(e) for e in PICK_EXTS):
        return "pick_place"
    if "drill" in lowered:
        return "drill_report" if any(lowered.endswith(e) for e in DRILL_REPORT_EXTS) else "nc_drill"
    if "gerber" in lowered or "rs274" in lowered:
        return "gerber"
    if "bom" in lowered or "cost report" in lowered:
        return "bom"
    if any(lowered.endswith(e) for e in GERBER_EXTS):
        return "gerber"
    if any(lowered.endswith(e) for e in DRILL_REPORT_EXTS):
        return "drill_report"
    if any(lowered.endswith(e) for e in DRILL_EXTS):
        return "nc_drill"
    if lowered.endswith(".zip"):
        return "archive"
    if any(lowered.endswith(e) for e in DOC_EXTS):
        return "report"
    return "unclassified"


def _iter_files(root: Path) -> list[Path]:
    """收集 root 内的普通文件；深度受限，并丢弃跳出 root 的符号链接。"""
    resolved_root = root.resolve()
    found: list[Path] = []

    def walk(directory: Path, depth: int) -> None:
        if depth > SCAN_DEPTH:
            return
        try:
            entries = sorted(directory.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        for entry in entries:
            try:
                resolved = entry.resolve()
            except OSError:
                continue
            if not resolved.is_relative_to(resolved_root):
                continue
            if entry.is_dir():
                walk(entry, depth + 1)
            elif entry.is_file():
                found.append(entry)
        return

    walk(resolved_root, 1)
    return found


def _sha256(path: Path) -> tuple[str | None, bool]:
    try:
        size = path.stat().st_size
    except OSError:
        return None, False
    if size > MAX_HASH_BYTES:
        return None, False
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return None, False
    return digest.hexdigest(), True


def _iso(moment: float) -> str:
    return datetime.fromtimestamp(moment, tz=timezone.utc).isoformat(timespec="seconds")


def collect_artifacts(
    root: str | Path,
    *,
    snapshot_version: int | None = None,
    snapshot_captured_at: float | None = None,
) -> dict[str, Any]:
    """扫描目录生成产物清单；快照时间已知时，早于快照的产物标记为可能过期。"""
    directory = Path(root or "")
    reasons: list[str] = []
    artifacts: list[dict[str, Any]] = []

    if not directory.is_dir():
        reasons.append("产物目录不存在，未做任何制造输出判定")
    else:
        for path in _iter_files(directory):
            try:
                stat = path.stat()
            except OSError:
                continue
            kind = classify(path.name)
            digest, hashed = _sha256(path)
            try:
                relative = str(path.resolve().relative_to(directory.resolve())).replace("\\", "/")
            except ValueError:
                relative = path.name
            stale = bool(snapshot_captured_at and stat.st_mtime < snapshot_captured_at
                         and kind in MANUFACTURING_KINDS)
            artifacts.append({
                "name": path.name,
                "relativePath": relative,
                "kind": kind,
                "kindLabel": KIND_LABELS.get(kind, kind),
                "sizeBytes": stat.st_size,
                "sha256": digest,
                "hashed": hashed,
                "modifiedAt": _iso(stat.st_mtime),
                "staleAgainstSnapshot": stale,
            })

    if len(artifacts) > MAX_ARTIFACTS:
        reasons.append(f"产物文件超过 {MAX_ARTIFACTS} 个，清单已截断")
        artifacts = artifacts[:MAX_ARTIFACTS]

    present = {str(a["kind"]) for a in artifacts}
    counts: dict[str, int] = {}
    for artifact in artifacts:
        counts[artifact["kind"]] = counts.get(artifact["kind"], 0) + 1

    missing = [k for k in RELEASE_REQUIRED if k not in present]
    configs_only = "outjob_config" in present and not (present & set(RELEASE_REQUIRED))
    if configs_only:
        reasons.append("目录里只有 OutJob 配置：配置不等于 Gerber/钻孔已生成")
    if missing:
        reasons.append("缺少下单必需产物：" + "、".join(KIND_LABELS.get(k, k) for k in missing))
    if any(a["staleAgainstSnapshot"] for a in artifacts):
        reasons.append("存在修改时间早于当前快照的产物，可能来自上一版设计")
    if any(a["kind"] == "unclassified" for a in artifacts):
        reasons.append("有文件无法归类为制造产物，请人工确认")

    release_ready = bool(artifacts) and not missing and not any(a["staleAgainstSnapshot"] for a in artifacts)
    completeness = "unsupported" if not artifacts else ("partial" if reasons else "complete")
    capabilities = [f"manufacturing_{k}" for k in RELEASE_REQUIRED if k in present]

    return {
        "schema": ARTIFACT_SCHEMA,
        "root": directory.name or str(directory),
        "snapshotVersion": snapshot_version,
        "artifacts": artifacts,
        "counts": counts,
        "missingKinds": missing,
        "releaseReady": release_ready,
        "reasons": reasons,
        "contract": {
            "sourceKind": "manufacturing_artifacts",
            "completeness": completeness,
            "capabilities": capabilities,
            "missingFields": [KIND_LABELS.get(k, k) for k in missing],
            "scope": "project_directory",
            "releaseReady": release_ready,
            "reasons": reasons,
            "evidenceRefs": [f"artifact:{a['relativePath']}@{a['sha256'][:12]}" for a in artifacts[:20]
                             if a.get("sha256")],
        },
    }
