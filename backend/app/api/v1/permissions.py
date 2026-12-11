"""孩子级授权接口：谁能看这个孩子说过什么。"""
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session, aliased

from app.api.deps import get_current_user, get_family_context
from app.core.database import get_db
from app.models.child import ChildProfile
from app.models.child_permission import PERMISSIONS, ChildPermissionGrant
from app.models.family import FamilyMember
from app.models.user import User
from app.services import access_service

router = APIRouter(tags=["孩子授权"])

PERMISSION_LABELS = {
    "manage_profile": "管理档案",
    "manage_permissions": "管理授权",
    "create_chat": "开新对话",
    "send_message": "发消息",
    "read_chat": "看聊天记录",
    "review_memory": "审核记忆",
}


class GrantRequest(BaseModel):
    user_id: str
    permission: str = Field(..., description="六项之一")
    granted: bool = True
    # v2.0 规则 C：给自己授予 read_chat / review_memory 必须显式确认并写明理由
    confirm_self_grant: bool = Field(
        default=False, description="给自己授予敏感权限时，必须显式传 true")
    reason: str | None = Field(default=None, description="给自己授予敏感权限时必填的理由")


# 敏感权限：能看到孩子的隐私内容，自我授予要留痕
SENSITIVE_PERMISSIONS = {"read_chat", "review_memory"}


def _require_admin(db: Session, family_id, child_id, user) -> None:
    """只有对该孩子有 manage_permissions 的人，才能改别人的授权。

    v2.0：授权管理与档案管理拆开——能改档案不代表能发权。
    """
    if not access_service.has_permission(
        db, family_id=family_id, child_id=child_id, user_id=user.id, permission="manage_permissions"
    ):
        raise HTTPException(status_code=403, detail="没有权限管理这个孩子的授权")


@router.get("/children/{child_id}/permissions", summary="这个孩子，谁能做什么")
def list_permissions(child_id: uuid.UUID,
                     context: tuple = Depends(get_family_context),
                     user=Depends(get_current_user),
                     db: Session = Depends(get_db)):
    family_id, _role = context
    child = db.get(ChildProfile, child_id)
    if child is None or str(child.family_id) != str(family_id):
        raise HTTPException(status_code=404, detail="找不到这个孩子")
    _require_admin(db, family_id, child.id, user)

    # 家庭成员（谁可以被授权）——已退出的不算
    members = db.execute(
        select(User.id, User.display_name, User.email, FamilyMember.role)
        .join(FamilyMember, FamilyMember.user_id == User.id)
        .where(FamilyMember.family_id == family_id, FamilyMember.left_at.is_(None))
        .order_by(User.display_name)
    ).all()

    grants = access_service.list_grants(db, family_id=family_id, child_id=child.id)
    # 授权挂在成员关系上，展示时映射回「人」
    member_rows = db.execute(
        select(FamilyMember.id, FamilyMember.user_id).where(
            FamilyMember.family_id == family_id, FamilyMember.left_at.is_(None))
    ).all()
    member_to_user = {m.id: m.user_id for m in member_rows}
    by_user: dict[str, list[str]] = {}
    for g in grants:
        owner = member_to_user.get(g.family_member_id)
        if owner is not None:
            by_user.setdefault(str(owner), []).append(g.permission)

    return {
        "child_id": str(child.id),
        "child_name": child.display_name,
        "permissions": [{"key": p, "label": PERMISSION_LABELS[p]} for p in PERMISSIONS],
        "members": [
            {
                "user_id": str(m.id),
                "display_name": m.display_name,
                "email": m.email,
                "role": m.role,
                "permissions": sorted(by_user.get(str(m.id), [])),
            }
            for m in members
        ],
    }


@router.get("/children/{child_id}/sensitive-permissions",
            summary="谁有权看这个孩子的聊天 / 审记忆（孩子本人和家长都能看）")
