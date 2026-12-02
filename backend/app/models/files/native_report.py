import uuid

from sqlalchemy import JSON, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models.base import SoftDeleteMixin, TimestampMixin, UUIDPkMixin


class NativeReport(UUIDPkMixin, TimestampMixin, SoftDeleteMixin, Base):
    """Altium 原生 ERC/DRC 报告：绑定工程与快照版本，保留原始文本、解析结果与能力契约。"""

    __tablename__ = "fls_native_reports"

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("fls_projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sys_users.id"), nullable=False)
    snapshot_version: Mapped[int] = mapped_column(Integer, nullable=False)
    report_name: Mapped[str] = mapped_column(String(300), default="", nullable=False)
    report_kind: Mapped[str] = mapped_column(String(20), default="unknown", nullable=False)
    design: Mapped[str] = mapped_column(String(300), default="", nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    content: Mapped[str] = mapped_column(Text, default="", nullable=False)
    parsed: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    contract: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
