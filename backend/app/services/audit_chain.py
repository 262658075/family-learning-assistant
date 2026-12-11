"""审计防篡改：哈希链 + 只追加 + 保留策略（迁移 0018）。

为什么需要
----------
审计日志原来就是库里一张普通表：有 DB 写权限的人（或者一次写错的迁移、一次被改坏的备份恢复）
可以悄悄改一行「谁读过孩子的聊天」，事后没人发现。孩子的聊天记录被谁读过，是这个产品里
最敏感的事实之一 —— 它必须**能被发现被改过**。

三道防线
--------
1. **哈希链**：每行 `row_hash = sha256(规范化(全部业务字段) + prev_hash)`，`seq` 单调递增。
   改任何字段、删中间任何一行、插一行假记录，链都会在那一处断掉，`verify_chain()` 能定位到断点。
2. **只追加**（PostgreSQL 触发器）：`access_audit_logs` 禁止 UPDATE；禁止 DELETE，
   除非事务里显式 `SET LOCAL companion.audit_maintenance = 'on'`（只有保留策略清理会这么干）。
3. **保留策略留锚点**：只允许删**最老的一批连续前缀**，删之前把「删到哪一条、它的哈希」写进
   `audit_retention_anchors`，校验从锚点续上 —— 既能清理老数据，又不会让链变成「无法验证」。

边界（说清楚，别夸大）
----------------------
- 防的是「事后改动被发现」，不是「有 root 的人改不了」：拿到 DB 超级用户权限的人可以
  整条链重算一遍。所以真正的兜底仍然是**备份**（备份在库外，链重算也碰不到）。
- 校验结果只对「库里现在有什么」负责；被删掉又没留锚点的行，校验发现不了（所以删除走保留策略）。
"""
import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from app.models.access_audit import (
    AccessAuditLog, AuditChainHead, AuditRetentionAnchor,
)

GENESIS_HASH = "0" * 64
CHAIN_VERSION = 1

# 参与哈希的字段，顺序固定 —— 改顺序等于换算法，旧行的哈希就验不过了
_HASH_FIELDS = (
    "chain_version", "seq", "row_id", "family_id", "child_id", "actor_user_id",
    "action", "target_type", "target_id", "authorization_basis", "result",
    "client_ip", "user_agent", "created_at", "prev_hash",
)


def _norm(value) -> str:
    """把值规范成稳定的字符串。

    时间一律转成 UTC 再格式化：PG 存 timestamptz、SQLite 存字符串，读回来的 tzinfo 不一样，
    不归一化就会「同一条记录两次算出的哈希不同」。naive 时间按 UTC 算（SQLite 场景）。
    """
    if value is None:
        return ""
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")
    if isinstance(value, uuid.UUID):
        return str(value)
    return str(value)


def canonical_payload(**fields) -> str:
    """规范化后的待哈希文本（JSON，字段顺序固定，None → 空串）。"""
    data = [[name, _norm(fields.get(name))] for name in _HASH_FIELDS]
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def compute_row_hash(**fields) -> str:
    return hashlib.sha256(canonical_payload(**fields).encode("utf-8")).hexdigest()


def lock_head(db: Session) -> AuditChainHead:
    """取链头并加锁，把并发写审计串行化。

    PostgreSQL 用 `FOR UPDATE`；SQLite 只有单写者，事务本身就够了。
    链头行可能被 TRUNCATE 掉（测试夹具），所以用 INSERT ... ON CONFLICT DO NOTHING 兜底。
    """
    dialect = db.get_bind().dialect.name
    stmt = select(AuditChainHead).where(AuditChainHead.id == 1)
    if dialect == "postgresql":
        stmt = stmt.with_for_update()
    head = db.scalars(stmt).first()
    if head is None:
        db.execute(text(
            "INSERT INTO audit_chain_head (id, last_seq, last_hash) "
            "VALUES (1, 0, :genesis) ON CONFLICT (id) DO NOTHING"
        ), {"genesis": GENESIS_HASH})
        db.flush()
        stmt = select(AuditChainHead).where(AuditChainHead.id == 1)
        if dialect == "postgresql":
            stmt = stmt.with_for_update()
        head = db.scalars(stmt).first()
    if head is None:                      # 理论上不会发生；真发生了宁可炸掉也别写没有链的审计
        raise RuntimeError("拿不到审计链头（audit_chain_head），拒绝写入")
    return head


def append_row(db: Session, *, family_id, child_id, actor_user_id,
               action: str, target_type: str, target_id=None,
               basis: str | None = None, result: str = "success",
               client_ip: str | None = None, user_agent: str | None = None,
               created_at: datetime | None = None) -> AccessAuditLog:
    """写一条带链的审计。调用方负责 commit（和业务改动同一个事务）。

    `created_at` 一般不用传（取当前时间）；传了是给补录历史记录用 —— 它会被哈希覆盖，
    所以一旦写入就改不了（PG 上 UPDATE 被触发器禁止）。
    """
    head = lock_head(db)
    row_id = uuid.uuid4()
    # created_at 必须由 Python 定：哈希要覆盖它，不能用数据库的 now()
    created_at = created_at or datetime.now(timezone.utc)
    seq = head.last_seq + 1
    prev_hash = head.last_hash

    fields = dict(
        chain_version=CHAIN_VERSION, seq=seq, row_id=row_id,
        family_id=family_id, child_id=child_id, actor_user_id=actor_user_id,
        action=action, target_type=target_type, target_id=target_id,
        authorization_basis=basis, result=result,
        client_ip=client_ip, user_agent=user_agent,
        created_at=created_at, prev_hash=prev_hash,
    )
    row_hash = compute_row_hash(**fields)

    row = AccessAuditLog(
        id=row_id, seq=seq, family_id=family_id, child_id=child_id,
        actor_user_id=actor_user_id, action=action, target_type=target_type,
        target_id=target_id, authorization_basis=basis, result=result,
        client_ip=client_ip, user_agent=user_agent, created_at=created_at,
        chain_version=CHAIN_VERSION, prev_hash=prev_hash, row_hash=row_hash,
    )
    db.add(row)
    head.last_seq = seq
    head.last_hash = row_hash
    head.last_row_id = row_id
    return row


