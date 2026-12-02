"""未解决写入状态的对账与阻断（设计方案 §8.1/§8.2/§11.2）。

关注点不是「能不能写」，而是「结果不可信时是否停下来，以及能否拿到有依据的结论」：
unknown/unverified/verification_failed 在给出对账结论之前必须阻断同一对象的后续写入，
而阻断必须有一条可走通的出口（读回对账或撤销），不能变成死锁。
"""

from uuid import UUID

import pytest

from app.models.altium.audit import AltiumCommandAudit
from app.models.altium.connection import GatewayConnection
from app.models.altium.proposal import AltiumChangeProposal
from app.services.altium.gateway_client import GatewayClient
from conftest import auth

pytestmark = pytest.mark.integration
PREFIX = "/api/v1"


async def _connection(db, name="gateway"):
    conn = GatewayConnection(name=name, base_url="http://127.0.0.1:3296", api_token="")
    db.add(conn)
    await db.commit()
    return conn


class _Bridge:
    """最小 Altium 桩：按位号维护位姿，可注入「回执丢失」与「读回不可用」。"""

    def __init__(self, state=None):
        self.state = state if state is not None else {"U1": {"x": 1000, "y": 800}}
        self.document = "B.PcbDoc"
        self.drop_receipt = False      # True: 命令实际执行，但回执丢失 → unknown
        self.readable = True           # False: 桥不再提供状态读回
        self.confirmed_calls = []
        self.dry_run_calls: list[dict] = []

    async def command(self, name, params=None):
        payload = params or {}
        if name == "altium_get_project_info":
            return {"ok": True, "document_kind": "PCB", "document_name": self.document}
        if name == "altium_move_component" and payload.get("dry_run"):
            self.dry_run_calls.append(dict(payload))
            if not self.readable:
                return {"ok": False, "error": "no_readback"}
            designator = str(payload.get("designator") or "U1")
            return {"ok": True, "dryRun": True, "preview": f"移动 {designator}",
                    "current": {"designator": designator, **self.state.setdefault(designator, {"x": 0, "y": 0})}}
        if name == "altium_move_component":
            designator = str(payload.get("designator") or "U1")
            target = {"x": payload.get("x"), "y": payload.get("y")}
            self.confirmed_calls.append((designator, target))
            if payload.get("confirmed"):
                if self.drop_receipt:
                    self.state[designator] = target      # 副作用已发生，回执没回来
                    self.drop_receipt = False
                    raise TimeoutError("gateway timeout")
                self.state[designator] = target
            return {"ok": True, "designator": designator, **target}
        if name == "altium_rotate_component":
            designator = str(payload.get("designator") or "U1")
            if payload.get("dry_run"):
                return {"ok": True, "current": {"designator": designator,
                                                **self.state.setdefault(designator, {"rotation": 0})}}
            if payload.get("confirmed"):
                self.state.setdefault(designator, {})["rotation"] = payload.get("rotation")
            return {"ok": True, "designator": designator, "rotation": payload.get("rotation")}
        return {"ok": False, "error": "unexpected"}


@pytest.fixture
def bridge(monkeypatch):
    stub = _Bridge()
    monkeypatch.setattr(GatewayClient, "command", stub.command)
    return stub


async def _approved_proposal(api, base, admin, params) -> str:
    created = await api.post(base + "/proposals", json={"name": "altium_move_component", "params": params},
                             headers=admin)
    assert created.status_code == 200, created.text
    proposal_id = created.json()["proposalId"]
    assert (await api.post(base + f"/proposals/{proposal_id}/approve", headers=admin)).status_code == 200
    return proposal_id


async def _lost_receipt_audit(api, base, admin, bridge, designator="U1", x=1200, y=900):
    """制造一条 unknown 记录：写入真的发生，但回执丢失。"""
    bridge.drop_receipt = True
    proposal_id = await _approved_proposal(api, base, admin, {"designator": designator, "x": x, "y": y})
    executed = await api.post(base + f"/proposals/{proposal_id}/execute", headers=admin)
    assert executed.status_code == 200, executed.text
    body = executed.json()
    assert body["status"] == "unknown"
    return body["auditId"], proposal_id


