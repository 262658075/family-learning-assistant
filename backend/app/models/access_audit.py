"""敏感数据访问审计（迁移 0015 / 0017 / 0018）。

和 `child_permission_events` 不是一回事：
- 权限事件：谁给谁授/撤了什么权（授权变更）；
- 本表：**谁在什么时候读了哪个孩子的哪段数据**（读取行为），不记录内容本身。

0018 起本表是**防篡改**的（见 `app/services/audit_chain.py`）：
- 每一行带 `seq`（链上序号，单调递增）、`prev_hash`、`row_hash`，构成哈希链；
- `row_hash` 覆盖全部业务字段，改任何一个字段都会被 `verify_chain()` 抓出来；
- 保留策略只允许删**最老的一批连续前缀**，删之前在 `audit_retention_anchors` 里留下锚点，
  所以链从锚点之后仍然可以完整校验。
"""
import uuid
from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Index, Integer, String, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base


class AccessAuditLog(Base):
    __tablename__ = "access_audit_logs"
    __table_args__ = (
        Index("ix_audit_child_time", "child_id", "created_at"),
        Index("ix_audit_actor_time", "actor_user_id", "created_at"),
        Index("ix_audit_seq", "seq", unique=True),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True,
                                          default=uuid.uuid4, server_default=func.gen_random_uuid())
    # 链上序号：由 audit_chain 在持有链头行锁时分配，保证「链顺序 == seq 顺序」。
    # 不能靠 created_at 排序：并发写入可能落在同一微秒，顺序会和链不一致。
    seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # 下面三列**故意不建外键**（迁移 0020）：审计行是历史证据，指向的家庭/孩子/账号
    # 以后可能被删除（删档案、删家庭、注销账号）。如果留着外键：
    # - ON DELETE CASCADE 会把审计行一起删掉 —— 从链中间删行 = 链断，校验永远失败；
    # - ON DELETE SET NULL 会**改写**审计行 —— row_hash 覆盖这些字段，改了就是断链；
    # - ON DELETE NO ACTION 会让「删掉任何有审计记录的孩子」直接失败，等于没有删除功能。
    # 所以：审计行原地保留、字段一个都不动，指向的实体没了就让它悬空。
    family_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    child_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # read_conversations / read_messages / review_memory / correct_memory
    action: Mapped[str] = mapped_column(String(40), nullable=False)
    target_type: Mapped[str] = mapped_column(String(40), nullable=False)   # conversation / memory
    target_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # 这次读取凭什么权限：grant / self_grant / manual / child_self
    authorization_basis: Mapped[str | None] = mapped_column(String(20), nullable=True)
    result: Mapped[str] = mapped_column(String(20), nullable=False)        # success / denied
    # 设备信息（迁移 0017）：全家共用一个后台密码时，审计靠这两列「不分人、但分设备」
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # 哈希链（迁移 0018）
    chain_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    prev_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    row_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AuditChainHead(Base):
    """链头（单行，id 恒为 1）。写入时对它加行锁，把并发写审计串行化。"""
    __tablename__ = "audit_chain_head"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)          # 恒为 1
    last_seq: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    last_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    last_row_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AuditRetentionAnchor(Base):
    """保留策略留下的锚点：记录「删到哪一条、它的哈希是什么」。

    没有它，删掉最老的一批之后链就断在开头、永远验不过；有了它，校验从锚点续上。
    """
    __tablename__ = "audit_retention_anchors"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    purged_through_seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    purged_through_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    purged_through_created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False)
    rows_deleted: Mapped[int] = mapped_column(Integer, nullable=False)
    retention_days: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
