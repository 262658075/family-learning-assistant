import uuid
from datetime import datetime
from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.models import Base


class MemoryEvent(Base):
    """一条记忆候选/记忆事实。

    铁律（见 docs/MEMORY-DESIGN.md）：
    - 入库一律 pending，不会自动 accepted；
    - 必须挂来源：聊天记忆挂 source_message_id，摸底记忆挂 source_attempt_id；
      source_quote 必须是可核对的原文/真题记录；
    - rejected / superseded 都不删——它们本身就是证据；
    - provenance_type 标明记忆是模型提炼（model）还是人工纠正（manual），
      人工来源没有模型置信度（confidence 必须为 NULL），且必须有 corrected_from。
    """
    __tablename__ = "memory_events"
    __table_args__ = (
        CheckConstraint(
            "category IN ('interest', 'preference', 'goal', 'fact')",
            name="ck_memory_category",
        ),
        CheckConstraint(
            "status IN ('pending', 'accepted', 'rejected', 'superseded')",
            name="ck_memory_status",
        ),
        CheckConstraint(
            "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
            name="ck_memory_confidence",
        ),
        CheckConstraint(
            "provenance_type IN ('model', 'manual')",
            name="ck_memory_provenance",
        ),
        CheckConstraint(
            "provenance_type <> 'manual' OR confidence IS NULL",
            name="ck_memory_manual_confidence",
        ),
        CheckConstraint(
            "provenance_type <> 'manual' OR corrected_from IS NOT NULL",
            name="ck_memory_manual_corrected_from",
        ),
        # 记忆必须有据可查：要么来自一条真实聊天消息，要么来自一次真实摸底。
        # 两条来源互斥（服务层保证），但数据库只要求「至少有一个」。
        CheckConstraint(
            "source_message_id IS NOT NULL OR source_attempt_id IS NOT NULL",
            name="ck_memory_has_source",
        ),
        UniqueConstraint("source_message_id", "category", "content",
                         name="uq_memory_source_category_content"),
        UniqueConstraint("source_attempt_id", "category", "content",
                         name="uq_memory_attempt_category_content"),
        Index("ix_memory_child_status", "child_id", "status"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True,
                                          default=uuid.uuid4, server_default=func.gen_random_uuid())
    family_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True),
                                                 ForeignKey("families.id", ondelete="CASCADE"), index=True)
    child_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True),
                                                ForeignKey("child_profiles.id", ondelete="CASCADE"), index=True)
    category: Mapped[str] = mapped_column(String(40))
    content: Mapped[str] = mapped_column(Text)
    source_message_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("messages.id", ondelete="RESTRICT"), index=True,
        nullable=True)
    # 摸底来源：与 source_message_id 二选一（batch 51，0024）。
    # 习题/答案本身不是「孩子原话」，所以证据由服务端从真实的作答记录拼出来，
    # 不让模型自己写 quote；source_item_no 指向具体题号，便于家长回看。
    source_attempt_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("assessment_attempts.id", ondelete="CASCADE"),
        index=True, nullable=True)
    source_item_no: Mapped[int | None] = mapped_column(nullable=True)
    source_quote: Mapped[str] = mapped_column(Text)
    confidence: Mapped[float | None] = mapped_column(Numeric(4, 3), nullable=True)
    provenance_type: Mapped[str] = mapped_column(String(20), nullable=False, server_default="model")
    status: Mapped[str] = mapped_column(String(20), default="pending", server_default="pending")
    proposed_by: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    superseded_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("memory_events.id", ondelete="SET NULL"), nullable=True)
    corrected_from: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("memory_events.id", ondelete="SET NULL"), nullable=True)