def sensitive_permissions(child_id: uuid.UUID,
                          context: tuple = Depends(get_family_context),
                          user=Depends(get_current_user),
                          db: Session = Depends(get_db)):
    """规则 D：敏感授权必须可被孩子看见。

    - 孩子本人：能看「谁有我的 read_chat / review_memory」，含批准人与时间、理由；
    - 有 review_memory 的家长也能看（监督授权本身就是审核工作的一部分）；
    - **只返回当前有效授权（scope=current），不含历史记录**；历史授权记录后续提供。
    """
    family_id, role = context
    grantor = aliased(User)
    child = db.get(ChildProfile, child_id)
    if child is None or str(child.family_id) != str(family_id):
        raise HTTPException(status_code=404, detail="找不到这个孩子")

    is_child_self = role == "child" and child.user_id == user.id
    if not is_child_self and not access_service.has_permission(
            db, family_id=family_id, child_id=child.id,
            user_id=user.id, permission="review_memory"):
        raise HTTPException(status_code=403, detail="没有权限看这个孩子的敏感授权明细")

    rows = db.execute(
        select(ChildPermissionGrant, User.display_name, FamilyMember.role,
               FamilyMember.user_id, grantor.display_name)
        .join(FamilyMember, FamilyMember.id == ChildPermissionGrant.family_member_id)
        .join(User, User.id == FamilyMember.user_id)
        .outerjoin(grantor, grantor.id == ChildPermissionGrant.granted_by)
        .where(ChildPermissionGrant.child_id == child.id,
               ChildPermissionGrant.permission.in_(SENSITIVE_PERMISSIONS),
               ChildPermissionGrant.revoked_at.is_(None),
               FamilyMember.left_at.is_(None))
        .order_by(ChildPermissionGrant.permission)
    ).all()
    return {
        "child_id": str(child.id),
        "child_name": child.display_name,
        "scope": "current",   # 只返回当前有效授权，不含历史
        "items": [
            {
                "permission": g.permission,
                "label": PERMISSION_LABELS[g.permission],
                "user_id": str(user_id),
                "display_name": name,
                "role": m_role,
                "granted_at": g.granted_at.isoformat() if g.granted_at else None,
                "granted_by_user_id": str(g.granted_by) if g.granted_by else None,
                "granted_by_display_name": grantor_name,
                "reason": g.grant_reason,
                "basis": g.authorization_basis,
                "active": True,
            }
            for g, name, m_role, user_id, grantor_name in rows
        ],
    }


