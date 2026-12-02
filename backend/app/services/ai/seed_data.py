"""技能与系统助手种子数据（对齐 AIIgnitePLM seed-sync 约定：幂等补种，不覆盖用户修改）。"""

import logging

from app.models.ai.ai_model import AIModelConfig
from app.models.ai.assistant import AIAssistant, AISkill
from app.services.ai.providers import PRESETS

logger = logging.getLogger(__name__)

# 首次安装时预置的模型模板（只建模板，不填 Key；云端模型未配 Key 会被路由自动跳过）
SEED_MODEL_PRESET_IDS = ("openai-gpt-4o-mini", "deepseek-chat", "ollama-qwen")

MOCK_MODEL_NAME = "演示引擎（无需 Key）"

SEED_SKILLS: list[dict] = [
    {
        "code": "schematic-review",
        "name": "原理图审查",
        "description": "原理图级审查：BOM/连接一致性、位号/封装/值完整性、证据不足项清单",
        "category": "engineering",
        "icon": "clipboard",
        "keywords": ["原理图", "审查", "检查", "位号", "封装", "单端网络", "sch", "schematic"],
        "prompt_template": (
            "当前任务：原理图审查。必须先调用 get_review_findings 或 get_design_capabilities，"
            "基于确定性分析器结果输出，不得自行编造测量值。\n"
            "1) 先报告运行状态：completed / partial / blocked；partial/blocked 时必须列出缺失数据，"
            "并明确说明「本次不能得出无问题结论」；\n"
            "2) 按规则类别分组：确定性检查、启发式提示、资料建议，不要混成统一结论；\n"
            "3) 每条引用 findingId、规则 ID/版本、对象引用与证据；区分 error/warning/info；\n"
            "4) 对 insufficient_data 的规则只说明缺少什么数据以及如何在 Altium 中补齐，不判定通过；\n"
            "5) 结论与建议。仅基于工具返回数据，不要臆造。"
        ),
        "tool_codes": [
            "find_components", "get_component", "find_nets", "get_net",
            "get_bom_rows", "get_review_findings", "get_design_capabilities",
        ],
        "analyzer_ids": ["connectivity_consistency_v1", "bom_consistency_v1", "parse_integrity_v1"],
        "version": "2.0.0",
        "contract_version": 1,
        "requires_capabilities": ["component_attributes", "compiled_connectivity", "bom_rows"],
        "requires_freshness": "pinned_snapshot",
        "output_schema": "design_review_v1",
        "risk_class": "read_only",
        "on_missing_data": "report_insufficient_data",
        "eval_set": "review_schematic_v1",
        "sort_order": 10,
        "priority": 80,
    },
    {
        "code": "bom-consistency",
        "name": "BOM 一致性审查",
        "description": "位号覆盖、重复、缺值/封装、DNP 与 BOM 行一致性证据化审查",
        "category": "engineering",
        "icon": "chart",
        "keywords": ["bom", "一致性", "位号", "缺封装", "缺值", "dnp", "物料"],
        "prompt_template": (
            "当前任务：BOM 一致性审查。先调用 get_review_findings(analyzers='bom_consistency_v1')"
            "与 get_bom_rows，不得臆造料号、价格或供货状态。\n"
            "1) 说明快照版本与 BOM 数据完整性；\n"
            "2) 输出位号覆盖差异、重复位号、缺值/缺封装、DNP 待确认项；\n"
            "3) 每项引用规则 ID、findingId 与对象引用；\n"
            "4) 数据不足时报告 insufficient_data，不输出「BOM 无问题」；\n"
            "5) 给出待补参数清单与整改顺序。"
        ),
        "tool_codes": ["get_bom_rows", "find_components", "get_component",
                       "get_review_findings", "get_design_capabilities"],
        "analyzer_ids": ["bom_consistency_v1", "parse_integrity_v1"],
        "version": "1.0.0",
        "contract_version": 1,
        "requires_capabilities": ["component_attributes", "bom_rows"],
        "requires_freshness": "pinned_snapshot",
        "output_schema": "design_review_v1",
        "risk_class": "read_only",
        "on_missing_data": "report_insufficient_data",
        "eval_set": "review_bom_v1",
        "sort_order": 15,
        "priority": 75,
    },
    {
        "code": "layout-assist",
        "name": "局部布局辅助",
        "description": "基于 PCB 元件位姿回答局部距离/邻件问题；不生成未经约束求解的布局结论",
        "category": "engineering",
        "icon": "circuit",
        "keywords": ["布局", "距离", "附近", "位置", "坐标", "元件间距", "layout", "placement"],
        "prompt_template": (
            "当前任务：局部布局辅助。先调用 get_design_capabilities 与 get_pcb_placements，"
            "确认快照具备 component_placements 且理解 unitsVerified=false。\n"
            "1) 只能引用工具返回的位号/坐标/旋转/层，不得凭记忆或推测补全；\n"
            "2) 元件中心距离是布局启发式，必须说明它不代表焊盘间距、爬电距离或电气结论；\n"
            "3) 用户要求移动/旋转时必须让用户给出明确坐标或角度；不得让模型猜测几何位置；\n"
            "4) 任何写操作仍需走提案审批与写后回读，不由本技能直接执行；\n"
            "5) 数据不足时报告证据不足，并说明需要重新解析含 PCB 元件的工程。"
        ),
        "tool_codes": ["get_design_capabilities", "get_pcb_placements",
                       "distance_between_components", "find_components_near", "get_component"],
        "analyzer_ids": [],
        "version": "1.0.0",
        "contract_version": 1,
        "requires_capabilities": ["component_placements"],
        "requires_freshness": "pinned_snapshot",
        "output_schema": "layout_reference_v1",
        "risk_class": "read_only",
        "on_missing_data": "report_insufficient_data",
        "eval_set": "layout_local_reference_v1",
        "sort_order": 25,
        "priority": 65,
    },
    {
        "code": "pcb-review",
        "name": "PCB 审查",
        "description": "基于 PCB 统计与板框数据做初步审查与问题清单",
        "category": "engineering",
        "icon": "circuit",
        "keywords": ["pcb", "布局", "走线", "过孔", "板框", "叠层", "焊盘", "layout"],
        "prompt_template": (
            "当前任务：PCB 初步审查。基于上下文中的 PCB 统计（元件数、焊盘、走线、过孔、"
            "板框尺寸、叠层数）给出：\n"
            "1) 设计规模概述；\n"
            "2) 与原理图数据的对齐检查（PCB 元件数 vs 原理图元件数）；\n"
            "3) 需要在 Altium 中进一步确认的问题清单；\n"
            "4) 结论。"
        ),
        "sort_order": 20,
        "priority": 70,
    },
    {
        "code": "version-impact-analysis",
        "name": "版本变更影响分析",
        "description": "比较两个明确快照版本，列出元件/网络/BOM/板框变化与需复查范围",
        "category": "engineering",
        "icon": "chart",
        "keywords": ["版本", "变更", "差异", "影响", "对比", "diff", "version", "impact"],
        "prompt_template": (
            "当前任务：版本变更影响分析。必须先要求或确认 baseVersion 与 targetVersion 两个明确版本，"
            "不得用『最新版本』代替；调用 get_version_diff 后：\n"
            "1) 先说明两个版本号与快照标识；\n"
            "2) 按元件/网络/BOM/板框分组说明新增、删除、字段变化及受影响对象；\n"
            "3) 提炼可能的变更意图与需要复查的范围；\n"
            "4) 差异被截断时明确说明，并用精确查询工具补明细；\n"
            "5) 不把差异解读为正确性结论，也不臆造未返回的对象。"
        ),
        "tool_codes": ["get_version_diff", "find_components", "get_component", "get_net",
                       "get_review_findings", "get_design_capabilities"],
        "analyzer_ids": ["version_diff_impact_v1"],
        "version": "1.0.0",
        "contract_version": 1,
        "requires_capabilities": ["version_history"],
        "requires_freshness": "pinned_snapshot",
        "output_schema": "version_impact_v1",
        "risk_class": "read_only",
        "on_missing_data": "report_insufficient_data",
        "eval_set": "version_impact_v1",
        "sort_order": 35,
        "priority": 70,
    },
    {
        "code": "requirement-analysis",
        "name": "需求分析",
        "description": "把自然语言需求整理为结构化设计要点与选型方向",
        "category": "business",
        "icon": "bulb",
        "keywords": ["需求", "选型", "方案", "功能", "接口", "电源架构", "分析"],
        "prompt_template": (
            "当前任务：需求分析。把用户描述整理为：功能需求清单、关键器件候选方向"
            "（不得编造具体型号参数，仅给方向）、接口与电源需求、风险与待确认问题。"
        ),
        "sort_order": 30,
        "priority": 60,
    },
    {
        "code": "bom-analysis",
        "name": "BOM 分析",
        "description": "对 BOM 做归类统计、合并建议与风险物料识别",
        "category": "engineering",
        "icon": "chart",
        "keywords": ["bom", "物料", "元件清单", "用量", "替代料", "成本"],
        "prompt_template": (
            "当前任务：BOM 分析。基于上下文中的元件清单：\n"
            "1) 按类别（阻容感/电源/接口/逻辑/保护…）归类统计数量；\n"
            "2) 指出缺值、缺封装、疑似重复位号的物料；\n"
            "3) 给出可合并的物料项与替代料方向（不得编造具体型号）；\n"
            "4) 输出风险物料清单与建议。"
        ),
        "sort_order": 40,
        "priority": 55,
    },
]

