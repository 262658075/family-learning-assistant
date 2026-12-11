"""孩子级授权：查、授、撤，以及建档时的初始化授权。

v2.0：授权主体是 **family_member_id**（不是 user_id）。
对外接口仍收 `user_id`（调用方与测试都习惯按人传），内部解析成「当前在职的那段成员关系」；
这样成员退出后授权自动失效，重新加入是新成员行，旧授权不会复活。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.child_permission import (
    PERMISSIONS,
    ChildPermissionEvent,
    ChildPermissionGrant,
)
from app.models.family import FamilyMember


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_uuid(value):
    """家庭/孩子/用户 id 可能从 JWT 里以字符串传来，统一转成 UUID。"""
    if value is None or isinstance(value, uuid.UUID):
        return value
    return uuid.UUID(str(value))


def active_member(db: Session, *, family_id, user_id) -> FamilyMember | None:
    """当前在职的成员关系；left_at 非空 = 已退出，视为不存在。"""
    family_id, user_id = _as_uuid(family_id), _as_uuid(user_id)
    return db.scalar(
        select(FamilyMember).where(
            FamilyMember.family_id == family_id,
            FamilyMember.user_id == user_id,
            FamilyMember.left_at.is_(None),
        )
    )


def permission_basis(db: Session, *, family_id, child_id, user_id, permission: str) -> str | None:
    """这次读取凭什么权限（grant / self_grant / manual / child_self）；没有则 None。

    审计用：记录读取依据，不只是记「通过了」。
    """
    family_id, child_id, user_id = _as_uuid(family_id), _as_uuid(child_id), _as_uuid(user_id)
    member = active_member(db, family_id=family_id, user_id=user_id)
    if member is None:
        return None
    row = db.scalar(
        select(ChildPermissionGrant.authorization_basis).where(
            ChildPermissionGrant.family_id == family_id,
            ChildPermissionGrant.child_id == child_id,
            ChildPermissionGrant.family_member_id == member.id,
            ChildPermissionGrant.permission == permission,
            ChildPermissionGrant.revoked_at.is_(None),
        )
    )
    return row


def has_permission(db: Session, *, family_id, child_id, user_id, permission: str) -> bool:
    """唯一判据：成员关系有效 ∧ 授权有效。"""
    family_id, child_id, user_id = _as_uuid(family_id), _as_uuid(child_id), _as_uuid(user_id)

    from app.models.child import ChildProfile

    # 成员有效
    member = active_member(db, family_id=family_id, user_id=user_id)
    if member is None:
        return False

    # 孩子有效（停用的孩子，任何权限都不生效，不依赖调用方记得查）
    child_ok = db.scalar(
        select(ChildProfile.id).where(
            ChildProfile.id == child_id,
            ChildProfile.family_id == family_id,
            ChildProfile.is_active.is_(True),
        )
    )
    if child_ok is None:
        return False
    row = db.scalar(
        select(ChildPermissionGrant.id).where(
            ChildPermissionGrant.family_id == family_id,
            ChildPermissionGrant.child_id == child_id,
            ChildPermissionGrant.family_member_id == member.id,
            ChildPermissionGrant.permission == permission,
            ChildPermissionGrant.revoked_at.is_(None),
        )
    )
    return row is not None


def _lock_child(db: Session, *, family_id, child_id) -> None:
    """统一锁顺序：所有「管理权限变更」先锁孩子行。

    退出 / 授权 / 撤销 / 停用都会走到这里，保证同一孩子上的管理权变更串行。
    PostgreSQL 上 `FOR UPDATE` 真正加锁；SQLite 单写者，会忽略该子句。
    """
    from app.models.child import ChildProfile

    db.execute(select(ChildProfile.id).where(
        ChildProfile.id == child_id,
        ChildProfile.family_id == family_id,
    ).with_for_update())


def grant(db: Session, *, family_id, child_id, user_id, permission: str,
          actor_id=None, basis: str = "creator", reason: str | None = None) -> ChildPermissionGrant:
    """授予一项权限（已存在有效授权则直接返回，不重复插）。

    这是**受信任的内部底层操作**：调用方（权限接口 / 建档流程）必须已经校验过
    操作者拥有 `manage_permissions`。Service 层自己保证：权限值合法、
    孩子账号不能持有管理/审核权、同一孩子的变更串行（孩子行锁）。
    """
    family_id, child_id, user_id = _as_uuid(family_id), _as_uuid(child_id), _as_uuid(user_id)
    actor_id = _as_uuid(actor_id)
    if permission not in PERMISSIONS:
        raise ValueError(f"未知权限：{permission}")
    _lock_child(db, family_id=family_id, child_id=child_id)
    member = active_member(db, family_id=family_id, user_id=user_id)
    if member is None:
        raise ValueError("这个人不在这个家庭里（或已退出），不能授权")
    if member.role == "child" and permission in (
            "manage_profile", "manage_permissions", "review_memory"):
        raise ValueError("孩子账号不能持有管理或审核权限")

    existing = db.scalar(
        select(ChildPermissionGrant).where(
            ChildPermissionGrant.family_id == family_id,
            ChildPermissionGrant.child_id == child_id,
            ChildPermissionGrant.family_member_id == member.id,
            ChildPermissionGrant.permission == permission,
            ChildPermissionGrant.revoked_at.is_(None),
        )
    )
    if existing is not None:
        return existing

    row = ChildPermissionGrant(
        family_id=family_id, child_id=child_id, family_member_id=member.id,
        permission=permission, granted_by=actor_id,
        authorization_basis=basis, grant_reason=reason,
    )
    db.add(row)
    db.flush()
    db.add(ChildPermissionEvent(
        family_id=family_id, child_id=child_id, grant_id=row.id,
        actor_user_id=actor_id, target_user_id=user_id, target_member_id=member.id,
        permission=permission, action="grant", reason=reason,
        authorization_basis=basis,
    ))
    return row


def grant_all(db: Session, *, family_id, child_id, user_id, actor_id=None,
              basis: str = "creator", reason: str | None = None) -> int:
    """一次给全部六项（迁移/测试用；建档流程已改为只给管理两项）。返回新授予的条数。"""
    added = 0
    for perm in PERMISSIONS:
        before = has_permission(db, family_id=family_id, child_id=child_id,
                                user_id=user_id, permission=perm)
        grant(db, family_id=family_id, child_id=child_id, user_id=user_id,
              permission=perm, actor_id=actor_id, basis=basis, reason=reason)
        added += 0 if before else 1
    return added


def revoke(db: Session, *, family_id, child_id, user_id, permission: str,
           actor_id=None, reason: str | None = None) -> bool:
    """撤销一项授权。返回是否真的撤销了（本来就没了返回 False）。

    这是**受信任的内部底层操作**：调用方（权限接口 / 建档流程）必须已经校验过
    操作者拥有 `manage_permissions`。Service 层自己只保证业务不变量：
    权限值合法、最后管理员不能被撤、同一孩子的变更串行（孩子行锁）。
    """
    family_id, child_id, user_id = _as_uuid(family_id), _as_uuid(child_id), _as_uuid(user_id)
    actor_id = _as_uuid(actor_id)
    if permission not in PERMISSIONS:
        raise ValueError(f"未知权限：{permission}")
    _lock_child(db, family_id=family_id, child_id=child_id)
    member = active_member(db, family_id=family_id, user_id=user_id)
    if member is None:
        return False
    rows = db.scalars(
        select(ChildPermissionGrant).where(
            ChildPermissionGrant.family_id == family_id,
            ChildPermissionGrant.child_id == child_id,
            ChildPermissionGrant.family_member_id == member.id,
            ChildPermissionGrant.permission == permission,
            ChildPermissionGrant.revoked_at.is_(None),
        )
    ).all()
    if not rows:
        return False
    # 最后管理员保护：撤销 manage_permissions 时，锁内重新数持有人（不依赖调用方检查）
    if permission == "manage_permissions":
        holders = active_permission_holders(
            db, family_id=family_id, child_id=child_id, permission="manage_permissions")
        if len(holders) <= 1 and user_id in holders:
            raise ValueError("这是孩子唯一的授权管理员，不能撤销；请先授予别人")
    for row in rows:
        row.revoked_at = _now()
        row.revoked_by = actor_id
        db.add(ChildPermissionEvent(
            family_id=family_id, child_id=child_id, grant_id=row.id,
            actor_user_id=actor_id, target_user_id=user_id, target_member_id=member.id,
            permission=permission, action="revoke", reason=reason,
        ))
    return True


def list_grants(db: Session, *, family_id, child_id) -> list[ChildPermissionGrant]:
    family_id, child_id = _as_uuid(family_id), _as_uuid(child_id)
    return list(db.scalars(
        select(ChildPermissionGrant).where(
            ChildPermissionGrant.family_id == family_id,
            ChildPermissionGrant.child_id == child_id,
            ChildPermissionGrant.revoked_at.is_(None),
        ).order_by(ChildPermissionGrant.permission)
    ).all())


def permissions_of(db: Session, *, family_id, child_id, user_id) -> set[str]:
    family_id, child_id, user_id = _as_uuid(family_id), _as_uuid(child_id), _as_uuid(user_id)
    member = active_member(db, family_id=family_id, user_id=user_id)
    if member is None:
        return set()
    rows = db.scalars(
        select(ChildPermissionGrant.permission).where(
            ChildPermissionGrant.family_id == family_id,
            ChildPermissionGrant.child_id == child_id,
            ChildPermissionGrant.family_member_id == member.id,
            ChildPermissionGrant.revoked_at.is_(None),
        )
    ).all()
    return set(rows)


def active_permission_holders(db: Session, *, family_id, child_id, permission: str) -> list[uuid.UUID]:
    """当前持有某项有效授权的 **user_id** 列表（防死锁用：最后一个管理员不能走）。

    注意：**不按孩子是否启用过滤**。孩子被停用只是暂停登录，不代表不需要管理员；
    否则「停用孩子」会让唯一管理员的保护失效（holder 数变 0）。
    """
    from app.models.child import ChildProfile

    family_id, child_id = _as_uuid(family_id), _as_uuid(child_id)
    rows = db.execute(
        select(FamilyMember.user_id)
        .join(ChildPermissionGrant,
              ChildPermissionGrant.family_member_id == FamilyMember.id)
        .join(ChildProfile, ChildProfile.id == ChildPermissionGrant.child_id)
        .where(
            ChildPermissionGrant.family_id == family_id,
            ChildPermissionGrant.child_id == child_id,
            ChildPermissionGrant.permission == permission,
            ChildPermissionGrant.revoked_at.is_(None),
            FamilyMember.left_at.is_(None),
        )
    ).all()
    return [r[0] for r in rows]
