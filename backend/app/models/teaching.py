"""会话级教学状态（W3 状态机）。

一张表只跟一段会话走：`none / awaiting_answer / processing / retryable`。
`version` 是乐观锁，`processing_owner` 是租约——模型调用可能长达两分钟，
不能让第二个请求在第一个请求还没回来时也去推进同一段对话。

题目身份、上一个问题、失败次数都放在这里；**不放答案正文**，避免把标准答案
额外复制到一张生命周期更长的表里。
"""
import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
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


class ConversationTeachingState(Base):
    __tablename__ = "conversation_teaching_states"
    __table_args__ = (
        Index("ix_teaching_state_child", "child_id"),
        Index("ix_teaching_state_expires", "expires_at"),
    )

    conversation_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True)
    family_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("families.id", ondelete="CASCADE"), index=True)
    child_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("child_profiles.id", ondelete="CASCADE"))

    # none / awaiting_answer / processing / retryable
    state: Mapped[str] = mapped_column(
        String(20), default="none", server_default="none")
    topic: Mapped[str | None] = mapped_column(String(200), nullable=True)
    problem_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    concept: Mapped[str | None] = mapped_column(String(80), nullable=True)
    last_question: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_question_seq: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pending_answer_seq: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_child_answer: Mapped[str | None] = mapped_column(Text, nullable=True)

    failure_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    processing_owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    processing_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    processing_lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"))

    # 排队只存 message_id / seq / text；最多 3 条，一次只推进一条
    queue: Mapped[list] = mapped_column(
        JsonType, default=list, server_default=text("'[]'"))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
