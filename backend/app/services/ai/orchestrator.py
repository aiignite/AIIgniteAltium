"""编排器：助手人设 + 技能提示词 + 设计上下文 + 历史 → provider 流式输出。

模型解析统一走 ``services/ai/llm_router.resolve``（请求 → 会话 → 助手 → 默认 → 兜底）。
可靠性：用户消息与助手占位符在首个 delta 之前提交；流中断/取消时保存已生成内容。
安全：对话/工程/连接按所有者授权，出站地址与密钥在出站前校验。
"""

import asyncio
import json
import logging
import time
from collections.abc import AsyncGenerator
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai_tools import ToolContext, current_tool_context, reset_tool_context, set_tool_context
from app.models.ai.ai_model import AIModelConfig
from app.models.ai.assistant import AIAssistant, AISkill
from app.models.ai.conversation import Conversation, Message
from app.services.ai import providers
from app.services.ai.access import authorize_chat_sources
from app.services.ai.design_context import build_design_context, live_summary_to_context
from app.services.ai.llm_router import NoAvailableModelError, ProviderResolution, resolve
from app.services.ai.skill_registry import BASE_PROMPT
from app.services.altium.access import get_accessible_connection
from app.services.altium.gateway_client import GatewayClient, GatewayError
from app.services.files.access import get_owned_project
from app.services.files.contracts import live_contract, snapshot_contract
from app.services.system.credentials import CredentialError, try_decrypt, validate_credential
from app.services.system.outbound import validate_outbound_url

logger = logging.getLogger(__name__)

MAX_HISTORY_MESSAGES = 20
MAX_PROMPT_CHARS = 24000
# 工具定义与输出预留：历史裁剪时必须给 tools/response 留出空间
TOOL_DEFS_RESERVE_CHARS = 4000
MAX_TOOL_ROUNDS = 5
# 流式生成期间定期落库，客户端断开或进程崩溃时也保留已生成内容
PARTIAL_COMMIT_SECONDS = 2.0

_ERROR_CODES = {
    "401": "auth",
    "403": "auth",
    "429": "rate",
    "stream_options": "usage",
}

# 工具结果进入文本历史时的上限：截图 base64/全板数据不能直接塞进上下文
MAX_TOOL_RESULT_CHARS = 6000


def _image_data_uri(result: Any) -> str:
    if isinstance(result, dict):
        data = result.get("data")
        if isinstance(data, str) and data.startswith("data:image/"):
            return data
    return ""


