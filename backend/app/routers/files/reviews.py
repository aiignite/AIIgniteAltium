import hashlib
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.files.native_report import NativeReport
from app.models.files.review_exemption import ReviewExemption
from app.models.files.review_run import ReviewRun
from app.schemas import CamelModel
from app.security import get_current_user
from app.services.files import exports
from app.services.files.access import get_owned_project
from app.services.files.contracts import snapshot_contract
from app.services.files.native_reports import merge_native_reports, parse_rule_report
from app.services.files.review_output import validate_design_review_output
from app.services.files.review import RULES, SEVERITY_LABELS, report_markdown, run_review, summarize

router = APIRouter(prefix="/files/projects", tags=["files"])


class NativeReportIn(CamelModel):
    name: str = ""
    content: str
    expected_design: str = ""


class ReviewExemptionIn(CamelModel):
    rule_id: str
    object_ref: str
    snapshot_version: int | None = None
    reason: str


class ReviewOutputIn(CamelModel):
    payload: dict


class ReviewConfigIn(CamelModel):
    enabled_rules: list[str] = []
    disabled_rules: list[str] = []
    severity: dict[str, str] = {}
    thresholds: dict = {}


class ReviewOut(CamelModel):
    id: str
    snapshot_version: int
    status: str
    ruleset_version: str
    counts: dict[str, int] = {}
    summary: dict = {}
    data_source: dict = {}
    created_at: str


class ReviewDetailOut(ReviewOut):
    findings: list[dict] = []


def _out(run: ReviewRun, *, with_findings: bool = False) -> dict:
    data = {
        "id": str(run.id),
        "snapshot_version": run.snapshot_version,
        "status": run.status,
        "ruleset_version": run.ruleset_version,
        "counts": run.counts or {},
        "summary": run.summary or {},
        "data_source": run.data_source or {},
        "created_at": run.created_at.isoformat(),
    }
    if with_findings:
        data["findings"] = run.findings or []
    return data


async def _get_run(db: AsyncSession, project_id: UUID, run_id: UUID) -> ReviewRun:
    run = await db.get(ReviewRun, run_id)
    if run is None or run.project_id != project_id:
        raise HTTPException(404, "审查记录不存在")
    return run


