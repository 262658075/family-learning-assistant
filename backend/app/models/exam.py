"""摸底考核的「作答 / 阅卷 / 诊断」四张表（batch 50）。

和 `Assessment`（卷子本身）分开，是因为它们的生命周期完全不同：
- `assessments` 是家长出的**卷子**，一份卷可以没人做、也可以做好几轮（复测）；
- `assessment_attempts` 是**一次作答**（谁、什么时候、做没做完、交没交卷）；
- `attempt_answers` 是**每道题的作答与判定**（判不准就标 uncertain，不记成错）；
- `knowledge_states` + `knowledge_events` 是**知识点掌握**：当前状态一页，变化轨迹一条条追加，
  绝不覆盖历史（顾问草案 §8 的硬要求）。

几个刻意的取舍
--------------
- 判定只存 `verdict`（correct / incorrect / uncertain / skipped / pending），**不存分数**：
  孩子端不出现总分排名（草案 §9.4），家长看到的是诊断而不是阅卷工作台（§9.5）。
- `uncertain` 是**一等公民**，不是「错题」的变体：判不准时宁可留给家长确认，也不冤枉孩子。
- 知识点状态按 `(child, subject, point)` 唯一；`knowledge_events` 只追加。
"""
import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base

JsonType = JSON().with_variant(JSONB(), "postgresql")


class AssessmentAttempt(Base):
    __tablename__ = "assessment_attempts"
    __table_args__ = (
        Index("ix_attempts_child_started", "child_id", "started_at"),
        Index("ix_attempts_assessment", "assessment_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
        server_default=func.gen_random_uuid())
    family_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("families.id", ondelete="CASCADE"), index=True)
    child_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("child_profiles.id", ondelete="CASCADE"), index=True)
    assessment_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("assessments.id", ondelete="CASCADE"))

    # in_progress / submitted / graded / abandoned
    status: Mapped[str] = mapped_column(String(12), default="in_progress", server_default="in_progress")
    # formal（正式摸底，受冷却）/ practice（随堂练习，不受冷却）/ retest（阶段复测）
    kind: Mapped[str] = mapped_column(String(12), default="formal", server_default="formal")

    item_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    answered_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 家长「提前重来一轮」时写在这里（审计里也有，但报告里要能看见为什么这轮不冷却）
    force_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)

    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now())
    last_activity_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    graded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    model_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    # 诊断报告（给家长看的那一版）：薄弱点、建议、待确认条数，都是结构化 JSON
    report: Mapped[dict] = mapped_column(JsonType, default=dict, server_default=text("'{}'"))


class AttemptAnswer(Base):
    __tablename__ = "attempt_answers"
    __table_args__ = (
        UniqueConstraint("attempt_id", "item_no", name="uq_attempt_answers_item"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
        server_default=func.gen_random_uuid())
    attempt_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("assessment_attempts.id", ondelete="CASCADE"), index=True)

    item_no: Mapped[int] = mapped_column(Integer)
    # choice（点选）/ text（手打、填空、计算过程）
    answer_kind: Mapped[str] = mapped_column(String(10), default="text", server_default="text")
    answer_text: Mapped[str] = mapped_column(Text, default="", server_default="")

    # pending（还没判）/ correct / incorrect / uncertain / skipped
    verdict: Mapped[str] = mapped_column(String(12), default="pending", server_default="pending")
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    reason: Mapped[str] = mapped_column(Text, default="", server_default="")
    # 知识未接触 / 概念不理解 / 前置缺失 / 方法不会 / 执行错误 / 偶然失误
    error_type: Mapped[str | None] = mapped_column(String(20), nullable=True)

    graded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # 家长对 uncertain 的人工确认（不改孩子答案，只改判定）
    reviewed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reviewed_verdict: Mapped[str | None] = mapped_column(String(12), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    review_note: Mapped[str | None] = mapped_column(String(200), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class KnowledgeState(Base):
    """一个孩子在一个科目下的一个知识点，现在处于什么状态。

    只放「当前」，历史在 `knowledge_events`。状态刻意不叫「掌握/未掌握」，因为
    顾问草案 §6 说得对：一次答对不代表掌握，一次答错也不代表不会。
    """
    __tablename__ = "knowledge_states"
    __table_args__ = (
        UniqueConstraint("child_id", "subject", "point", name="uq_knowledge_state"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
        server_default=func.gen_random_uuid())
    child_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("child_profiles.id", ondelete="CASCADE"), index=True)
    subject: Mapped[str] = mapped_column(String(20))
    point: Mapped[str] = mapped_column(String(80))

    # unknown / weak / learning / stable
    status: Mapped[str] = mapped_column(String(12), default="unknown", server_default="unknown")
    error_type: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # 列名是历史包袱（v5）：这里数的是 knowledge_events 轨迹条数，含判不准与复核留痕，
    # **不是实际作答观察次数**。对外展示用报告里的 evidence_events / evidence_observed。
    # v6（2026-12-09）起它**不再参与状态台阶**判断：状态只看按真实作答轮次聚合后的判定
    # （同一轮的复核再多也不能多跨一档）；本列只留作历史计数与兼容展示。
    # v7（2026-12-09）：stable 的判对轮次另从 ``AttemptAnswer.verdict`` 聚合，不复用本列。
    evidence_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class KnowledgeEvent(Base):
    """知识点变化轨迹：只追加，永不覆盖（草案 §8「保留历史变化轨迹」）。"""
    __tablename__ = "knowledge_events"
    __table_args__ = (
        Index("ix_knowledge_events_child_created", "child_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
        server_default=func.gen_random_uuid())
    child_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("child_profiles.id", ondelete="CASCADE"), index=True)
    subject: Mapped[str] = mapped_column(String(20))
    point: Mapped[str] = mapped_column(String(80))

    attempt_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("assessment_attempts.id", ondelete="SET NULL"), nullable=True)
    assessment_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("assessments.id", ondelete="SET NULL"), nullable=True)

    verdict: Mapped[str] = mapped_column(String(12), default="uncertain", server_default="uncertain")
    error_type: Mapped[str | None] = mapped_column(String(20), nullable=True)
    note: Mapped[str] = mapped_column(Text, default="", server_default="")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now())


class AssessmentSettings(Base):
    """家庭级的摸底设置（目前只有冷却天数）。不写死在代码里，家长能调（草案 §7）。"""
    __tablename__ = "assessment_settings"

    family_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("families.id", ondelete="CASCADE"), primary_key=True)
    cooldown_days: Mapped[int] = mapped_column(Integer, default=30, server_default="30")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
