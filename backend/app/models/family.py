import uuid
from datetime import datetime
from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.models import Base

class Family(Base):
    __tablename__ = "families"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid())
    name: Mapped[str] = mapped_column(String(120))
    # P0 身份档案（12-09 拍板）：助理在这个家里叫什么。由系统强制注入提示词，
    # 不靠模型「回忆」——孩子给它起了名字（比如「豆包」），每轮对话都要用上。
    assistant_name: Mapped[str] = mapped_column(
        String(40), default="小汐", server_default="小汐")
    # 家庭后台（路由器式，12-07 拍板）：全家一个密码，绑一个 owner 账号 —— 审计与权限都要挂人。
    # 不设（NULL）就是「还没初始化后台」；单家庭部署下最多一个家庭会设。
    console_password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    console_owner_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    locale: Mapped[str] = mapped_column(String(20), default="zh-CN", server_default="zh-CN")
    timezone: Mapped[str] = mapped_column(String(60), default="Asia/Shanghai", server_default="Asia/Shanghai")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    members = relationship("FamilyMember", back_populates="family")
    children = relationship("ChildProfile", back_populates="family")

class FamilyMember(Base):
    """一段家庭成员关系。

    v2.0：退出不删行，只写 left_at（保留退出史）；重新加入 = 新的一行、新 id。
    授权绑定的是 FamilyMember.id，所以退出后再加入，旧授权不会复活。
    """
    __tablename__ = "family_members"
    __table_args__ = (
        CheckConstraint("role IN ('parent', 'guardian', 'collaborator', 'child')",
                        name="ck_family_members_role"),
        # 「同一家庭、同一用户、同时只能有一段在职关系」
        Index("uq_family_user_active", "family_id", "user_id",
              unique=True, postgresql_where=text("left_at IS NULL"),
              sqlite_where=text("left_at IS NULL")),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid())
    family_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("families.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    left_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    family = relationship("Family", back_populates="members")
    user = relationship("User", back_populates="memberships")


class FamilyInvite(Base):
    """一次性邀请码：凭码加入家庭，码有有效期、只能用一个。

    role 只允许 guardian / collaborator —— 孩子账号不能靠邀请创建。
    """
    __tablename__ = "family_invites"
    __table_args__ = (
        CheckConstraint("role IN ('guardian', 'collaborator')", name="ck_invite_role"),
        Index("ix_invite_family", "family_id"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True,
                                          default=uuid.uuid4, server_default=func.gen_random_uuid())
    family_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("families.id", ondelete="CASCADE"), nullable=False)
    # 只存 SHA-256 摘要，不存明文码
    code_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    role: Mapped[str] = mapped_column(String(20), default="guardian", server_default="guardian")
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    used_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
