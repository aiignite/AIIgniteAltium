"""技能数据门禁：契约技能在能力缺失时必须被整轮剔除，而不是只在提示词里提醒。

覆盖三条链路：
- 能力集合来自真实契约函数（离线快照 / 实时连接），不是测试自造的字面量；
- 被剔除的技能既不进系统提示词模板，也不参与工具授权；
- 无契约版本的历史技能保持原行为，避免静默改变既有配置。
"""

from app.services.ai.orchestrator import (
    compose_system_prompt,
    gate_skills_by_capabilities,
    revoked_tools,
)
from app.services.ai.seed_data import SEED_SKILLS
from app.services.files.contracts import live_contract, snapshot_contract

REVIEW = next(s for s in SEED_SKILLS if s["code"] == "schematic-review")
BOM = next(s for s in SEED_SKILLS if s["code"] == "bom-consistency")


def _legacy_skill() -> dict:
    return {
        "code": "legacy-chat",
        "name": "旧技能",
        "prompt_template": "旧技能的模板",
        "tool_codes": ["get_pcb_stats"],
        "contract_version": 0,
        "requires_capabilities": [],
    }


def test_live_only_connection_blocks_compiled_connectivity_skill() -> None:
    """实时通道只有标签语义，缺编译网表 → 原理图审查技能必须被剔除并说明缺什么。"""
    available = set(live_contract({}).get("capabilities") or [])
    allowed, blocked = gate_skills_by_capabilities([REVIEW], available)
    assert allowed == []
    assert [item["code"] for item in blocked] == ["schematic-review"]
    assert "compiled_connectivity" in blocked[0]["missingCapabilities"]


def test_snapshot_with_nets_and_bom_unlocks_the_skill() -> None:
    snapshot = {"components": [{"designator": "U1"}], "nets": [{"name": "VDD", "terminalCount": 2}],
                "bom": [{"item": "R1"}]}
    available = set(snapshot_contract(snapshot).get("capabilities") or [])
    allowed, blocked = gate_skills_by_capabilities([REVIEW, BOM], available)
    assert blocked == []
    assert {s["code"] for s in allowed} == {"schematic-review", "bom-consistency"}


def test_empty_snapshot_blocks_instead_of_loosening() -> None:
    available = set(snapshot_contract({}).get("capabilities") or [])
    allowed, blocked = gate_skills_by_capabilities([REVIEW, BOM, _legacy_skill()], available)
    assert [s["code"] for s in allowed] == ["legacy-chat"], "无契约技能不应被门禁误伤"
    assert {item["code"] for item in blocked} == {"schematic-review", "bom-consistency"}


def test_blocked_skill_loses_prompt_template_and_tool_grant() -> None:
    available = set(live_contract({}).get("capabilities") or [])
    allowed, blocked = gate_skills_by_capabilities([REVIEW], available)

    system = compose_system_prompt(None, allowed, "（当前上下文）", blocked)
    assert "【技能数据门禁】" in system
    assert "schematic-review" in system
    assert REVIEW["prompt_template"][:20] not in system, "被剔除的技能不得注入模板"
    assert "不得给出「已检查/无问题」的结论" in system

    # 剔除只能收窄工具面：技能列表被清空时，它请求的工具必须被收回而不是放开全部
    assert revoked_tools(allowed, blocked) == set(REVIEW["tool_codes"])


def test_tool_shared_with_an_active_skill_is_not_revoked() -> None:
    """只缺 compiled_connectivity：审查技能被剔除，但 BOM 技能仍在用的工具不能一起收回。"""
    available = set(snapshot_contract({"components": [{"designator": "U1"}], "bom": [{"item": "R1"}]}
                                      ).get("capabilities") or [])
    allowed, blocked = gate_skills_by_capabilities([REVIEW, BOM], available)
    assert [s["code"] for s in allowed] == ["bom-consistency"]

    revoked = revoked_tools(allowed, blocked)
    assert {"find_nets", "get_net"} <= revoked, "仅审查技能使用的工具应被收回"
    assert not revoked & set(BOM["tool_codes"]), "BOM 技能仍在用的工具不得收回"


def test_partial_capability_shortage_names_only_the_missing_one() -> None:
    available = set(snapshot_contract({"components": [{"designator": "U1"}], "bom": [{"item": "R1"}]}
                                      ).get("capabilities") or [])
    allowed, blocked = gate_skills_by_capabilities([REVIEW, BOM], available)
    assert [s["code"] for s in allowed] == ["bom-consistency"]
    assert blocked[0]["missingCapabilities"] == ["compiled_connectivity"]
