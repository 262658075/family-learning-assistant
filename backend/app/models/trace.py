"""AI trace（T1/T2）：一次模型调用一行，不塞进 Message。

T1 记「请求里到底有什么」：最终 System Prompt、history、blocks、decision；
T2 记「模型原样说了什么」：provider 边界拿到的 raw_content、finish_reason、
clean_reply 之后的 clean_content、校验结果。
同一行用 `trace_id` 串起来；默认关闭，TTL 7 天，过期硬删。
"""
import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base

JsonType = JSON().with_variant(JSONB(), "postgresql")


class AiTrace(Base):
    __tablename__ = "ai_traces"
    __table_args__ = (
        Index("ix_ai_traces_child_created", "child_id", "created_at"),
        Index("ix_ai_traces_expires", "expires_at"),
    )

    trace_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
        server_default=func.gen_random_uuid())
    family_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("families.id", ondelete="CASCADE"), index=True)
    child_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("child_profiles.id", ondelete="CASCADE"), index=True)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=True)

    user_message_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("messages.id", ondelete="SET NULL"), nullable=True)
    assistant_message_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("messages.id", ondelete="SET NULL"), nullable=True)

    source: Mapped[str] = mapped_column(String(12), default="text", server_default="text")
    provider: Mapped[str] = mapped_column(String(40), default="", server_default="")
    model: Mapped[str] = mapped_column(String(120), default="", server_default="")
    params: Mapped[dict] = mapped_column(JsonType, default=dict, server_default=text("'{}'"))

    system_prompt: Mapped[str] = mapped_column(Text, default="", server_default="")
    history: Mapped[list] = mapped_column(JsonType, default=list, server_default=text("'[]'"))
    blocks: Mapped[dict] = mapped_column(JsonType, default=dict, server_default=text("'{}'"))
    decision: Mapped[dict] = mapped_column(JsonType, default=dict, server_default=text("'{}'"))

    # T2：都允许为空——模型失败时没有 raw，但 T1 仍然要能证明请求已发出。
    raw_content: Mapped[str | None] = mapped_column(Text, nullable=True)
    clean_content: Mapped[str | None] = mapped_column(Text, nullable=True)
    finish_reason: Mapped[str | None] = mapped_column(String(30), nullable=True)
    usage: Mapped[dict] = mapped_column(JsonType, default=dict, server_default=text("'{}'"))
    validation: Mapped[dict] = mapped_column(JsonType, default=dict, server_default=text("'{}'"))
    # 只存开关，不存隐藏 reasoning 正文。
    thinking: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