async def test_unknown_write_blocks_next_write_on_same_object(api, actors, db, bridge):
    conn = await _connection(db)
    admin = auth(actors["admin"])
    base = f"{PREFIX}/altium/connections/{conn.id}"
    audit_id, _ = await _lost_receipt_audit(api, base, admin, bridge)

    listing = await api.get(base + "/commands/unresolved", headers=admin)
    assert listing.status_code == 200
    blocking = listing.json()["blocking"]
    assert [item["auditId"] for item in blocking] == [audit_id]
    assert blocking[0]["target"] == "comp:U1" and blocking[0]["status"] == "unknown"

    blocked = await api.post(
        base + f"/proposals/{await _approved_proposal(api, base, admin, {'designator': 'U1', 'x': 700, 'y': 700})}/execute",
        headers=admin,
    )
    assert blocked.status_code == 409
    detail = blocked.json()["detail"]
    assert "结果不可信" in detail and "reconcile" in detail

    # 阻断范围是「依赖该对象」的写入：另一个元件仍可继续
    other = await api.post(
        base + f"/proposals/{await _approved_proposal(api, base, admin, {'designator': 'U2', 'x': 300, 'y': 300})}/execute",
        headers=admin,
    )
    assert other.status_code == 200, other.text
    assert other.json()["status"] == "succeeded"


async def test_reconcile_applied_lifts_block(api, actors, db, bridge):
    conn = await _connection(db)
    admin = auth(actors["admin"])
    base = f"{PREFIX}/altium/connections/{conn.id}"
    audit_id, proposal_id = await _lost_receipt_audit(api, base, admin, bridge, x=1200, y=900)

    result = await api.post(base + f"/commands/audit/{audit_id}/reconcile", headers=admin)
    assert result.status_code == 200, result.text
    body = result.json()
    assert body["resolved"] is True and body["outcome"] == "applied"
    # 对账读回不能带上前置状态参数：那条写命令已经失败，前置检查只会拒绝给出结论
    assert all("expect_x" not in call and "expect_y" not in call for call in bridge.dry_run_calls)
    assert body["status"] == "executed" and body["audit"]["verification"]["via"] == "reconcile"
    assert body["proposal"]["proposalId"] == proposal_id and body["proposal"]["status"] == "succeeded"
    assert body["blockingWrites"] == []

    again = await api.post(
        base + f"/proposals/{await _approved_proposal(api, base, admin, {'designator': 'U1', 'x': 500, 'y': 500})}/execute",
        headers=admin,
    )
    assert again.status_code == 200 and again.json()["status"] == "succeeded"


async def test_reconcile_unchanged_marks_not_applied(api, actors, db, bridge, monkeypatch):
    conn = await _connection(db)
    admin = auth(actors["admin"])
    base = f"{PREFIX}/altium/connections/{conn.id}"

    # 回执丢失且设计没有被改动 → 对账应给出「未生效」而不是继续悬着
    async def command(self, name, params=None):
        payload = params or {}
        if name == "altium_get_project_info":
            return {"ok": True, "document_kind": "PCB", "document_name": "B.PcbDoc"}
        if name == "altium_move_component" and payload.get("dry_run"):
            return {"ok": True, "current": {"designator": "U1", "x": 1000, "y": 800}}
        if payload.get("confirmed"):
            raise TimeoutError("gateway timeout")
        return {"ok": True}

    monkeypatch.setattr(GatewayClient, "command", command)
    proposal_id = await _approved_proposal(api, base, admin, {"designator": "U1", "x": 1200, "y": 900})
    executed = await api.post(base + f"/proposals/{proposal_id}/execute", headers=admin)
    audit_id = executed.json()["auditId"]

    result = await api.post(base + f"/commands/audit/{audit_id}/reconcile", headers=admin)
    body = result.json()
    assert body["resolved"] is True and body["outcome"] == "unchanged"
    assert body["status"] == "failed" and "未生效" in body["audit"]["error"]
    assert body["audit"]["canUndo"] is False
    assert (await api.get(base + "/commands/unresolved", headers=admin)).json()["blocking"] == []


async def test_reconcile_without_readback_keeps_unknown_and_blocks(api, actors, db, bridge):
    conn = await _connection(db)
    admin = auth(actors["admin"])
    base = f"{PREFIX}/altium/connections/{conn.id}"
    audit_id, _ = await _lost_receipt_audit(api, base, admin, bridge)
    next_proposal = await _approved_proposal(api, base, admin, {"designator": "U1", "x": 400, "y": 400})
    bridge.readable = False

    result = await api.post(base + f"/commands/audit/{audit_id}/reconcile", headers=admin)
    body = result.json()
    assert body["ok"] is False and body["resolved"] is False and body["outcome"] == "unreadable"
    assert body["audit"]["status"] == "unknown"

    row = await db.get(AltiumCommandAudit, UUID(audit_id))
    assert row.status == "unknown"
    blocked = await api.post(base + f"/proposals/{next_proposal}/execute", headers=admin)
    assert blocked.status_code == 409