SEED_ASSISTANTS: list[dict] = [
    {
        "code": None,
        "name": "通用硬件助手",
        "description": "平台问答与设计文件综合咨询，默认助手",
        "avatar": "bot",
        "category": "General",
        "system_prompt": (
            "你负责回答硬件设计相关问题：解释设计数据、定位元件/网络、协助排查问题。"
            "回答时优先引用「设计上下文」中的具体数据（位号/网络名/统计值）。"
        ),
        "skill_codes": [],
        "is_default": True,
        "sort_order": 0,
    },
    {
        "code": None,
        "name": "原理图审查助手",
        "description": "聚焦原理图审查：完整性、可疑连接与电源结构",
        "avatar": "clipboard",
        "category": "Engineering",
        "system_prompt": "你是原理图审查专家，输出务必结构化（严重度高/中/低），并给出可执行的修改建议。",
        "skill_codes": ["schematic-review"],
        "sort_order": 10,
    },
    {
        "code": None,
        "name": "PCB 审查助手",
        "description": "聚焦 PCB 初步审查：规模对齐与确认清单",
        "avatar": "circuit",
        "category": "Engineering",
        "system_prompt": "你是 PCB 审查专家，善于从统计与板框数据发现设计对齐问题，并输出需要在 Altium 中确认的清单。",
        "skill_codes": ["pcb-review"],
        "sort_order": 20,
    },
    {
        "code": None,
        "name": "需求分析助手",
        "description": "把自然语言需求整理为结构化设计要点与选型方向",
        "avatar": "bulb",
        "category": "Engineering",
        "system_prompt": "你是硬件需求分析专家，擅长把模糊需求拆解为功能清单、接口/电源需求与风险问题。",
        "skill_codes": ["requirement-analysis", "bom-analysis"],
        "sort_order": 30,
    },
]


