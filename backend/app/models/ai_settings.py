"""模型与密钥配置（batch 40）。

两张表：

- `ai_settings`：**单行表**（`id` 只能是 1）。全机一份模型配置，密钥加密存。
  没这一行 = 沿用 `.env` 里的配置；有了这一行 = 以库为准（后台改完立即生效）。
- `ai_settings_events`：**只追加**的配置变更/连通性测试事件。

为什么事件不写审计表：`access_audit_logs.family_id` / `child_id` 是 NOT NULL，
而「改模型密钥」是**全机事件**，不属于任何一个家庭或孩子。硬塞进去就得伪造一个
family_id，等于把审计链的语义弄脏。所以单独一张只追加表，PG 上加触发器禁止 UPDATE/DELETE。
"""
import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint, DateTime, ForeignKey, Integer, String, Text, func, text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base


class AiSettings(Base):
    """全机模型配置（单行）。"""

    __tablename__ = "ai_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_ai_settings_singleton"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1, server_default=text("1"))
    provider: Mapped[str] = mapped_column(String(40), default="ark", server_default="ark")
    base_url: Mapped[str] = mapped_column(String(300))
    model: Mapped[str] = mapped_column(String(120))
    # 密钥只存密文（Fernet，密钥从 JWT_SECRET 派生）；空 = 没有密钥
    api_key_cipher: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    updated_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)


class AiSettingsEvent(Base):
    """配置变更与连通性测试事件（只追加）。"""

    __tablename__ = "ai_settings_events"
    __table_args__ = (
        CheckConstraint("action IN ('update', 'test_ok', 'test_fail')",
                        name="ck_ai_settings_events_action"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    action: Mapped[str] = mapped_column(String(40))
    # 只记「改了什么」，**绝不记密钥明文或密文**
    detail: Mapped[str] = mapped_column(Text, default="", server_default="")
