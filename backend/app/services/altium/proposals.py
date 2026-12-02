"""不可变变更提案（S0）：预览 → 审批 → 原子认领 → 执行 → 读回验证。

审批确认的是**具体计划**，不是「以后所有类似修改」。提案绑定连接、文档、
命令版本与参数摘要；参数、文档或连接变化必须重新预览与审批。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.altium.proposal import AltiumChangeProposal
from app.services.altium.audit import (
    WRITE_COMMANDS,
    canonical_digest,
    clean_params,
    record_write_attempt,
    verification_state,
)
from app.services.altium.reconcile import ensure_no_unresolved_write

logger = logging.getLogger(__name__)

PROPOSAL_TTL = timedelta(minutes=15)
TERMINAL_STATUSES = frozenset({
    "succeeded", "failed", "unknown", "unverified", "verification_failed",
    "rejected", "expired", "stale", "manual_review",
})


def _now() -> datetime:
    return datetime.now(timezone.utc)


def proposal_out(p: AltiumChangeProposal) -> dict[str, Any]:
    state = verification_state(p.verification or {})
    return {
        "proposalId": str(p.id),
        "operationId": p.operation_id,
        "connectionId": str(p.connection_id),
        "status": p.status,
        "command": p.command,
        "commandVersion": p.command_version,
        "params": p.params or {},
        "paramsHash": p.params_hash,
        "before": p.before or {},
        "preview": p.preview,
        "risk": p.risk,
        "document": {"kind": p.document_kind, "name": p.document_name, "path": p.document_path},
        "expiresAt": p.expires_at.isoformat() if p.expires_at else None,
        "approvedAt": p.approved_at.isoformat() if p.approved_at else None,
        "approvedHash": p.approved_hash,
        "executedAt": p.executed_at.isoformat() if p.executed_at else None,
        "attempt": p.attempt,
        "auditId": str(p.audit_id) if p.audit_id else None,
        "verification": p.verification or {},
        "verificationState": state,
        "error": p.error,
        "canApprove": p.status == "awaiting_approval" and p.expires_at > _now(),
        "canExecute": p.status == "approved" and p.expires_at > _now(),
        "createdAt": p.created_at.isoformat(),
    }


async def _fetch(db: AsyncSession, connection_id: UUID, proposal_id: UUID, *, lock: bool = False) -> AltiumChangeProposal:
    statement = select(AltiumChangeProposal).where(
        AltiumChangeProposal.id == proposal_id,
        AltiumChangeProposal.connection_id == connection_id,
    )
    if lock:
        statement = statement.with_for_update()
    proposal = (await db.execute(statement)).scalars().first()
    if proposal is None:
        raise HTTPException(404, "变更提案不存在")
    return proposal


async def _current_document(client) -> dict[str, Any]:
    try:
        info = await client.command("altium_get_project_info")
    except Exception:  # noqa: BLE001 —— 身份读取失败时退化为空，执行前会再次检查
        return {}
    if not isinstance(info, dict) or not info.get("ok"):
        return {}
    return {
        "kind": str(info.get("document_kind") or ""),
        "name": str(info.get("document_name") or ""),
        "path": str(info.get("path") or ""),
    }


async def create_proposal(
    db: AsyncSession,
    *,
    client,
    connection_id: UUID,
    user_id: UUID,
    name: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    if name not in WRITE_COMMANDS:
        raise HTTPException(400, f"{name} 不是可审批的写命令")
    clean = clean_params(params)
    preview = await client.command(name, {**clean, "dry_run": True})
    if not isinstance(preview, dict) or not preview.get("ok"):
        error = preview.get("error") if isinstance(preview, dict) else "预览失败"
        raise HTTPException(400, f"无法生成变更预览：{error}")
    document = preview.get("document") or await _current_document(client)
    before = preview.get("before") or preview.get("current") or {}
    proposal = AltiumChangeProposal(
        user_id=user_id,
        connection_id=connection_id,
        operation_id=uuid4().hex,
        command=name,
        command_version=str(preview.get("commandVersion") or "1.0"),
        document_kind=str((document or {}).get("kind") or ""),
        document_name=str((document or {}).get("name") or ""),
        document_path=str((document or {}).get("path") or ""),
        params=clean,
        params_hash=canonical_digest(name, clean, document),
        before=before if isinstance(before, dict) else {},
        preview=str(preview.get("preview") or ""),
        risk=str(preview.get("risk") or "design_state"),
        status="awaiting_approval",
        expires_at=_now() + PROPOSAL_TTL,
    )
    db.add(proposal)
    await db.commit()
    await db.refresh(proposal)
    out = proposal_out(proposal)
    out["units"] = preview.get("units") or {}
    out["evidence"] = preview.get("evidence") or {}
    return out


async def approve_proposal(
    db: AsyncSession, *, connection_id: UUID, proposal_id: UUID, user_id: UUID
) -> dict[str, Any]:
    proposal = await _fetch(db, connection_id, proposal_id, lock=True)
    if proposal.status == "approved":
        return proposal_out(proposal)
    if proposal.status != "awaiting_approval":
        raise HTTPException(409, f"提案状态为 {proposal.status}，不可审批")
    if proposal.expires_at <= _now():
        proposal.status = "expired"
        await db.commit()
        raise HTTPException(409, "提案已过期，请重新生成预览后再审批")
    proposal.approved_by_id = user_id
    proposal.approved_at = _now()
    proposal.approved_hash = proposal.params_hash
    proposal.status = "approved"
    await db.commit()
    await db.refresh(proposal)
    return proposal_out(proposal)


async def reject_proposal(
    db: AsyncSession, *, connection_id: UUID, proposal_id: UUID
) -> dict[str, Any]:
    proposal = await _fetch(db, connection_id, proposal_id, lock=True)
    if proposal.status in ("awaiting_approval", "approved"):
        proposal.status = "rejected"
        await db.commit()
        await db.refresh(proposal)
    return proposal_out(proposal)


async def execute_proposal(
    db: AsyncSession, *, client, connection_id: UUID, proposal_id: UUID, user_id: UUID
) -> dict[str, Any]:
    proposal = await _fetch(db, connection_id, proposal_id, lock=True)
    if proposal.status in ("succeeded", "unknown", "unverified", "verification_failed", "failed",
                           "manual_review"):
        # 幂等重放：不重复执行，返回已记录状态供人工对账
        return proposal_out(proposal)
    if proposal.status != "approved":
        raise HTTPException(409, f"提案状态为 {proposal.status}，必须先审批再执行")
    if proposal.expires_at <= _now():
        proposal.status = "expired"
        await db.commit()
        raise HTTPException(409, "审批已过期，请重新预览与审批")
    if proposal.approved_hash != proposal.params_hash:
        proposal.status = "stale"
        await db.commit()
        raise HTTPException(409, "提案参数在审批后发生变化，审批失效，请重新预览")

    current_document = await _current_document(client)
    if proposal.document_name and current_document.get("name") != proposal.document_name:
        proposal.status = "stale"
        proposal.error = (
            f"目标文档已变化：审批时为 {proposal.document_name}，"
            f"当前为 {current_document.get('name') or '未知'}"
        )
        await db.commit()
        raise HTTPException(409, proposal.error)

    await ensure_no_unresolved_write(
        db,
        connection_id=connection_id,
        command=proposal.command,
        params=proposal.params or {},
        document_name=proposal.document_name,
    )

    proposal.status = "executing"
    proposal.claimed_at = _now()
    proposal.attempt += 1
    await db.commit()

    params = dict(proposal.params or {})
    # 把执行前状态下传到桥侧做邻接前置检查，缩小「后端先查、用户后改」的竞态窗口
    before = proposal.before or {}
    if proposal.command == "altium_move_component":
        params.setdefault("expect_x", before.get("x"))
        params.setdefault("expect_y", before.get("y"))
    elif proposal.command == "altium_rotate_component":
        params.setdefault("expect_rotation", before.get("rotation"))
    if proposal.command == "altium_highlight_net":
        before = {"mode": before.get("mode", 1)}

    payload, audit = await record_write_attempt(
        db,
        client=client,
        connection_id=connection_id,
        user_id=user_id,
        command=proposal.command,
        params=params,
        request_id=proposal.operation_id,
        operation_id=proposal.operation_id,
        params_hash=proposal.params_hash,
        proposal_id=proposal.id,
        before=before,
        document={"kind": proposal.document_kind, "name": proposal.document_name},
    )
    proposal.audit_id = audit.id
    proposal.executed_at = _now()
    proposal.verification = (audit.result or {}).get("verification") or {}
    proposal.status = {
        "executed": "succeeded",
        "verification_failed": "verification_failed",
        "unverified": "unverified",
        "unknown": "unknown",
        "failed": "failed",
    }.get(audit.status, "unknown")
    proposal.error = audit.error or ""
    await db.commit()
    await db.refresh(proposal)
    return proposal_out(proposal)


async def reconcile_stale_proposals(db: AsyncSession, *, older_than_seconds: int = 300) -> int:
    """把长期停在 executing 的提案转为 unknown，阻止 UI 误以为仍在执行。"""
    cutoff = _now() - timedelta(seconds=older_than_seconds)
    result = await db.execute(
        update(AltiumChangeProposal)
        .where(AltiumChangeProposal.status == "executing", AltiumChangeProposal.claimed_at < cutoff)
        .values(status="unknown", error="执行过程中进程中断或回执丢失；结果未知，需要人工对账")
    )
    if result.rowcount:
        await db.commit()
    return int(result.rowcount or 0)


async def list_proposals(
    db: AsyncSession, *, connection_id: UUID, limit: int = 50
) -> list[dict[str, Any]]:
    rows = await db.execute(
        select(AltiumChangeProposal)
        .where(AltiumChangeProposal.connection_id == connection_id)
        .order_by(AltiumChangeProposal.created_at.desc())
        .limit(limit)
    )
    return [proposal_out(p) for p in rows.scalars()]


async def get_proposal(db: AsyncSession, *, connection_id: UUID, proposal_id: UUID) -> dict[str, Any]:
    return proposal_out(await _fetch(db, connection_id, proposal_id))
