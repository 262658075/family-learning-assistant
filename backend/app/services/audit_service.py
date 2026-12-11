"""敏感数据访问审计：记录「谁读了哪个孩子的什么」，不记录内容。

0018 起每一行都带哈希链（见 `audit_chain.py`）：写入走 `audit_chain.append_row`，
校验走 `audit_chain.verify_chain`。这里只保留「怎么写」的入口，不重复链的逻辑。
"""
from sqlalchemy.orm import Session

from app.core.request_context import current_device
from app.models.access_audit import AccessAuditLog


def log_access(db: Session, *, family_id, child_id, actor_user_id,
               action: str, target_type: str, target_id=None,
               basis: str | None = None, result: str = "success",
               client_ip: str | None = None, user_agent: str | None = None) -> None:
    """写一条访问审计。调用方负责 commit（和业务操作同一个事务）。

    `client_ip` / `user_agent` 不传时自动取当前请求的设备信息（中间件写进 ContextVar）。
    单家庭部署下全家共用一个后台密码，审计靠这两列做到「不分人、但分设备」。
    后台任务、脚本直调没有请求上下文，这两列就是 NULL —— 这是事实，不是缺陷。
    """
    if client_ip is None and user_agent is None:
        client_ip, user_agent = current_device()

    from app.services import audit_chain

    audit_chain.append_row(
        db, family_id=family_id, child_id=child_id, actor_user_id=actor_user_id,
        action=action, target_type=target_type, target_id=target_id,
        basis=basis, result=result,
        client_ip=client_ip, user_agent=user_agent,
    )


def list_access(db: Session, *, child_id, limit: int = 100) -> list[AccessAuditLog]:
    from sqlalchemy import select

    return list(db.scalars(
        select(AccessAuditLog)
        .where(AccessAuditLog.child_id == child_id)
        .order_by(AccessAuditLog.created_at.desc())
        .limit(limit)
    ).all())
