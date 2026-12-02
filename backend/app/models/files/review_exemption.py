import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models.base import TimestampMixin, UUIDPkMixin


class ReviewExemption(UUIDPkMixin, TimestampMixin, Base):
    """规则豁免：绑定工程、规则、对象与快照版本，记录理由与批准人。

    设计变更后旧豁免不会自动延续：查询只使用与当前快照版本匹配的 active 记录。
    """

    __tablename__ = "fls_review_exemptions"
    __table_args__ = (
        UniqueConstraint("project_id", "rule_id", "object_ref", "snapshot_version",
                         name="uq_fls_review_exemptions_object"),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("fls_projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    rule_id: Mapped[str] = mapped_column(String(100), nullable=False)
    object_ref: Mapped[str] = mapped_column(String(300), nullable=False)
    snapshot_version: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    approved_by_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sys_users.id"), nullable=False)
    approved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # active | revoked | expired
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)
