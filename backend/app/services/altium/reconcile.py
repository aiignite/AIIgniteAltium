"""结果不可信时：先给结论，再允许下一次写入（设计方案 §8.1/§8.2/§11.2）。

``unknown`` / ``unverified`` / ``verification_failed`` 表示受影响对象的当前状态无法确认。
设计文档承诺这类状态会「阻断依赖该操作的后续写入」，但只把提醒喂给模型不构成阻断，
因此本模块把承诺落到执行链路：同一对象在拿到对账结论或撤销之前，不再叠加新的写入。

对账只做一件确定性的事——读回对象当前状态，与「命令目标」和「执行前状态」比对，
把未知变成有依据的结论。读不回时保持原状态，不猜、不标记成功、不解除阻断。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.altium.audit import AltiumCommandAudit
from app.models.altium.proposal import AltiumChangeProposal
from app.services.altium.audit import audit_out
from app.services.altium.verification import reconcile_state

# 状态不可信、必须先给结论才允许继续写入的审计记录
UNRESOLVED_STATUSES = ("unknown", "unverified", "verification_failed")
# 人工收尾后的状态：解除阻断，但不等于写入已验证成功
MANUAL_REVIEW_STATUS = "manual_review"
# 只有改变设计数据的命令参与阻断：高亮是视觉操作，后续设计写入不依赖它的结果
DESIGN_STATE_COMMANDS = frozenset({"altium_move_component", "altium_rotate_component"})
# 对账拿不到结论的两种情形：保持原状态，不解除阻断
NO_CONCLUSION = ("unreadable", "inconclusive")

_OUTCOME_STATUS = {"applied": "executed", "unchanged": "failed", "drift": "verification_failed"}
_PROPOSAL_STATUS = {"applied": "succeeded", "unchanged": "failed", "drift": "verification_failed"}
_OUTCOME_ERROR = {
    "unchanged": "对账读回仍为执行前状态：本次修改未生效",
    "drift": "对账读回既不等于目标状态，也不等于执行前状态：期间设计被改动",
}


def object_key(command: str, params: dict[str, Any] | None) -> str:
    """写入的目标对象键；无法确定对象时返回空串，由调用方退化到文档范围。"""
    params = params or {}
    if command == "altium_highlight_net":
        net = str(params.get("net") or "").strip()
        return f"net:{net.upper()}" if net else ""
    designator = str(params.get("designator") or "").strip()
    return f"comp:{designator.upper()}" if designator else ""


def block_out(row: AltiumCommandAudit) -> dict[str, Any]:
    return {
        "auditId": str(row.id),
        "operationId": row.operation_id or "",
        "command": row.command,
        "target": object_key(row.command, row.params),
        "document": row.document_name,
        "status": row.status,
        "createdAt": row.created_at.isoformat(),
        "error": (row.error or "")[:300],
    }


async def unresolved_writes(db: AsyncSession, *, connection_id: UUID) -> list[AltiumCommandAudit]:
    result = await db.execute(
        select(AltiumCommandAudit)
        .where(
            AltiumCommandAudit.connection_id == connection_id,
            AltiumCommandAudit.status.in_(UNRESOLVED_STATUSES),
            AltiumCommandAudit.command.in_(tuple(DESIGN_STATE_COMMANDS)),
        )
        .order_by(AltiumCommandAudit.created_at.desc())
        .limit(50)
    )
    return list(result.scalars())


def _same_scope(row: AltiumCommandAudit, target: str, document_name: str) -> bool:
    row_target = object_key(row.command, row.params)
    if target and row_target:
        return row_target == target
    # 任一侧认不出对象时退化到文档范围：宁可多问一次对账，也不把两次写入混在同一文档上
    return bool(document_name) and str(row.document_name or "") == document_name


async def ensure_no_unresolved_write(
    db: AsyncSession,
    *,
    connection_id: UUID,
    command: str,
    params: dict[str, Any] | None,
    document_name: str = "",
) -> None:
    """写入前的最低检查之一：同一对象/文档上还有结果不可信的写入时拒绝叠加。"""
    if command not in DESIGN_STATE_COMMANDS:
        return
    target = object_key(command, params)
    rows = await unresolved_writes(db, connection_id=connection_id)
    hits = [row for row in rows if _same_scope(row, target, document_name)]
    if not hits:
        return
    first = hits[0]
    detail = (
        f"{'对象 ' + target if target else '该文档'}上还有 {len(hits)} 条结果不可信的写入没有结论："
        f"{first.command} [{first.status}]（操作 {first.operation_id or '未知'}）。"
        "对账或撤销之前不再叠加新的写入，否则设计状态无法归因。"
        f"请调用 POST /api/v1/altium/connections/{connection_id}/commands/audit/{first.id}/reconcile 读回对账"
    )
    raise HTTPException(409, detail)


async def _sync_proposal(db: AsyncSession, audit: AltiumCommandAudit, status: str) -> dict[str, Any] | None:
    """把对账结论同步到提案，避免提案与审计长期停在两种状态。"""
    if audit.proposal_id is None:
        return None
    from app.services.altium.proposals import proposal_out

    proposal = await db.get(AltiumChangeProposal, audit.proposal_id)
    if proposal is None or proposal.connection_id != audit.connection_id:
        return None
    proposal.status = status
    proposal.verification = (audit.result or {}).get("verification") or {}
    proposal.error = audit.error or ""
    await db.commit()
    await db.refresh(proposal)
    return proposal_out(proposal)


async def resolve_manually(
    db: AsyncSession,
    *,
    connection_id: UUID,
    audit_id: UUID,
    user_id: UUID,
    reason: str,
) -> dict[str, Any]:
    """人工接手的收口：承认状态已由人在 Altium 里处理，解除阻断但不宣称写入成功。

    读回与撤销都可能走不通——对象已被删除、文档已关闭时，两者都给不出结论。
    这种情况下必须由人显式负责，不能让阻断变成永久死锁；因此这里只记录「谁、何时、
    以什么理由收尾」，并把记录标成 ``manual_review``，不标成 ``executed``。
    """
    reason = reason.strip()
    if not reason:
        raise HTTPException(422, "人工处理必须写明理由，否则无法解释阻断为何解除")
    audit = await db.get(AltiumCommandAudit, audit_id)
    if audit is None or audit.connection_id != connection_id:
        raise HTTPException(404, "审计记录不存在")
    if audit.status not in UNRESOLVED_STATUSES:
        raise HTTPException(409, f"该记录当前状态为 {audit.status}，不需要人工收尾")

    audit.status = MANUAL_REVIEW_STATUS
    audit.error = f"人工处理：{reason}"[:2000]
    audit.result = {
        **(audit.result or {}),
        "manualResolution": {
            "byUserId": str(user_id),
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "reason": reason,
            "note": "人工收尾只解除阻断，不代表原写入已验证",
        },
    }
    await db.commit()
    await db.refresh(audit)
    proposal = await _sync_proposal(db, audit, MANUAL_REVIEW_STATUS)
    return {
        "ok": True,
        "status": MANUAL_REVIEW_STATUS,
        "message": "已记录人工处理结论，该对象上的后续写入不再被这条记录阻断",
        "audit": audit_out(audit),
        "proposal": proposal,
        "blockingWrites": [
            block_out(row) for row in await unresolved_writes(db, connection_id=connection_id)
        ],
    }


def _reconcile_params(audit: AltiumCommandAudit) -> dict[str, Any]:
    """对账只需要「目标哪个对象 + 目标值」：去掉前置状态参数，避免桥侧前置检查
    与已失败的实际状态冲突而拒绝读回。"""
    return {k: v for k, v in (audit.params or {}).items()
            if not str(k).startswith("expect_")}


async def reconcile_attempt(
    db: AsyncSession, *, client, connection_id: UUID, audit_id: UUID
) -> dict[str, Any]:
    """对一条结果不可信的写入做读回对账，并给出可核查的结论。"""
    audit = await db.get(AltiumCommandAudit, audit_id)
    if audit is None or audit.connection_id != connection_id:
        raise HTTPException(404, "审计记录不存在")

    remaining = [block_out(row) for row in await unresolved_writes(db, connection_id=connection_id)]
    if audit.status not in UNRESOLVED_STATUSES:
        return {
            "ok": True,
            "resolved": False,
            "reason": f"该记录当前状态为 {audit.status}，不需要对账",
            "audit": audit_out(audit),
            "blockingWrites": remaining,
        }

    outcome = await reconcile_state(client, audit.command, _reconcile_params(audit), audit.before or {})
    verdict = str(outcome.get("outcome"))
    if verdict in NO_CONCLUSION:
        # 读不回、或没有可对照的执行前状态：不下结论，原状态与阻断都保持不变
        return {
            "ok": False,
            "resolved": False,
            "outcome": verdict,
            "reason": outcome.get("reason") or "证据不足，无法给出对账结论",
            "audit": audit_out(audit),
            "blockingWrites": remaining,
        }

    status = _OUTCOME_STATUS[verdict]
    verification: dict[str, Any] = {
        "checked": True,
        "ok": verdict == "applied",
        "state": "verified" if verdict == "applied" else "verification_failed",
        "expected": outcome.get("expected") or {},
        "actual": outcome.get("actual") or {},
        "units": outcome.get("units") or {},
        "issues": list(outcome.get("issues") or ([] if verdict == "applied" else [_OUTCOME_ERROR[verdict]])),
        "via": "reconcile",
    }
    audit.status = status
    audit.error = "" if verdict == "applied" else _OUTCOME_ERROR[verdict]
    # 保留原执行回执，对账证据另存，不覆盖历史事实
    audit.result = {
        **(audit.result or {}),
        "verification": verification,
        "reconcile": {
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "outcome": verdict,
            "operationId": audit.operation_id or "",
            "before": audit.before or {},
            "observed": outcome.get("actual") or {},
        },
    }
    await db.commit()
    await db.refresh(audit)
    proposal = await _sync_proposal(db, audit, _PROPOSAL_STATUS[verdict])

    remaining = [block_out(row) for row in await unresolved_writes(db, connection_id=connection_id)]
    return {
        "ok": True,
        "resolved": True,
        "outcome": verdict,
        "status": status,
        "message": {
            "applied": "对账读回与目标一致：写入已落地",
            "unchanged": "对账读回仍为执行前状态：本次修改未生效，可重新提案",
            "drift": "对账发现设计状态与目标和执行前都不一致：需人工确认后再写",
        }[verdict],
        "audit": audit_out(audit),
        "proposal": proposal,
        "blockingWrites": remaining,
    }