CONTRACT_FIELDS = (
    "tool_codes", "analyzer_ids", "version", "requires_capabilities",
    "output_schema", "risk_class", "on_missing_data", "eval_set",
)


async def backfill_skill_contracts(db) -> int:
    """把既有系统技能显式迁移到任务契约（不覆盖用户改过的提示词）。

    旧语义：``tool_codes`` 为空 = 不限制工具。新契约：为空 = 无额外授权。
    为避免静默改变用户配置，这里只补齐从未设置过的契约字段，并在 extra_config
    留下迁移标记；用户已配置的 tool_codes 保持原样，由契约取交集继续收紧。
    """
    from sqlalchemy import select

    specs = {s["code"]: s for s in SEED_SKILLS if s.get("contract_version")}
    if not specs:
        return 0
    rows = await db.execute(select(AISkill).where(AISkill.code.in_(specs), AISkill.is_system.is_(True)))
    migrated = 0
    for skill in rows.scalars():
        if skill.contract_version:
            continue
        spec = specs[skill.code]
        for field in CONTRACT_FIELDS:
            current = getattr(skill, field, None)
            if current in (None, "", []) or field == "version":
                setattr(skill, field, spec.get(field))
        skill.contract_version = 1
        skill.extra_config = {**(skill.extra_config or {}), "contractMigratedFrom": "legacy",
                              "contractMigratedTo": spec.get("version")}
        migrated += 1
    if migrated:
        await db.commit()
    return migrated