def tool_result_for_model(result: Any) -> Any:
    """工具结果 → 模型可消费的文本：图片走独立内容块，大结果降级为摘要。"""
    uri = _image_data_uri(result)
    if uri:
        compact = {k: v for k, v in result.items() if k != "data"}
        compact["image"] = "已作为图像内容块提供"
        return compact
    try:
        text = json.dumps(result, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(result)[:MAX_TOOL_RESULT_CHARS]
    if len(text) <= MAX_TOOL_RESULT_CHARS:
        return result
    keys = list(result.keys()) if isinstance(result, dict) else []
    return {
        "truncated": True,
        "originalChars": len(text),
        "keys": keys,
        "hint": "结果过大已摘要；请用更精确的过滤条件或分页参数重新查询",
    }


def image_content_message(provider: str, data_uri: str, label: str) -> dict[str, Any]:
    """按 provider 生成真正的图像内容块，而不是把 data URI 塞进文本历史。"""
    head, _, payload = data_uri.partition(",")
    media_type = head[5:].split(";")[0] if head.startswith("data:") else "image/png"
    if provider == "anthropic":
        return {
            "role": "user",
            "content": [
                {"type": "text", "text": label},
                {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": payload}},
            ],
        }
    return {
        "role": "user",
        "content": [
            {"type": "text", "text": label},
            {"type": "image_url", "image_url": {"url": data_uri}},
        ],
    }


def _error_code(exc: Exception) -> str:
    text = str(exc)
    for needle, code in _ERROR_CODES.items():
        if needle in text:
            return code
    return "provider"


def default_base_url(provider: str) -> str:
    """兼容旧引用：转发到 provider 注册表。"""
    return providers.default_base_url(provider)


def _finish_message(message: Message, text: str, started_at: float, *, error: str = "") -> None:
    message.content = text
    message.error = error[:4000]
    message.duration_ms = int((time.time() - started_at) * 1000)
    message.finished_at = datetime.now(timezone.utc)


async def _persist_partial(db: AsyncSession, message: Message | None, text: str, started_at: float, error: str) -> None:
    """清理失败事务后保存已生成内容；失败不影响错误事件返回。"""
    try:
        await db.rollback()
        if message is None:
            return
        _finish_message(message, text, started_at, error=error)
        await db.commit()
    except Exception:  # noqa: BLE001
        logger.exception("persist partial assistant message failed")
        await db.rollback()


async def resolve_assistant(db: AsyncSession, assistant_id: UUID | None) -> AIAssistant | None:
    if assistant_id is not None:
        assistant = await db.get(AIAssistant, assistant_id)
        if assistant is None or assistant.is_deleted or not assistant.enabled:
            raise HTTPException(400, "Selected assistant is unavailable")
        return assistant
    result = await db.execute(select(AIAssistant).where(
        AIAssistant.is_default.is_(True), AIAssistant.is_deleted.is_(False), AIAssistant.enabled.is_(True),
    ))
    assistant = result.scalars().first()
    if assistant is not None:
        return assistant
    result = await db.execute(select(AIAssistant).where(
        AIAssistant.is_deleted.is_(False), AIAssistant.enabled.is_(True),
    ).order_by(AIAssistant.sort_order, AIAssistant.created_at).limit(1))
    return result.scalars().first()


async def load_skills(db: AsyncSession, codes: list[str]) -> list:
    """按给定 code 顺序加载启用技能（未知 code 静默丢弃）。"""
    from app.services.ai.seed_data import SEED_SKILLS

    result = await db.execute(select(AISkill).where(AISkill.is_deleted.is_(False), AISkill.enabled.is_(True)))
    by_code = {s.code: s for s in result.scalars()}
    skills = [by_code[c] for c in codes if c in by_code]
    if not skills and codes:
        seed_by_code = {s["code"]: s for s in SEED_SKILLS}
        skills = [seed_by_code[c] for c in codes if c in seed_by_code]  # type: ignore[assignment]
    return skills


def compose_system_prompt(assistant: AIAssistant | None, skills: list, context_text: str,
                          blocked: list[dict] | None = None) -> str:
    parts = [BASE_PROMPT]
    if assistant is not None and assistant.system_prompt.strip():
        parts.append("【助手设定】\n" + assistant.system_prompt.strip())
    for skill in skills:
        template = skill.prompt_template if hasattr(skill, "prompt_template") else skill["prompt_template"]
        name = skill.name if hasattr(skill, "name") else skill["name"]
        if template.strip():
            parts.append(f"【技能：{name}】\n" + template.strip())
    contract_notes = _skill_contract_notes(skills, context_text)
    if contract_notes:
        parts.append("【技能契约】\n" + contract_notes)
    gate_notes = _gate_notes(blocked or [])
    if gate_notes:
        parts.append("【技能数据门禁】\n" + gate_notes)
    if context_text:
        parts.append("【设计上下文】\n" + context_text)
    return "\n\n".join(parts)


async def build_messages(db: AsyncSession, *, conversation: Conversation, content: str,
                         assistant: AIAssistant | None, skills: list) -> tuple[list[dict], str, list, list[dict]]:
    """组装模型消息：离线工程与实时连接可以同时存在，二者摘要都要注入。

    旧实现用 ``if project ... elif connection``，同时关联工程和连接时只会注入其中一类，
    导致模型对两类数据源的关系产生误判。这里改为独立追加，并分别标注来源。

    返回的第三个值是本轮**真正生效**的技能，第四个值是被剔除的技能与缺失能力：
    契约要求的数据能力在当前来源里不存在时，技能会被门禁剔除（模板与工具都不下发），
    并在系统提示词中说明原因。
    """
    context_parts: list[str] = []
    available: set[str] = set()
    if conversation.project_id is not None:
        project = await get_owned_project(db, conversation.project_id, conversation.user_id)
        if project.snapshot:
            offline = build_design_context(project.snapshot, query=content)
            if offline:
                context_parts.append("[离线快照来源]\n" + offline)
            available.update(snapshot_contract(project.snapshot, project_id=str(project.id),
                                          version=project.current_version).get("capabilities") or [])
    if conversation.connection_id is not None:
        try:
            conn = await get_accessible_connection(db, conversation.connection_id, conversation.user_id)
            summary = await GatewayClient(conn.base_url, conn.api_token).live_summary()
            live = live_summary_to_context(summary, content)
            if live:
                context_parts.append("[实时连接来源]\n" + live)
            available.update(live_contract(summary).get("capabilities") or [])
        except Exception as exc:  # noqa: BLE001 —— 实时上下文失败不影响对话
            logger.info("live context unavailable: %s", exc)
            context_parts.append("[实时连接来源]\n（实时连接当前不可用；实时数据未注入，回答时不要假设已连接）")
    context_text = "\n\n".join(context_parts)
    if conversation.connection_id is not None:
        context_text = await _append_failed_verifications(db, conversation, context_text)
    allowed, blocked = gate_skills_by_capabilities(skills, available)
    system = compose_system_prompt(assistant, allowed, context_text, blocked)

    result = await db.execute(select(Message).where(
        Message.conversation_id == conversation.id, Message.role.in_(["user", "assistant"]),
        Message.error == "", Message.seq < conversation.message_count - 1,
    ).order_by(Message.seq.desc()).limit(MAX_HISTORY_MESSAGES))
    history = [{"role": m.role, "content": m.content} for m in list(result.scalars())[::-1]]
    # 全链路预算：系统提示词 + 历史 + 当前问题共用同一上限；从最旧的历史开始舍弃，
    # 但绝不丢弃当前问题本身。
    budget = MAX_PROMPT_CHARS - TOOL_DEFS_RESERVE_CHARS - len(system) - len(content)
    used = sum(len(m["content"]) for m in history)
    while history and used > budget:
        used -= len(history.pop(0)["content"])
    messages = [{"role": "system", "content": system}]
    messages.extend(history)
    messages.append({"role": "user", "content": content})
    return messages, system, allowed, blocked


async def _append_failed_verifications(db: AsyncSession, conversation: Conversation, context_text: str) -> str:
    """把本会话连接最近的「写后即查未通过」记录回喂模型，驱动自我修正（失败即降级）。"""
    from app.models.altium.audit import AltiumCommandAudit
    from app.services.altium.verification import verification_status, verification_to_context

    try:
        rows = await db.execute(
            select(AltiumCommandAudit)
            .where(
                AltiumCommandAudit.connection_id == conversation.connection_id,
                AltiumCommandAudit.status.in_(["executed", "unknown", "unverified", "verification_failed"]),
            )
            .order_by(AltiumCommandAudit.created_at.desc())
            .limit(20)
        )
        flagged = verification_status(list(rows.scalars()))
    except Exception as exc:  # noqa: BLE001 —— 回喂失败不影响对话
        logger.info("verification feedback unavailable: %s", exc)
        return context_text
    if not flagged:
        return context_text
    section = verification_to_context(flagged)
    return f"{context_text}\n\n{section}" if context_text else section


def _skill_tool_allowlist(assistant: AIAssistant | None, skills: list) -> set[str] | None:
    """有效工具 = 注册且可用 ∩ 助手授权 ∩ 技能请求范围。

    契约技能（contract_version>=1）的空 tool_codes 明确表示「无额外授权」；
    旧技能保持「空 = 不限制」的兼容语义，避免静默改变既有配置。
    """
    allowed: set[str] | None = set(assistant.tool_codes) if assistant is not None and assistant.tool_codes else None
    for skill in skills:
        codes = skill.tool_codes if hasattr(skill, "tool_codes") else skill.get("tool_codes") or []
        requested = {c for c in (codes or []) if c}
        contract = bool((skill.contract_version if hasattr(skill, "contract_version") else skill.get("contract_version", 0)) or 0)
        if contract:
            allowed = requested if allowed is None else allowed & requested
        elif requested:
            allowed = requested if allowed is None else allowed & requested
    return allowed


def _skill_contract_notes(skills: list, context_text: str) -> str:
    """把技能的数据能力要求与当前上下文完整性对照，提示模型何时必须报告证据不足。"""
    lines: list[str] = []
    for skill in skills:
        if not (skill.contract_version if hasattr(skill, "contract_version") else skill.get("contract_version", 0)):
            continue
        code = skill.code if hasattr(skill, "code") else skill.get("code", "")
        requires = skill.requires_capabilities if hasattr(skill, "requires_capabilities") else skill.get("requires_capabilities") or []
        lines.append(
            f"【技能契约：{code} v{skill.version if hasattr(skill, 'version') else skill.get('version', '')}】"
            f" 能力要求: {', '.join(requires) or '无'}；"
            f"输出 schema: {skill.output_schema if hasattr(skill, 'output_schema') else skill.get('output_schema', '')}；"
            f"缺数据处理: {skill.on_missing_data if hasattr(skill, 'on_missing_data') else skill.get('on_missing_data', '')}。"
            "不得改写分析器返回的测量值、检查状态与来源；数据不足时明确报告证据不足。"
        )
    return "\n".join(lines)


def _skill_attr(skill, name: str, default):
    value = getattr(skill, name) if hasattr(skill, name) else (
        skill.get(name) if isinstance(skill, dict) else default)
    return default if value is None else value


def _skill_tools(skill) -> set[str]:
    codes = _skill_attr(skill, "tool_codes", []) or []
    return {str(c) for c in codes if c}


def gate_skills_by_capabilities(skills: list, available: set[str]) -> tuple[list, list[dict]]:
    """契约技能的数据能力门禁：能力缺失就把该技能整轮剔除。

    剔除是真实的：既不注入技能提示词模板，也不授予该技能请求的工具
    （见 `revoked_tools`），而不是只在提示词里「提醒」模型数据不够。
    旧技能（contract_version=0）保持原行为，避免静默改变既有配置。
    """
    allowed: list = []
    blocked: list[dict] = []
    for skill in skills:
        if not _skill_attr(skill, "contract_version", 0):
            allowed.append(skill)
            continue
        requires = [c for c in (_skill_attr(skill, "requires_capabilities", []) or []) if c]
        missing = [c for c in requires if c not in available]
        if missing:
            blocked.append({
                "code": _skill_attr(skill, "code", ""),
                "name": _skill_attr(skill, "name", ""),
                "missingCapabilities": missing,
                "toolCodes": sorted(_skill_tools(skill)),
            })
            continue
        allowed.append(skill)
    return allowed, blocked


def revoked_tools(allowed: list, blocked: list[dict]) -> set[str]:
    """被剔除技能独占的工具要从本轮工具集里收回；仍被其他生效技能请求的工具保留。"""
    still_granted = {tool for skill in allowed for tool in _skill_tools(skill)}
    return {tool for item in blocked for tool in (item.get("toolCodes") or [])} - still_granted


def _gate_notes(blocked: list[dict]) -> str:
    if not blocked:
        return ""
    lines = [
        f"- {item['name'] or item['code']}（{item['code']}）本轮未启用：缺少数据能力 "
        + ", ".join(item["missingCapabilities"])
        for item in blocked
    ]
    return "\n".join(lines) + (
        "\n上述技能已被数据门禁剔除，本轮没有执行它们的分析器；"
        "请明确告知用户缺失项以及可行的补数方式（关联离线工程快照或提供编译网表），"
        "不得给出「已检查/无问题」的结论。"
    )


async def _build_tools(assistant: AIAssistant | None, skills: list, resolution: ProviderResolution,
                       context: ToolContext, blocked: list[dict] | None = None) -> list[dict]:
    if not resolution.supports_tools:
        logger.info("model %s 不支持 tools，跳过工具装配", resolution.model_name)
        return []
    try:
        from app.ai_tools import sync_gateway_tools, tool_definitions

        await sync_gateway_tools(context)
        defs = tool_definitions(context)
    except Exception as exc:  # noqa: BLE001 —— 工具装配失败不影响普通对话
        logger.info("tool setup skipped: %s", exc)
        return []

    allowlist = _skill_tool_allowlist(assistant, skills)
    # 门禁剔除技能后收回它独占的工具：剔除只能收窄，绝不能因为技能列表变空而放开全部工具
    revoked = revoked_tools(skills, blocked or [])
    return [d for d in defs
            if d["function"]["name"] not in revoked
            and (allowlist is None or d["function"]["name"] in allowlist)]


def _assistant_meta(assistant: AIAssistant | None) -> dict:
    return {
        "assistantId": str(assistant.id) if assistant else None,
        "assistantName": assistant.name if assistant else "通用助手",
    }


def _cipher_broken(value: str) -> bool:
    return bool(value) and value.startswith("enc:v1:") and try_decrypt(value) is None


async def _raise_if_key_unreadable(db: AsyncSession, config_ids: list[UUID | None]) -> None:
    """模型不可用但存在损坏密文时按凭据故障处理（fail-closed，不静默降级）。"""
    for config_id in config_ids:
        if config_id is None:
            continue
        cfg = await db.get(AIModelConfig, config_id)
        if cfg is None:
            continue
        if _cipher_broken(cfg.api_key_enc) or _cipher_broken(cfg.api_key):
            raise CredentialError() from None


async def preflight_chat(db: AsyncSession, *, user_id: UUID, conversation_id: UUID | None,
                         project_id: UUID | None, connection_id: UUID | None = None,
                         assistant_id: UUID | None = None, model_config_id: UUID | None = None):
    """流式开始前的授权与出站校验；模型不可用返回 None 交给出流阶段降级提示。"""
    conversation = await authorize_chat_sources(db, user_id=user_id, conversation_id=conversation_id,
                                               project_id=project_id, connection_id=connection_id)
    assistant = await resolve_assistant(
        db, assistant_id if assistant_id else conversation.assistant_id if conversation else None
    )
    await _raise_if_key_unreadable(db, [
        model_config_id,
        conversation.model_config_id if conversation else None,
        assistant.model_config_id if assistant else None,
    ])
    try:
        resolution = await resolve(
            db,
            model_config_id=model_config_id if model_config_id else conversation.model_config_id if conversation else None,
            conversation=conversation,
            assistant=assistant,
        )
    except NoAvailableModelError:
        await _raise_if_key_unreadable(db, [
            model_config_id,
            conversation.model_config_id if conversation else None,
            assistant.model_config_id if assistant else None,
        ])
        return conversation, assistant, None
    selected = await db.get(AIModelConfig, UUID(resolution.config_id))
    if selected is not None and (_cipher_broken(selected.api_key_enc) or _cipher_broken(selected.api_key)):
        raise CredentialError() from None
    if resolution.provider != "mock":
        await providers.validate_provider_base_url(
            resolution.provider, resolution.base_url or default_base_url(resolution.provider)
        )
    effective_connection = conversation.connection_id if conversation else connection_id
    if effective_connection:
        conn = await get_accessible_connection(db, effective_connection, user_id)
        await validate_outbound_url(conn.base_url)
        validate_credential(conn.api_token)
    return conversation, assistant, resolution


async def stream_reply(db: AsyncSession, *, user_id: UUID, content: str, conversation_id: UUID | None,
                       project_id: UUID | None, connection_id: UUID | None = None, skill: str | None = None,
                       skills: list[str] | None = None, assistant_id: UUID | None = None,
                       model_config_id: UUID | None = None) -> AsyncGenerator[dict, None]:
    """产出事件流：meta / skills_activated / delta / tool_* / error / done（同时负责消息持久化）。"""
    started = time.time()
    assistant_message: Message | None = None
    accumulated: list[str] = []
    context_token = None
    try:
        conversation = await authorize_chat_sources(db, user_id=user_id, conversation_id=conversation_id,
                                                   project_id=project_id, connection_id=connection_id)
        assistant = await resolve_assistant(
            db, assistant_id if assistant_id else conversation.assistant_id if conversation else None
        )
        skill_codes = list(dict.fromkeys(c for c in (skills or ([skill] if skill else [])) if c))
        loaded_skills = await load_skills(db, skill_codes)
        skill_payload = [
            {
                "code": (s.code if hasattr(s, "code") else s["code"]),
                "name": (s.name if hasattr(s, "name") else s["name"]),
                "description": (s.description if hasattr(s, "description") else s.get("description", "")),
            }
            for s in loaded_skills
        ]

        if conversation is None:
            conversation = Conversation(
                id=uuid4(), user_id=user_id, title=content.strip()[:40] or "新对话",
                project_id=project_id, connection_id=connection_id,
                assistant_id=assistant.id if assistant else None, skill=skill_codes[0] if skill_codes else "",
            )
            db.add(conversation)
            await db.flush()
        conversation.assistant_id = assistant.id if assistant else None
        conversation.skill = skill_codes[0] if skill_codes else ""
        if project_id is not None:
            conversation.project_id = project_id
        if connection_id is not None:
            conversation.connection_id = connection_id
        # 工具仅能看到并操作本对话关联的连接/工程，不存在「取第一条在线连接」的隐式路由
        context_token = set_tool_context(ToolContext(user_id=user_id, connection_id=conversation.connection_id,
                                                     project_id=conversation.project_id))

        try:
            resolution = await resolve(
                db,
                model_config_id=model_config_id if model_config_id is not None else conversation.model_config_id,
                conversation=conversation,
                assistant=assistant,
            )
        except NoAvailableModelError as exc:
            await db.rollback()
            yield {"type": "error", "code": "no_model", "message": str(exc)}
            yield {"type": "done"}
            return
        conversation.model_config_id = UUID(resolution.config_id)

        user_message = Message(conversation_id=conversation.id, seq=conversation.message_count + 1, role="user",
                               content=content, skill=conversation.skill)
        db.add(user_message)
        conversation.message_count += 1
        assistant_message = Message(
            conversation_id=conversation.id, seq=conversation.message_count + 1, role="assistant", content="",
            skill=conversation.skill, model_config_id=UUID(resolution.config_id), provider=resolution.provider,
            meta={"skills": skill_payload, **_assistant_meta(assistant), "model": resolution.summary()},
        )
        db.add(assistant_message)
        conversation.message_count += 1
        await db.flush()
        # 先提交用户消息与助手占位符，保证流中断后对话仍可见
        await db.commit()

        yield {
            "type": "meta",
            "conversationId": str(conversation.id),
            "title": conversation.title,
            **_assistant_meta(assistant),
            **resolution.summary(),
        }
        messages, _system, active_skills, blocked_skills = await build_messages(
            db, conversation=conversation, content=content, assistant=assistant, skills=loaded_skills)
        activated_codes = {_skill_attr(s, "code", "") for s in active_skills}
        activated = [item for item in skill_payload if item["code"] in activated_codes]
        if activated or blocked_skills:
            yield {"type": "skills_activated", "skills": activated, "blocked": blocked_skills}
        if blocked_skills:
            assistant_message.meta = {**(assistant_message.meta or {}), "skillsBlocked": blocked_skills}
        tool_defs = await _build_tools(assistant, active_skills, resolution, current_tool_context(),
                                       blocked_skills)

        tool_messages: list[dict] = []
        tool_log: list[dict] = []
        usage: dict | None = None
        last_flush = time.monotonic()
        for _round in range(MAX_TOOL_ROUNDS):
            pending_calls: list[dict] | None = None
            round_text: list[str] = []
            async for event in providers.stream_chat(
                resolution.provider,
                base_url=resolution.base_url or default_base_url(resolution.provider),
                api_key=resolution.api_key,
                model=resolution.model_name or "default",
                messages=messages + tool_messages,
                tools=tool_defs or None,
                temperature=resolution.temperature,
                max_tokens=resolution.max_tokens,
                top_p=resolution.top_p,
            ):
                if isinstance(event, str):
                    event = {"type": "delta", "text": event}
                if event["type"] == "delta":
                    round_text.append(event["text"])
                    accumulated.append(event["text"])
                    assistant_message.content = "".join(accumulated)
                    if time.monotonic() - last_flush >= PARTIAL_COMMIT_SECONDS:
                        assistant_message.duration_ms = int((time.time() - started) * 1000)
                        await db.commit()
                        last_flush = time.monotonic()
                    yield {"type": "delta", "text": event["text"]}
                elif event["type"] == "usage":
                    usage = event
                elif event["type"] == "tool_calls":
                    pending_calls = event["calls"]
            if not pending_calls:
                if round_text:
                    tool_messages.append({"role": "assistant", "content": "".join(round_text)})
                break
            tool_messages.append(
                {
                    "role": "assistant",
                    "content": "".join(round_text) or None,
                    "tool_calls": [
                        {
                            "id": c["id"],
                            "type": "function",
                            "function": {
                                "name": c["name"],
                                "arguments": json.dumps(c.get("arguments") or {}, ensure_ascii=False),
                            },
                        }
                        for c in pending_calls
                    ],
                }
            )
            from app.ai_tools import registry

            calls = [(call, registry.get(call.get("name", ""))) for call in pending_calls]
            for call, _meta in calls:
                yield {"type": "tool_call", "tool": call.get("name", ""), "params": call.get("arguments") or {}}

            results: list[dict] = []
            readonly = len(calls) > 1 and all(
                meta is not None and not meta["requires_confirmation"] for _call, meta in calls
            )
            if readonly:
                results = list(
                    await asyncio.gather(
                        *(
                            registry.execute(call.get("name", ""), **(call.get("arguments") or {}))
                            for call, _meta in calls
                        )
                    )
                )
                for (call, _meta), result in zip(calls, results):
                    name = call.get("name", "")
                    tool_log.append({"name": name, "params": call.get("arguments") or {}, "result": tool_result_for_model(result)})
                    yield {"type": "tool_result", "tool": name, "result": tool_result_for_model(result)}
            else:
                for call, meta in calls:
                    name = call.get("name", "")
                    args = call.get("arguments") or {}
                    if meta is None:
                        result = {"success": False, "error": f"未知工具: {name}"}
                        tool_log.append({"name": name, "params": args, "result": tool_result_for_model(result)})
                    elif meta["requires_confirmation"]:
                        proposal_payload: dict | None = None
                        preview_payload: dict[str, Any] = {}
                        context = current_tool_context()
                        if context.connection_id is not None and context.user_id is not None:
                            from app.ai_tools import _connection_client
                            from app.services.altium.proposals import create_proposal

                            client, _conn_error = await _connection_client(context.connection_id, context.user_id)
                            if client is not None:
                                try:
                                    proposal_payload = await create_proposal(
                                        db,
                                        client=client,
                                        connection_id=context.connection_id,
                                        user_id=context.user_id,
                                        name=name,
                                        params=args,
                                    )
                                except Exception as exc:  # noqa: BLE001 —— 预览失败退回原直连预览
                                    logger.info("proposal creation skipped: %s", exc)
                        if proposal_payload is None:
                            try:
                                preview_payload = await registry.execute(name, **{**args, "dry_run": True})
                            except Exception as exc:  # noqa: BLE001
                                preview_payload = {"error": f"预览失败: {exc}"}
                        preview = (
                            (proposal_payload or {}).get("preview")
                            or preview_payload.get("preview")
                            or preview_payload.get("error")
                            or "（无预览）"
                        )
                        confirmation = {
                            "name": name,
                            "params": args,
                            "requiresConfirmation": True,
                            "preview": preview,
                        }
                        if proposal_payload:
                            confirmation.update({
                                "proposalId": proposal_payload.get("proposalId"),
                                "operationId": proposal_payload.get("operationId"),
                                "expiresAt": proposal_payload.get("expiresAt"),
                                "document": proposal_payload.get("document"),
                                "risk": proposal_payload.get("risk"),
                                "paramsHash": proposal_payload.get("paramsHash"),
                            })
                        tool_log.append(confirmation)
                        yield {
                            "type": "tool_confirmation_required",
                            "tool": name,
                            "params": args,
                            "preview": preview,
                            "proposalId": confirmation.get("proposalId"),
                            "operationId": confirmation.get("operationId"),
                            "expiresAt": confirmation.get("expiresAt"),
                            "document": confirmation.get("document"),
                            "risk": confirmation.get("risk"),
                        }
                        result = {
                            "success": False,
                            "requiresConfirmation": True,
                            "preview": preview,
                            "proposalId": confirmation.get("proposalId"),
                            "operationId": confirmation.get("operationId"),
                            "expiresAt": confirmation.get("expiresAt"),
                            "error": "写操作待用户确认：确认后请回复「确认执行」",
                        }
                    else:
                        result = await registry.execute(name, **args)
                        tool_log.append({"name": name, "params": args, "result": tool_result_for_model(result)})
                        yield {"type": "tool_result", "tool": name, "result": tool_result_for_model(result)}
                    results.append(result)
            if tool_log:
                assistant_message.meta = {**(assistant_message.meta or {}), "toolLog": list(tool_log)}
            image_messages: list[dict] = []
            for (call, _meta), result in zip(calls, results):
                tool_messages.append(
                    {"role": "tool", "tool_call_id": call["id"],
                     "content": json.dumps(tool_result_for_model(result), ensure_ascii=False)}
                )
                uri = _image_data_uri(result)
                if uri and resolution.supports_image:
                    image_messages.append(
                        image_content_message(resolution.provider, uri,
                                              f"工具 {call.get('name', '')} 返回的截图（实时来源，非对象选择器）")
                    )
            tool_messages.extend(image_messages)

        _finish_message(assistant_message, "".join(accumulated), started)
        if usage:
            assistant_message.prompt_tokens = int(usage.get("promptTokens") or 0)
            assistant_message.completion_tokens = int(usage.get("completionTokens") or 0)
            assistant_message.meta = {**(assistant_message.meta or {}), "usage": usage}
        if assistant is not None:
            assistant.usage_count += 1
        await db.commit()
        yield {
            "type": "done",
            "messageId": str(assistant_message.id),
            "durationMs": assistant_message.duration_ms,
            "usage": usage or None,
        }
    except (GeneratorExit, asyncio.CancelledError):
        await _persist_partial(db, assistant_message, "".join(accumulated), started, "cancelled")
        raise
    except Exception as exc:  # noqa: BLE001 —— 流式通道内兜底，错误回传前端
        request_id = uuid4().hex
        if isinstance(exc, (providers.ProviderError, GatewayError)):
            message = str(exc)
            request_id = exc.request_id
        elif isinstance(exc, HTTPException):
            message = str(exc.detail)
        else:
            message = "chat_failed"
        logger.warning("chat failed category=%s requestId=%s", type(exc).__name__, request_id)
        await _persist_partial(db, assistant_message, "".join(accumulated), started, message)
        error: dict = {"type": "error", "code": _error_code(exc), "message": message, "requestId": request_id}
        if isinstance(exc, CredentialError):
            error["code"] = "credential"
        yield error
        done: dict = {"type": "done"}
        if assistant_message is not None:
            done["messageId"] = str(assistant_message.id)
        yield done
    finally:
        if context_token is not None:
            reset_tool_context(context_token)
