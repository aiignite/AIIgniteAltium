import uuid
from sqlalchemy import JSON, Boolean, Double, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models.base import SoftDeleteMixin, TimestampMixin, UUIDPkMixin


class AISkill(UUIDPkMixin, TimestampMixin, SoftDeleteMixin, Base):
    """技能：可复用的任务级提示词模板（对齐 AIIgnitePLM ai_skills / AIDriveNote ai_skills）。"""

    __tablename__ = "ai_skills"

    code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str] = mapped_column(String(500), default="", nullable=False)
    category: Mapped[str] = mapped_column(String(50), default="business", nullable=False)
    icon: Mapped[str] = mapped_column(String(30), default="sparkles", nullable=False)
    prompt_template: Mapped[str] = mapped_column(Text, default="", nullable=False)
    keywords: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    # 该技能启用时额外放开/限定的工具子集（legacy: 空 = 不限制；contract>=1: 空 = 无额外授权）
    tool_codes: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    # 命中打分加权（0-100，越高越容易被采纳）
    priority: Mapped[int] = mapped_column(Integer, default=50, nullable=False)
    # 任务契约（S1）：版本、能力要求、可信分析器、输出 schema、风险等级与缺数据处理策略
    version: Mapped[str] = mapped_column(String(20), default="1.0.0", nullable=False)
    # 0 = 旧版纯提示词技能（空 tool_codes 表示不限制）；1 = 新契约（空 tool_codes 表示无额外授权）
    contract_version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    requires_capabilities: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    requires_freshness: Mapped[str] = mapped_column(String(30), default="", nullable=False)
    analyzer_ids: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    output_schema: Mapped[str] = mapped_column(String(50), default="", nullable=False)
    risk_class: Mapped[str] = mapped_column(String(20), default="read_only", nullable=False)
    on_missing_data: Mapped[str] = mapped_column(String(30), default="report_insufficient_data", nullable=False)
    eval_set: Mapped[str] = mapped_column(String(100), default="", nullable=False)
    # 预留：few-shot、输出 schema 等
    extra_config: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    is_system: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class AIAssistant(UUIDPkMixin, TimestampMixin, SoftDeleteMixin, Base):
    """助手：角色人设 + 系统提示词 + 绑定技能（对齐 AIIgnitePLM ai_assistants）。"""

    __tablename__ = "ai_assistants"

    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str] = mapped_column(String(500), default="", nullable=False)
    avatar: Mapped[str] = mapped_column(String(30), default="bot", nullable=False)
    category: Mapped[str] = mapped_column(String(50), default="General", nullable=False)
    system_prompt: Mapped[str] = mapped_column(Text, default="", nullable=False)
    greeting: Mapped[str] = mapped_column(Text, default="", nullable=False)
    skill_codes: Mapped[list] = mapped_column(JSON, default=list, nullable=False)  # 推荐技能 code 列表
    # 可用工具子集（空 = 全部）；与模型能力取交集
    tool_codes: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    model_config_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    # 采样参数覆盖（空 = 继承模型配置）
    temperature: Mapped[float | None] = mapped_column(Double, nullable=True)
    max_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_system: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    usage_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