async def test_reconcile_without_before_snapshot_refuses_to_attribute(api, actors, db, bridge):
    conn = await _connection(db)
    admin = auth(actors["admin"])
    base = f"{PREFIX}/altium/connections/{conn.id}"
    audit_id, _ = await _lost_receipt_audit(api, base, admin, bridge)

    # 执行前状态没抓到时，只能说「证据不足」，不能断言未生效或被改动
    row = await db.get(AltiumCommandAudit, UUID(audit_id))
    row.before = {}
    await db.commit()
    bridge.state["U1"] = {"x": 1100, "y": 900}

    body = (await api.post(base + f"/commands/audit/{audit_id}/reconcile", headers=admin)).json()
    assert body["resolved"] is False and body["outcome"] == "inconclusive"
    assert "无法判定" in body["reason"]
    assert body["audit"]["status"] == "unknown"
    assert [item["auditId"] for item in body["blockingWrites"]] == [audit_id]


async def test_manual_resolution_is_the_escape_when_neither_readback_nor_undo_works(api, actors, db, bridge):
    conn = await _connection(db)
    admin = auth(actors["admin"])
    base = f"{PREFIX}/altium/connections/{conn.id}"
    audit_id, proposal_id = await _lost_receipt_audit(api, base, admin, bridge)
    # 元件已被删除：读回与撤销都给不出结论，阻断不能变成永久死锁
    bridge.readable = False

    stuck = await api.post(base + f"/commands/audit/{audit_id}/reconcile", headers=admin)
    assert stuck.json()["resolved"] is False
    assert (await api.post(base + f"/commands/audit/{audit_id}/undo", headers=admin)).status_code == 409

    missing_reason = await api.post(
        base + f"/commands/audit/{audit_id}/manual-resolution", json={"reason": "   "}, headers=admin
    )
    assert missing_reason.status_code in (409, 422)

    resolved = await api.post(
        base + f"/commands/audit/{audit_id}/manual-resolution",
        json={"reason": "已在 Altium 中手工把 U1 移回网格并重新保存"},
        headers=admin,
    )
    assert resolved.status_code == 200, resolved.text
    body = resolved.json()
    assert body["status"] == "manual_review" and body["blockingWrites"] == []
    # 只解除阻断，不冒充验证通过
    assert body["audit"]["verified"] is False and body["audit"]["verificationState"] != "verified"
    proposal = await db.get(AltiumChangeProposal, UUID(proposal_id))
    await db.refresh(proposal)
    assert proposal.status == "manual_review"

    listing = await api.get(base + "/commands/unresolved", headers=admin)
    assert listing.json()["blocking"] == []
    re_execute = await api.post(base + f"/proposals/{proposal_id}/execute", headers=admin)
    assert re_execute.status_code == 200 and re_execute.json()["status"] == "manual_review"


async def test_reconcile_drift_needs_manual_review_and_refuses_blind_undo(api, actors, db, bridge):
    conn = await _connection(db)
    admin = auth(actors["admin"])
    base = f"{PREFIX}/altium/connections/{conn.id}"
    audit_id, proposal_id = await _lost_receipt_audit(api, base, admin, bridge, x=1200, y=900)
    bridge.state["U1"] = {"x": 50, "y": 60}  # 用户在 Altium 里又拖了一次

    result = await api.post(base + f"/commands/audit/{audit_id}/reconcile", headers=admin)
    body = result.json()
    assert body["outcome"] == "drift" and body["status"] == "verification_failed"
    assert body["audit"]["canUndo"] is True
    assert [item["auditId"] for item in body["blockingWrites"]] == [audit_id]
    proposal = await db.get(AltiumChangeProposal, UUID(proposal_id))
    await db.refresh(proposal)
    assert proposal.status == "verification_failed"

    # 漂移后直接撤销会把用户的后续改动一起覆盖，必须停下而不是执行逆命令
    before_calls = len(bridge.confirmed_calls)
    undo = await api.post(base + f"/commands/audit/{audit_id}/undo", headers=admin)
    assert undo.status_code == 409 and "又被改动" in undo.json()["detail"]
    assert len(bridge.confirmed_calls) == before_calls
