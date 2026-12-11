import uuid
from datetime import datetime
from sqlalchemy import Boolean, DateTime, ForeignKey, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.models import Base

class ChildProfile(Base):
    __tablename__ = "child_profiles"
    __table_args__ = (UniqueConstraint("user_id", name="uq_child_profiles_user"),)
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid())
    family_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("families.id", ondelete="CASCADE"), index=True)
    display_name: Mapped[str] = mapped_column(String(100))
    # P0 身份档案：孩子希望被怎么叫（小名）。空着就用 display_name。
    nickname: Mapped[str | None] = mapped_column(String(40), nullable=True)
    grade: Mapped[str | None] = mapped_column(String(30), nullable=True)
    preferred_language: Mapped[str] = mapped_column(String(20), default="zh-CN", server_default="zh-CN")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    # v2.0：孩子自己的登录账号（1:1，可空）；建档人（verified=应用层写入 / backfill_guess=迁移推测）
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_by_member_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("family_members.id", ondelete="SET NULL"), nullable=True)
    created_by_source: Mapped[str] = mapped_column(
        String(20), default="verified", server_default="verified")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    family = relationship("Family", back_populates="children")
