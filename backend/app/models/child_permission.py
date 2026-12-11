"""孩子级访问授权（CHILD-ACCESS-DESIGN v2.0）。

设计要点：
- 角色只说明「你是家里人」，能不能看某个孩子由授权表决定；
- 授权一行只放一项权限，可单条撤销、单条审计；
- 授权变化只追加事件，不改历史；
- 默认拒绝：查不到有效授权就是没有；
- v2.0 起授权绑定 `family_member_id`（不是 user）：成员退出（left_at 非空）即失效，
  重新加入是新成员行，旧授权不会复活。
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base

PERMISSIONS = (
    "manage_profile",
    "manage_permissions",
    "create_chat",
    "send_message",
    "read_chat",
    "review_memory",
)


def _uuid():
    return uuid.uuid4()


def _now():
    return datetime.now(timezone.utc)


class ChildPermissionGrant(Base):
    """一条授权：某段成员关系，对某个孩子，拥有某一项权限。"""

    __tablename__ = "child_permission_grants"
    __table_args__ = (
        CheckConstraint(
            "permission IN ('manage_profile','manage_permissions','create_chat',"
            "'send_message','read_chat','review_memory')",
            name="ck_grant_permission",
        ),
        Index("ix_grant_child", "child_id"),
        Index("ix_grant_member", "family_member_id"),
        # 同一成员、同一孩子、同一权限，只能有一条「未撤销」的授权
        Index("uq_active_grant", "child_id", "family_member_id", "permission",
              unique=True, postgresql_where=text("revoked_at IS NULL"),
              sqlite_where=text("revoked_at IS NULL")),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    family_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("families.id", ondelete="CASCADE"), nullable=False)
    child_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("child_profiles.id", ondelete="CASCADE"), nullable=False)
    family_member_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("family_members.id", ondelete="CASCADE"), nullable=False)
    permission: Mapped[str] = mapped_column(String(40), nullable=False)

    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    granted_by: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    authorization_basis: Mapped[str] = mapped_column(String(40), default="creator", nullable=False)
    grant_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_by: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)


class ChildPermissionEvent(Base):
    """授权变化事件：只追加，不改不删。"""

    __tablename__ = "child_permission_events"
    __table_args__ = (
        CheckConstraint("action IN ('grant','revoke','expire')", name="ck_event_action"),
        Index("ix_event_child", "child_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=_uuid)
    family_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    child_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    grant_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    target_user_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    # v2.0：审计仍然记「人」（target_user_id），另记成员关系便于追溯「哪一段关系」
    target_member_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    permission: Mapped[str] = mapped_column(String(40), nullable=False)
    action: Mapped[str] = mapped_column(String(20), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    authorization_basis: Mapped[str] = mapped_column(String(40), default="creator", nullable=False)