def verify_chain(db: Session) -> dict:
    """从保留锚点（或创世）开始，逐行重算哈希。

    返回 `{"ok": bool, ...}`：ok=False 时带 `broken_at_seq` 和人能看懂的 `reason`。
    """
    anchor = db.scalars(
        select(AuditRetentionAnchor)
        .order_by(AuditRetentionAnchor.purged_through_seq.desc())
        .limit(1)
    ).first()
    expected_prev = anchor.purged_through_hash if anchor else GENESIS_HASH
    start_seq = anchor.purged_through_seq if anchor else 0

    rows = db.scalars(select(AccessAuditLog).order_by(AccessAuditLog.seq.asc())).all()
    checked = 0
    for row in rows:
        if row.seq <= start_seq:
            return {"ok": False, "broken_at_seq": row.seq, "checked": checked,
                    "reason": f"seq {row.seq} 早于保留锚点 {start_seq}，本该被清理却还在（被重新插入？）"}
        if row.prev_hash != expected_prev:
            return {"ok": False, "broken_at_seq": row.seq, "checked": checked,
                    "reason": "prev_hash 与上一条对不上：中间有行被删、被改，或被插入了假记录"}
        if not row.row_hash:
            return {"ok": False, "broken_at_seq": row.seq, "checked": checked,
                    "reason": "这一行没有 row_hash（迁移之前写入的旧数据没回填？）"}
        recomputed = compute_row_hash(
            chain_version=row.chain_version, seq=row.seq, row_id=row.id,
            family_id=row.family_id, child_id=row.child_id, actor_user_id=row.actor_user_id,
            action=row.action, target_type=row.target_type, target_id=row.target_id,
            authorization_basis=row.authorization_basis, result=row.result,
            client_ip=row.client_ip, user_agent=row.user_agent,
            created_at=row.created_at, prev_hash=row.prev_hash,
        )
        if recomputed != row.row_hash:
            return {"ok": False, "broken_at_seq": row.seq, "checked": checked,
                    "reason": "row_hash 与内容不符：这一行的字段被改过"}
        expected_prev = row.row_hash
        checked += 1

    head = db.get(AuditChainHead, 1)
    if head is not None and rows and head.last_hash != expected_prev:
        return {"ok": False, "broken_at_seq": head.last_seq, "checked": checked,
                "reason": "链尾与链头记录对不上：最后几行被删，或链头被改"}

    return {"ok": True, "checked": checked, "head_hash": expected_prev,
            "anchor_seq": start_seq,
            "anchored": anchor is not None}


def purge_older_than(db: Session, *, days: int) -> dict:
    """保留策略：删掉 `days` 天之前的审计，只删**最老的连续前缀**，并留锚点。

    不删中间的行：链是串起来的，从中间挖一行，后面全部验不过。
    调用方负责 commit。
    """
    if days < 1:
        raise ValueError("保留天数至少是 1 天")

    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    old = db.scalars(
        select(AccessAuditLog)
        .where(AccessAuditLog.created_at < cutoff)
        .order_by(AccessAuditLog.seq.asc())
    ).all()
    if not old:
        return {"deleted": 0, "purged_through_seq": None, "anchor_id": None}

    last = old[-1]
    # 只删到 last.seq 为止：即使中间夹着更新的行（时钟回拨之类），也宁可多删一点，
    # 绝不从链中间挖洞。
    to_delete = db.scalar(
        select(func.count()).select_from(AccessAuditLog).where(AccessAuditLog.seq <= last.seq)
    ) or 0

    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        # 触发器只认这个开关：只有保留策略清理能删审计行
        db.execute(text("SET LOCAL companion.audit_maintenance = 'on'"))

    anchor = AuditRetentionAnchor(
        purged_through_seq=last.seq,
        purged_through_hash=last.row_hash,
        purged_through_created_at=last.created_at,
        rows_deleted=to_delete,
        retention_days=days,
    )
    db.add(anchor)
    db.flush()
    db.execute(delete(AccessAuditLog).where(AccessAuditLog.seq <= last.seq))

    # 删除必须真的发生。踩过的坑：只追加触发器一度在放行分支 `RETURN NULL`，
    # PostgreSQL 的 BEFORE ROW 触发器返回 NULL 会**静默取消**这一行的删除 —— 不报错、一行没删，
    # 锚点却已经写下去了，之后 verify_chain 会把「本该被清理却还在」误报成有人插了假记录。
    # 所以这里数一遍：该删的还在就炸掉，让调用方回滚（锚点也不能留）。
    remaining = db.scalar(
        select(func.count()).select_from(AccessAuditLog)
        .where(AccessAuditLog.seq <= last.seq)
    ) or 0
    if remaining:
        raise RuntimeError(
            f"保留策略清理失败：seq <= {last.seq} 应删 {to_delete} 行，实际还剩 {remaining} 行"
            "（触发器/规则/权限某一层让删除静默失效），已中止，请回滚后排查"
        )
    return {"deleted": to_delete, "purged_through_seq": last.seq, "anchor_id": anchor.id}