async def seed_skills_and_assistants(db) -> None:
    """幂等补种：按 code/name 判断是否已存在，存在则跳过（不覆盖用户修改）。"""
    from sqlalchemy import select

    existing_skills = {
        code for (code,) in (await db.execute(select(AISkill.code))).all()
    }
    for spec in SEED_SKILLS:
        if spec["code"] in existing_skills:
            continue
        db.add(AISkill(is_system=True, enabled=True, **spec))

    existing_assistants = {
        name for (name,) in (await db.execute(select(AIAssistant.name))).all()
    }
    for spec in SEED_ASSISTANTS:
        if spec["name"] in existing_assistants:
            continue
        payload = {k: v for k, v in spec.items() if k != "code"}
        db.add(AIAssistant(is_system=True, enabled=True, **payload))
    await db.commit()
    await backfill_skill_contracts(db)


def _preset_to_model(preset: dict, sort_order: int) -> dict:
    return {
        "name": preset["name"],
        "provider": preset["provider"],
        "base_url": preset["baseUrl"],
        "model_name": preset["modelName"],
        "context_window": preset["contextWindow"],
        "supports_tools": preset["supportsTools"],
        "supports_image": False,
        "speed": preset["speed"],
        "cost": preset["cost"],
        "is_system": True,
        "enabled": True,
        "sort_order": sort_order,
        "remark": "预设模板：填入 API Key 并测试通过后即可使用",
    }


async def seed_models(db) -> None:
    """幂等补种模型：内置 mock 兜底 + 首批预设模板（不填 Key，未配 Key 由路由自动跳过）。"""
    from sqlalchemy import select

    rows = list((await db.execute(select(AIModelConfig))).scalars())
    existing_names = {r.name for r in rows}
    has_default = any(not r.is_deleted and r.is_default for r in rows)

    mock = next((r for r in rows if r.name == MOCK_MODEL_NAME), None)
    if mock is None:
        db.add(
            AIModelConfig(
                name=MOCK_MODEL_NAME,
                provider="mock",
                model_name="mock-1",
                is_default=not has_default,
                is_system=True,
                supports_tools=True,
                cost="local",
                remark="内置确定性演示模型，配置真实 API Key 后可切换",
                sort_order=0,
            )
        )
        existing_names.add(MOCK_MODEL_NAME)
    elif not mock.is_system:
        mock.is_system = True

    presets = {p["id"]: p for p in PRESETS}
    for idx, preset_id in enumerate(SEED_MODEL_PRESET_IDS):
        preset = presets.get(preset_id)
        if preset is None or preset["name"] in existing_names:
            continue
        db.add(AIModelConfig(**_preset_to_model(preset, 10 + idx * 10)))
        existing_names.add(preset["name"])
    await db.commit()


async def upgrade_legacy_api_keys(db) -> int:
    """把历史明文 api_key 加密写入 api_key_enc 并清空明文（幂等）。"""
    from sqlalchemy import select

    result = await db.execute(select(AIModelConfig).where(AIModelConfig.api_key != ""))
    count = 0
    for cfg in result.scalars():
        plain = cfg.api_key or ""
        if not plain:
            continue
        if not cfg.api_key_enc:
            cfg.bind_key(plain)
        else:
            cfg.api_key = ""
        count += 1
    if count:
        await db.commit()
        logger.info("已升级 %d 条模型密钥为加密存储", count)
    return count
