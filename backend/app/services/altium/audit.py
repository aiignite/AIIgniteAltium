"""Altium 写命令审计、操作生命周期与撤销（S0 执行可靠性）。

职责边界：
- 写命令必须来自已批准的不可变提案；本模块只负责执行时落审计、读回验证与撤销。
- 每次尝试在外部副作用前先持久化意图（``status=executing``），失败/超时进入
  ``unknown``，回执成功但读回不可用进入 ``unverified``，两者都阻断后续串联写入。
- requestId 幂等键与参数摘要绑定：同键不同内容直接冲突，绝不回放不相干结果。
- 撤销前必须读到当前状态；读不到就停止；撤销回读验证通过后才标记原记录 undone。
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.altium.audit import AltiumCommandAudit

logger = logging.getLogger(__name__)

WRITE_COMMANDS = frozenset(
    {"altium_move_component", "altium_rotate_component", "altium_highlight_net"}
)
UNDOABLE_COMMANDS = WRITE_COMMANDS
CONTROL_KEYS = frozenset({
    "dry_run", "dryRun", "confirmed", "confirm",
    "requestId", "request_id", "operationId", "operation_id", "proposalId", "proposal_id",
})
_REQUEST_KEYS = ("requestId", "request_id")
_SENSITIVE = ("token", "secret", "apikey", "api_key", "password")

# 可撤销的审计状态：unknown/unverified 说明当前状态不可信，必须先人工对账
UNDOABLE_STATUSES = frozenset({"executed", "verification_failed"})


def clean_params(params: dict[str, Any] | None) -> dict[str, Any]:
    return {k: v for k, v in (params or {}).items() if k not in CONTROL_KEYS}


def canonical_digest(command: str, params: dict[str, Any], document: dict[str, Any] | None = None) -> str:
    """命令 + 参数 + 文档身份的稳定摘要：审批、执行、桥关联都用它。"""
    payload = {
        "command": command,
        "params": clean_params(params),
        "document": {k: (document or {}).get(k) for k in ("kind", "name")},
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def split_request_id(params: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """剥离 requestId 控制参数（不下发给 gateway），返回清洗后的参数与幂等键。"""
    clean = {k: v for k, v in (params or {}).items() if k not in _REQUEST_KEYS}
    raw = next((v for k, v in (params or {}).items() if k in _REQUEST_KEYS and v), None)
    request_id = str(raw).strip()[:80] if raw is not None else ""
    return clean, request_id or None


def _safe_params(params: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in (params or {}).items()
        if not any(word in str(key).lower() for word in _SENSITIVE)
    }


def _confirmed(params: dict[str, Any]) -> bool:
    return bool(params.get("confirmed") or params.get("confirm"))


async def _find_by_request(
    db: AsyncSession, connection_id: UUID, request_id: str | None
) -> AltiumCommandAudit | None:
    if not request_id:
        return None
    result = await db.execute(
        select(AltiumCommandAudit).where(
            AltiumCommandAudit.connection_id == connection_id,
            AltiumCommandAudit.request_id == request_id,
        )
    )
    return result.scalars().first()


async def capture_before(client, command: str, params: dict[str, Any]) -> dict[str, Any]:
    """执行前状态：move/rotate 通过 dry-run 获取当前位姿；highlight 记录请求模式。"""
    if command == "altium_highlight_net":
        mode = 1 if str(params.get("mode", 1)) != "0" else 0
        return {"mode": mode}
    if command not in WRITE_COMMANDS:
        return {}
    try:
        preview = await client.command(command, {k: v for k, v in params.items() if k not in CONTROL_KEYS} | {"dry_run": True})
    except Exception:  # noqa: BLE001 —— 预查询失败不阻止执行，只是失去撤销依据
        logger.warning("command audit preview failed command=%s", command)
        return {}
    current = preview.get("current") if isinstance(preview, dict) else None
    if not isinstance(current, dict):
        current = preview.get("before") if isinstance(preview, dict) else None
    return dict(current) if isinstance(current, dict) else {}


def inverse_command(audit: AltiumCommandAudit) -> tuple[str, dict[str, Any]] | None:
    params = audit.params or {}
    before = audit.before or {}
    if audit.command == "altium_move_component":
        if before.get("x") is None or before.get("y") is None:
            return None
        return audit.command, {
            "designator": params.get("designator", ""),
            "x": before["x"],
            "y": before["y"],
            "confirmed": True,
        }
    if audit.command == "altium_rotate_component":
        if before.get("rotation") is None:
            return None
        return audit.command, {
            "designator": params.get("designator", ""),
            "rotation": before["rotation"],
            "confirmed": True,
        }
    if audit.command == "altium_highlight_net":
        net = params.get("net")
        if not net:
            return None
        return audit.command, {
            "net": net,
            "mode": 0 if int(before.get("mode", 1)) else 1,
            "confirmed": True,
        }
    return None


def _payload_ok(payload: dict[str, Any]) -> bool:
    return isinstance(payload, dict) and payload.get("ok") is not False


def _payload_unknown(payload: dict[str, Any]) -> bool:
    return isinstance(payload, dict) and payload.get("status") == "unknown"


def _expected_after(audit: AltiumCommandAudit) -> dict[str, Any]:
    """撤销前应当看到的状态（= 本次命令执行后的结果），用于检测其后是否又被改动。"""
    params = audit.params or {}
    if audit.command == "altium_move_component":
        return {k: params[k] for k in ("x", "y") if params.get(k) is not None}
    if audit.command == "altium_rotate_component":
        return {"rotation": params["rotation"]} if params.get("rotation") is not None else {}
    return {}


def _same_value(expected: Any, actual: Any) -> bool:
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return abs(float(expected) - float(actual)) < 1e-3
    return str(expected).strip().lower() == str(actual).strip().lower()


def _drift_conflict(expected: dict[str, Any], current: dict[str, Any]) -> list[str]:
    if not expected or not current:
        return []
    return [
        f"{key}: 期望 {expected[key]}，实际 {current[key]}"
        for key, value in expected.items()
        if key in current and not _same_value(value, current[key])
    ]


def verification_state(verification: dict[str, Any] | None) -> str:
    """把回读结果归一为 verified / unverified / verification_failed。"""
    verification = verification or {}
    if not verification.get("checked"):
        return "unverified"
    return "verified" if verification.get("ok") else "verification_failed"


def audit_out(audit: AltiumCommandAudit) -> dict[str, Any]:
    verification = (audit.result or {}).get("verification") or {}
    state = verification_state(verification)
    return {
        "id": str(audit.id),
        "operationId": audit.operation_id or "",
        "proposalId": str(audit.proposal_id) if audit.proposal_id else None,
        "command": audit.command,
        "params": audit.params or {},
        "before": audit.before or {},
        "status": audit.status,
        "document": {"kind": audit.document_kind, "name": audit.document_name},
        "requestId": audit.request_id or "",
        "undoOfId": str(audit.undo_of_id) if audit.undo_of_id else None,
        "error": audit.error,
        "verification": verification,
        "verificationState": state,
        # 兼容旧字段：只有明确 checked+ok 才算 verified；checked=false 不是通过
        "verified": state == "verified",
        "verifyFailed": state == "verification_failed",
        "unverified": state == "unverified",
        "canUndo": audit.status in UNDOABLE_STATUSES and inverse_command(audit) is not None,
        "createdAt": audit.created_at.isoformat(),
        "undoneAt": audit.undone_at.isoformat() if audit.undone_at else None,
    }


async def execute_audited(
    db: AsyncSession,
    *,
    client,
    connection_id: UUID,
    user_id: UUID,
    name: str,
    params: dict[str, Any],
    request_id: str | None,
) -> dict[str, Any]:
    """只读命令执行；写命令必须走 /proposals 审批路径。"""
    if name in WRITE_COMMANDS and _confirmed(params):
        raise HTTPException(
            400,
            "写命令必须通过变更提案审批：先 POST /altium/connections/{id}/proposals，"
            "再 approve 与 execute，不接受直接 confirmed 调用",
        )
    if request_id:
        existing = await _find_by_request(db, connection_id, request_id)
        if existing is not None:
            digest = canonical_digest(name, params)
            if existing.params_hash and existing.params_hash != digest:
                raise HTTPException(409, "同一 requestId 已用于不同参数，拒绝回放不相干结果")
            return {**(existing.result or {}), "auditId": str(existing.id), "replayed": True}
    payload = await client.command(name, params)
    return payload if isinstance(payload, dict) else {"ok": False, "error": "invalid_response"}


async def record_write_attempt(
    db: AsyncSession,
    *,
    client,
    connection_id: UUID,
    user_id: UUID,
    command: str,
    params: dict[str, Any],
    request_id: str | None,
    operation_id: str,
    params_hash: str,
    proposal_id: UUID | None = None,
    before: dict[str, Any] | None = None,
    document: dict[str, Any] | None = None,
    undo_of_id: UUID | None = None,
) -> tuple[dict[str, Any], AltiumCommandAudit]:
    """执行写命令并落审计。

    先插入 ``executing`` 意图并提交（外部副作用之前），保证崩溃/超时后仍可对账；
    再下发 gateway。调用方负责提案状态机与审批前置校验。
    """
    document = document or {}
    audit = AltiumCommandAudit(
        user_id=user_id,
        connection_id=connection_id,
        command=command,
        params=_safe_params(clean_params(params)),
        before=_safe_params(before or {}),
        result={},
        status="executing",
        request_id=request_id,
        operation_id=operation_id,
        params_hash=params_hash,
        proposal_id=proposal_id,
        document_kind=str(document.get("kind") or ""),
        document_name=str(document.get("name") or ""),
        undo_of_id=undo_of_id,
    )
    db.add(audit)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = await _find_by_request(db, connection_id, request_id)
        if existing is not None:
            if existing.params_hash and existing.params_hash != params_hash:
                raise HTTPException(409, "同一 requestId 已用于不同参数，拒绝回放不相干结果") from None
            return {**(existing.result or {}), "auditId": str(existing.id), "replayed": True}, existing
        raise

    try:
        payload = await client.command(command, {
            **clean_params(params),
            "confirmed": True,
            "operationId": operation_id,
        })
    except Exception as exc:  # noqa: BLE001 —— 结果未知，不能宣称失败
        audit.status = "unknown"
        audit.error = str(exc)[:2000]
        audit.result = {"ok": False, "status": "unknown", "error": str(exc)[:500],
                        "operationId": operation_id, "reconcile": True}
        await db.commit()
        return dict(audit.result), audit
    if not isinstance(payload, dict):
        payload = {"ok": False, "error": "invalid_response"}

    verification: dict[str, Any] = {}
    if _payload_ok(payload) and not _payload_unknown(payload):
        from app.services.altium.verification import verify_write

        verification = await verify_write(client, command, params)

    state = verification_state(verification) if _payload_ok(payload) and not _payload_unknown(payload) else ""
    if _payload_unknown(payload):
        status = "unknown"
    elif not _payload_ok(payload):
        status = "failed"
    elif state == "verified":
        status = "executed"
    elif state == "verification_failed":
        status = "verification_failed"
    else:
        status = "unverified"

    if verification:
        payload = {**payload, "verification": verification}
    audit.result = _safe_params(payload)
    audit.status = status
    if status != "executed":
        audit.error = str(payload.get("error") or {
            "unverified": "写命令已返回成功，但未提供可回读状态，未能核验",
            "verification_failed": "写后读回状态与目标不一致",
            "unknown": "执行结果未知，需要人工对账",
            "failed": "command_failed",
        }.get(status, status))[:2000]
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        logger.exception("audit commit conflict operation=%s", operation_id)
    await db.refresh(audit)
    return {**payload, "auditId": str(audit.id), "status": status}, audit


async def reconcile_stale_attempts(db: AsyncSession, *, older_than_seconds: int = 300) -> int:
    """进程崩溃/回执丢失后，把长期停在 executing 的尝试标记为 unknown，等待人工对账。

    只改状态，不重发命令：外部副作用可能已经发生，自动重试会破坏幂等承诺。
    """
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=older_than_seconds)
    result = await db.execute(
        update(AltiumCommandAudit)
        .where(AltiumCommandAudit.status == "executing", AltiumCommandAudit.created_at < cutoff)
        .values(status="unknown", error="执行过程中进程中断或回执丢失；结果未知，需要人工对账")
    )
    if result.rowcount:
        await db.commit()
    return int(result.rowcount or 0)


async def undo_audit(
    db: AsyncSession, *, client, connection_id: UUID, user_id: UUID, audit_id: UUID
) -> dict[str, Any]:
    audit = await db.get(AltiumCommandAudit, audit_id)
    if audit is None or audit.connection_id != connection_id:
        raise HTTPException(404, "审计记录不存在")
    if audit.status not in UNDOABLE_STATUSES:
        raise HTTPException(409, f"该记录当前状态为 {audit.status}，不可撤销；请先人工对账")
    inverse = inverse_command(audit)
    if inverse is None:
        raise HTTPException(409, "该命令没有可用的撤销路径")
    name, params = inverse
    current = await capture_before(client, audit.command, audit.params or {})
    if not current:
        raise HTTPException(409, "读不到对象当前状态，无法确认撤销前置条件；已停止，不执行撤销")
    expected = _expected_after(audit)
    conflicts = _drift_conflict(expected, current)
    if conflicts:
        raise HTTPException(409, "该命令之后设计又被改动，撤销会覆盖后续修改，请手动恢复到目标状态：" + "；".join(conflicts))

    operation_id = uuid4().hex
    payload, undo_row = await record_write_attempt(
        db,
        client=client,
        connection_id=connection_id,
        user_id=user_id,
        command=name,
        params=params,
        request_id=operation_id,
        operation_id=operation_id,
        params_hash=canonical_digest(name, params, {"kind": audit.document_kind, "name": audit.document_name}),
        before={"undoOf": str(audit.id), **(audit.params or {})},
        document={"kind": audit.document_kind, "name": audit.document_name},
        undo_of_id=audit.id,
    )
    ok = undo_row.status == "executed"
    verification = (undo_row.result or {}).get("verification") or {}
    now = datetime.now(timezone.utc)
    if ok:
        # 仅在逆命令回读验证通过时才标记已撤销
        audit.status = "undone"
        audit.undone_by_id = user_id
        audit.undone_at = now
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
    await db.refresh(audit)
    await db.refresh(undo_row)
    return {
        "ok": ok,
        "status": undo_row.status,
        "result": payload,
        "verification": verification,
        "verificationState": verification_state(verification),
        "auditId": str(undo_row.id),
        "undone": audit_out(audit) if ok else None,
        "error": "" if ok else (undo_row.error or "undo_failed"),
        "message": "已撤销并通过回读验证" if ok else "撤销结果未验证或失败，原记录保持可处理状态",
    }
