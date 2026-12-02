import uuid
from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models.base import TimestampMixin, UUIDPkMixin


class AltiumChangeProposal(UUIDPkMixin, TimestampMixin, Base):
    """不可变变更提案：审批绑定具体连接/文档/参数 hash，执行前原子认领。"""

    __tablename__ = "alt_change_proposals"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sys_users.id"), nullable=False, index=True)
    connection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("alt_connections.id", ondelete="CASCADE"), nullable=False, index=True
    )
    operation_id: Mapped[str] = mapped_column(String(80), nullable=False, unique=True)
    command: Mapped[str] = mapped_column(String(100), nullable=False)
    command_version: Mapped[str] = mapped_column(String(20), default="1.0", nullable=False)
    document_kind: Mapped[str] = mapped_column(String(20), default="", nullable=False)
    document_name: Mapped[str] = mapped_column(String(300), default="", nullable=False)
    document_path: Mapped[str] = mapped_column(String(1000), default="", nullable=False)
    params: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    params_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    before: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    preview: Mapped[str] = mapped_column(Text, default="", nullable=False)
    risk: Mapped[str] = mapped_column(String(20), default="design_state", nullable=False)
    # awaiting_approval | approved | executing | succeeded | failed | unknown |
    # unverified | verification_failed | rejected | expired | stale
    status: Mapped[str] = mapped_column(String(20), default="awaiting_approval", nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    approved_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("sys_users.id"), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_hash: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempt: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    audit_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("alt_command_audits.id"), nullable=True)
    verification: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    error: Mapped[str] = mapped_column(Text, default="", nullable=False)