@router.get("/children/{child_id}/access-audit", summary="这个孩子的敏感数据访问记录（谁读过）")
def access_audit(child_id: uuid.UUID,
                 context: tuple = Depends(get_family_context),
                 user=Depends(get_current_user),
                 db: Session = Depends(get_db)):
    """只返回「谁、什么时候、什么操作、结果、依据、从哪台设备」，**不返回聊天/记忆内容**。

    - 孩子本人：能看自己的数据被谁读过；
    - 有 `review_memory` 的家长：能监督读取行为。

    `client_ip` / `user_agent` 是设备信息：全家共用一个后台密码时，审计靠它「不分人、但分设备」。
    注意 IP 取自 `X-Forwarded-For` 第一跳，客户端可以伪造 —— 它是可追溯性证据，不是身份认证。
    """
    from app.models.access_audit import AccessAuditLog
    from app.services import audit_service

    family_id, role = context
    child = db.get(ChildProfile, child_id)
    if child is None or child.family_id != family_id:
        raise HTTPException(status_code=404, detail="找不到这个孩子")

    is_child_self = role == "child" and child.user_id == user.id
    if not is_child_self and not access_service.has_permission(
            db, family_id=family_id, child_id=child.id,
            user_id=user.id, permission="review_memory"):
        raise HTTPException(status_code=403, detail="没有权限看这个孩子的访问记录")

    rows = db.scalars(
        select(AccessAuditLog)
        .where(AccessAuditLog.child_id == child.id)
        .order_by(AccessAuditLog.created_at.desc())
        .limit(100)
    ).all()
    actor_ids = {r.actor_user_id for r in rows if r.actor_user_id}
    actors = {}
    if actor_ids:
        actors = {u.id: u.display_name for u in db.scalars(
            select(User).where(User.id.in_(actor_ids))).all()}
    return {
        "child_id": str(child.id),
        "child_name": child.display_name,
        "items": [
            {
                "action": r.action,
                "target_type": r.target_type,
                "target_id": str(r.target_id) if r.target_id else None,
                "actor_display_name": actors.get(r.actor_user_id, "（已删除账号）"),
                "authorization_basis": r.authorization_basis,
                "result": r.result,
                "client_ip": r.client_ip,
                "user_agent": r.user_agent,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ],
    }


@router.post("/children/{child_id}/permissions", summary="授予或撤销一项权限")
def change_permission(child_id: uuid.UUID,
                      payload: GrantRequest,
                      context: tuple = Depends(get_family_context),
                      user=Depends(get_current_user),
                      db: Session = Depends(get_db)):
    family_id, _role = context
    if payload.permission not in PERMISSIONS:
        raise HTTPException(status_code=400, detail="没有这种权限")
    child = db.get(ChildProfile, child_id)
    if child is None or str(child.family_id) != str(family_id):
        raise HTTPException(status_code=404, detail="找不到这个孩子")
    # 先锁孩子行，再复查操作者权限：避免「检查通过 → 被撤权 → 操作仍完成」
    access_service._lock_child(db, family_id=family_id, child_id=child.id)
    _require_admin(db, family_id, child.id, user)

    try:
        target_id = uuid.UUID(payload.user_id)
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=400, detail="user_id 不是合法的用户 ID")
    target = db.scalar(
        select(FamilyMember).where(
            FamilyMember.family_id == family_id,
            FamilyMember.user_id == target_id,
            FamilyMember.left_at.is_(None),
        )
    )
    if target is None:
        raise HTTPException(status_code=404, detail="这个人不在本家庭")

    # 孩子永远不能持有管理/审核权（防止孩子给自己发权或自己批准记忆）
    if target.role == "child" and payload.granted and payload.permission in (
            "manage_profile", "manage_permissions", "review_memory"):
        raise HTTPException(status_code=400, detail="孩子账号不能持有管理或审核权限")

    # 防死锁：最后一个能管理授权的人不能被撤（否则没人能再发权）
    if not payload.granted and payload.permission == "manage_permissions":
        holders = access_service.active_permission_holders(
            db, family_id=family_id, child_id=child.id, permission="manage_permissions")
        if len(holders) <= 1 and target_id in holders:
            raise HTTPException(
                status_code=409,
                detail="这是最后一个能管理授权的人，请先把 manage_permissions 授予别人，再撤销自己",
            )

    if payload.granted:
        # 规则 C（2026-12-06 拍板）：管理员可以给自己授予敏感权限，但要显式确认 + 写明理由，
        # 事件里记 authorization_basis='self_grant'，孩子端能看到这条授权。
        if target_id == user.id and payload.permission in SENSITIVE_PERMISSIONS:
            if not payload.confirm_self_grant:
                raise HTTPException(
                    status_code=400,
                    detail="给自己授予 read_chat / review_memory 需要显式确认"
                           "（confirm_self_grant=true），并写明理由",
                )
            reason = (payload.reason or "").strip()
            if len(reason) < 5:
                raise HTTPException(status_code=400, detail="给自己授予敏感权限必须写明理由（至少 5 个字）")
            access_service.grant(db, family_id=family_id, child_id=child.id, user_id=target_id,
                                 permission=payload.permission, actor_id=user.id,
                                 basis="self_grant", reason=reason)
        else:
            access_service.grant(db, family_id=family_id, child_id=child.id, user_id=target_id,
                                 permission=payload.permission, actor_id=user.id,
                                 basis="manual", reason=payload.reason or f"由 {user.display_name} 授予")
    else:
        access_service.revoke(db, family_id=family_id, child_id=child.id, user_id=target_id,
                              permission=payload.permission, actor_id=user.id,
                              reason=f"由 {user.display_name} 撤销")
    db.commit()

    return {
        "user_id": str(target_id),
        "permission": payload.permission,
        "granted": payload.granted,
        "permissions": sorted(access_service.permissions_of(
            db, family_id=family_id, child_id=child.id, user_id=target_id)),
    }