@router.get("/{project_id}/review-config")
async def get_review_config(
    project_id: UUID,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    project = await get_owned_project(db, project_id, user.id)
    return {"config": project.review_config or {}, "rules": [
        {"ruleId": rule.id, "version": rule.version, "category": rule.category,
         "severity": rule.severity, "title": rule.title, "requires": list(rule.requires)}
        for rule in RULES.values()
    ]}


@router.put("/{project_id}/review-config")
async def update_review_config(
    project_id: UUID,
    body: ReviewConfigIn,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    project = await get_owned_project(db, project_id, user.id)
    unknown_rules = {r for r in body.enabled_rules + body.disabled_rules if r not in RULES}
    if unknown_rules:
        raise HTTPException(400, f"未知规则：{', '.join(sorted(unknown_rules))}")
    bad_severity = {rule: level for rule, level in body.severity.items()
                    if rule not in RULES or level not in SEVERITY_LABELS}
    if bad_severity:
        raise HTTPException(400, f"非法严重级别配置：{bad_severity}")
    project.review_config = {
        "enabledRules": body.enabled_rules,
        "disabledRules": body.disabled_rules,
        "severity": body.severity,
        "thresholds": body.thresholds,
    }
    await db.commit()
    await db.refresh(project)
    return {"config": project.review_config or {}}


def _report_out(report: NativeReport, *, with_content: bool = False) -> dict:
    data = {
        "id": str(report.id),
        "snapshotVersion": report.snapshot_version,
        "reportName": report.report_name,
        "reportKind": report.report_kind,
        "design": report.design,
        "contentHash": report.content_hash,
        "contract": report.contract or {},
        "stats": (report.parsed or {}).get("stats") or {},
        "declaredViolationCount": (report.parsed or {}).get("declaredViolationCount"),
        "parsedViolationCount": len((report.parsed or {}).get("violations") or []),
        "createdAt": report.created_at.isoformat(),
    }
    if with_content:
        data["content"] = report.content
        data["parsed"] = report.parsed or {}
    return data


@router.post("/{project_id}/native-reports")
async def upload_native_report(
    project_id: UUID,
    body: NativeReportIn,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """导入 Altium 原生 ERC/DRC 报告；解析失败或不绑定目标设计时明确标为不可用。"""
    project = await get_owned_project(db, project_id, user.id)
    if not project.current_version or not project.snapshot:
        raise HTTPException(409, "工程尚未解析完成，无法绑定原生报告")
    if not body.content.strip():
        raise HTTPException(400, "报告内容为空")
    pcb_names = [str(p.get("name") or "") for p in (project.snapshot.get("pcbs") or [])
                 if isinstance(p, dict) and p.get("name")]
    expected_designs = ([body.expected_design.strip()] if body.expected_design.strip() else pcb_names)
    parsed = parse_rule_report(body.content, report_name=body.name.strip(),
                               expected_designs=expected_designs)
    raw = body.content.encode("utf-8")
    report = NativeReport(
        project_id=project.id,
        user_id=user.id,
        snapshot_version=project.current_version,
        report_name=body.name.strip()[:300],
        report_kind=str(parsed.get("reportKind") or "unknown"),
        design=str(parsed.get("design") or "")[:300],
        content_hash=hashlib.sha256(raw).hexdigest(),
        content=body.content,
        parsed=parsed,
        contract=parsed.get("contract") or {},
    )
    db.add(report)
    await db.commit()
    await db.refresh(report)
    return _report_out(report, with_content=True)


@router.get("/{project_id}/native-reports")
async def list_native_reports(
    project_id: UUID,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    project = await get_owned_project(db, project_id, user.id)
    rows = (await db.execute(
        select(NativeReport).where(
            NativeReport.project_id == project.id, NativeReport.is_deleted.is_(False),
        ).order_by(NativeReport.created_at.desc())
    )).scalars()
    return [_report_out(r) for r in rows]


@router.get("/{project_id}/native-reports/{report_id}")
async def get_native_report(
    project_id: UUID,
    report_id: UUID,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    project = await get_owned_project(db, project_id, user.id)
    report = await db.get(NativeReport, report_id)
    if report is None or report.project_id != project.id or report.is_deleted:
        raise HTTPException(404, "原生报告不存在")
    return _report_out(report, with_content=True)


@router.delete("/{project_id}/native-reports/{report_id}")
async def delete_native_report(
    project_id: UUID,
    report_id: UUID,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    project = await get_owned_project(db, project_id, user.id)
    report = await db.get(NativeReport, report_id)
    if report is None or report.project_id != project.id:
        raise HTTPException(404, "原生报告不存在")
    report.is_deleted = True
    await db.commit()
    return {"ok": True}


def _snapshot_refs(snapshot: dict) -> set[str]:
    refs: set[str] = set()
    for row in snapshot.get("components") or []:
        if isinstance(row, dict) and row.get("designator"):
            refs.add(str(row["designator"]))
    for row in snapshot.get("nets") or []:
        if isinstance(row, dict) and row.get("name"):
            refs.add(str(row["name"]))
    for row in snapshot.get("bom") or []:
        if isinstance(row, dict) and row.get("designator"):
            refs.add(str(row["designator"]))
    for row in snapshot.get("pcbs") or []:
        if isinstance(row, dict) and row.get("name"):
            refs.add(str(row["name"]))
    return refs


def _exemption_out(item: ReviewExemption) -> dict:
    return {
        "id": str(item.id),
        "ruleId": item.rule_id,
        "objectRef": item.object_ref,
        "snapshotVersion": item.snapshot_version,
        "reason": item.reason,
        "approvedById": str(item.approved_by_id),
        "approvedAt": item.approved_at.isoformat(),
        "status": item.status,
    }


@router.post("/{project_id}/review-exemptions")
async def create_review_exemption(
    project_id: UUID,
    body: ReviewExemptionIn,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """规则豁免：必须绑定当前快照版本、具体对象、理由与批准人。"""
    project = await get_owned_project(db, project_id, user.id)
    if not project.current_version or not project.snapshot:
        raise HTTPException(409, "工程尚未解析完成，无法创建豁免")
    if body.rule_id not in RULES:
        raise HTTPException(400, f"未知规则：{body.rule_id}")
    if body.snapshot_version is not None and body.snapshot_version != project.current_version:
        raise HTTPException(409, "豁免必须绑定当前快照版本；设计变更后请重新审查并重新批准")
    object_ref = body.object_ref.strip()
    if not object_ref:
        raise HTTPException(400, "objectRef 不能为空")
    if object_ref not in _snapshot_refs(project.snapshot):
        raise HTTPException(400, f"当前快照中不存在对象：{object_ref}")
    reason = body.reason.strip()
    if len(reason) < 5:
        raise HTTPException(400, "豁免理由至少 5 个字符")
    existing = (await db.execute(
        select(ReviewExemption).where(
            ReviewExemption.project_id == project.id,
            ReviewExemption.rule_id == body.rule_id,
            ReviewExemption.object_ref == object_ref,
            ReviewExemption.snapshot_version == project.current_version,
        )
    )).scalars().first()
    if existing is not None:
        if existing.status == "active":
            return _exemption_out(existing)
        existing.reason = reason
        existing.approved_by_id = user.id
        existing.approved_at = datetime.now(timezone.utc)
        existing.status = "active"
        await db.commit()
        await db.refresh(existing)
        return _exemption_out(existing)
    item = ReviewExemption(
        project_id=project.id,
        rule_id=body.rule_id,
        object_ref=object_ref,
        snapshot_version=project.current_version,
        reason=reason,
        approved_by_id=user.id,
        approved_at=datetime.now(timezone.utc),
        status="active",
    )
    db.add(item)
    await db.commit()
    await db.refresh(item)
    return _exemption_out(item)


@router.get("/{project_id}/review-exemptions")
async def list_review_exemptions(
    project_id: UUID,
    snapshot_version: int | None = None,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    project = await get_owned_project(db, project_id, user.id)
    statement = select(ReviewExemption).where(ReviewExemption.project_id == project.id)
    if snapshot_version is not None:
        statement = statement.where(ReviewExemption.snapshot_version == snapshot_version)
    rows = (await db.execute(statement.order_by(ReviewExemption.created_at.desc()))).scalars()
    return [_exemption_out(item) for item in rows]


@router.delete("/{project_id}/review-exemptions/{exemption_id}")
async def revoke_review_exemption(
    project_id: UUID,
    exemption_id: UUID,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    project = await get_owned_project(db, project_id, user.id)
    item = await db.get(ReviewExemption, exemption_id)
    if item is None or item.project_id != project.id:
        raise HTTPException(404, "豁免记录不存在")
    item.status = "revoked"
    await db.commit()
    return {"ok": True}


@router.post("/{project_id}/reviews", response_model=ReviewDetailOut)
async def create_review(
    project_id: UUID,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    project = await get_owned_project(db, project_id, user.id)
    if not project.current_version or not project.snapshot:
        raise HTTPException(409, "工程尚未解析完成，无法审查")
    contract = snapshot_contract(project.snapshot, project_id=str(project.id),
                                 version=project.current_version)
    exemptions = (await db.execute(
        select(ReviewExemption).where(
            ReviewExemption.project_id == project.id,
            ReviewExemption.snapshot_version == project.current_version,
            ReviewExemption.status == "active",
        )
    )).scalars().all()
    exemption_payload = [{
        "ruleId": item.rule_id, "objectRef": item.object_ref, "reason": item.reason,
        "approvedById": str(item.approved_by_id), "status": item.status,
    } for item in exemptions]
    result = run_review(project.snapshot, snapshot_id=contract.get("snapshotId") or "",
                        config=project.review_config or {}, exemptions=exemption_payload)
    reports = (await db.execute(
        select(NativeReport).where(
            NativeReport.project_id == project.id,
            NativeReport.snapshot_version == project.current_version,
            NativeReport.is_deleted.is_(False),
        ).order_by(NativeReport.created_at)
    )).scalars().all()
    result = merge_native_reports(result, [report.parsed or {} for report in reports])
    run = ReviewRun(
        project_id=project.id,
        user_id=user.id,
        snapshot_version=project.current_version,
        status=result["status"],
        ruleset_version=result["rulesetVersion"],
        counts=summarize(result["findings"]),
        findings=result["findings"],
        summary={
            "ruleRuns": result["ruleRuns"],
            "runSummary": result["summary"],
            "completeness": result.get("completeness"),
            "capabilities": result.get("capabilities") or [],
            "missingFields": result.get("missingFields") or [],
            "netSemantics": result.get("netSemantics") or {},
            "ruleConfig": project.review_config or {},
            "nativeReports": result.get("nativeReports") or {"used": [], "skipped": []},
            "exemptionsApplied": result.get("exemptionsApplied") or [],
        },
        data_source=contract,
    )
    db.add(run)
    await db.commit()
    await db.refresh(run)
    return _out(run, with_findings=True)


@router.get("/{project_id}/reviews", response_model=list[ReviewOut])
async def list_reviews(
    project_id: UUID,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    project = await get_owned_project(db, project_id, user.id)
    rows = await db.scalars(
        select(ReviewRun)
        .where(ReviewRun.project_id == project.id)
        .order_by(ReviewRun.created_at.desc())
        .limit(20)
    )
    return [_out(run) for run in rows]


@router.get("/{project_id}/reviews/{run_id}", response_model=ReviewDetailOut)
async def get_review(
    project_id: UUID,
    run_id: UUID,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    project = await get_owned_project(db, project_id, user.id)
    run = await _get_run(db, project.id, run_id)
    return _out(run, with_findings=True)


@router.post("/{project_id}/reviews/{run_id}/validate")
async def validate_review_output(
    project_id: UUID,
    run_id: UUID,
    body: ReviewOutputIn,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """校验 AI 结构化审查输出：不能改写 findingId、规则版本、严重级别、测量值与证据引用。"""
    project = await get_owned_project(db, project_id, user.id)
    run = await _get_run(db, project.id, run_id)
    result = validate_design_review_output(
        body.payload, run.findings or [], snapshot_id=f"{project.id}:v{run.snapshot_version}"
    )
    return result


@router.get("/{project_id}/reviews/{run_id}/report.md")
async def export_review_report(
    project_id: UUID,
    run_id: UUID,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    project = await get_owned_project(db, project_id, user.id)
    run = await _get_run(db, project.id, run_id)
    content = report_markdown(
        project.name,
        snapshot_version=run.snapshot_version,
        ruleset_version=run.ruleset_version,
        counts=run.counts or {},
        findings=run.findings or [],
        created_at=run.created_at.isoformat(),
        status=run.status,
        rule_runs=(run.summary or {}).get("ruleRuns") or [],
        data_source=run.data_source or {},
    )
    filename = f"{project.name}-设计审查报告-v{run.snapshot_version}.md"
    return Response(
        content=content.encode("utf-8"),
        media_type="text/markdown; charset=utf-8",
        headers=exports.attachment_headers(filename),
    )
