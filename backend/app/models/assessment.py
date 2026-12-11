"""摸底试卷（batch 49）。

为什么单独一张表、而不是塞进 memory 或 conversation
----------------------------------------------------
试卷是**家长**产出、**孩子**用的东西：
- 家长后台生成、下载、决定要不要让孩子做（`status` 三态：draft / active / archived）；
- 孩子那边**不吐文件**，只能靠助理在对话里一题一题带（提示词注入的上游就是这张表）。

所以它必须能被「家长-孩子」这一对独立地查询、独立地归档，而 memory 是证据链、
conversation 是聊天记录，语义不一样。

答案存在 `items`（JSONB）里，按**五相位**准入孩子聊天：
- `not_started` / `answering` / `abandoned`：答案零注入；
- `submitted` / `graded`：只在孩子明确指向某一道题时，注入**这一道**的 answer + hint；
- 任何相位都不整卷注入；家长下载/详情接口仍可见整卷答案。
"""
import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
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

# 真库是 JSONB（能查、能索引）；测试用 SQLite 时退成普通 JSON，DDL 才建得出来
ItemsType = JSON().with_variant(JSONB(), "postgresql")


class Assessment(Base):
    __tablename__ = "assessments"
    __table_args__ = (
        Index("ix_assessments_child_created", "child_id", "created_at"),
        # 一个孩子同时只能有一份 active（不然孩子那边不知道该跟着哪份卷子）。
        # SQLite 没有 postgresql_where，但它支持 sqlite_where —— 两边都写，语义一致。
        Index(
            "uq_assessments_one_active_per_child",
            "child_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
            sqlite_where=text("status = 'active'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
        server_default=func.gen_random_uuid())
    family_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("families.id", ondelete="CASCADE"), index=True)
    child_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("child_profiles.id", ondelete="CASCADE"), index=True)

    subject: Mapped[str] = mapped_column(String(20))
    title: Mapped[str] = mapped_column(String(120))
    grade_snapshot: Mapped[str | None] = mapped_column(String(30), nullable=True)
    stage: Mapped[str] = mapped_column(String(20))

    item_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    items: Mapped[list] = mapped_column(ItemsType, default=list, server_default=text("'[]'"))
    content_md: Mapped[str] = mapped_column(Text, default="", server_default="")

    # batch 50：出卷依据（没有教材库，所以这三样由家长填/选，模型据此不超纲）
    textbook: Mapped[str | None] = mapped_column(String(60), nullable=True)
    scope: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # formal（正式摸底）/ practice（随堂练习）/ retest（阶段复测）
    target: Mapped[str] = mapped_column(String(12), default="formal", server_default="formal")
    # 出题后自检的结论（剔掉了哪些题、为什么），出完就能查
    selfcheck: Mapped[dict] = mapped_column(ItemsType, default=dict, server_default=text("'{}'"))

    status: Mapped[str] = mapped_column(String(12), default="draft", server_default="draft")
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    model_name: Mapped[str | None] = mapped_column(String(120), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now())
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
