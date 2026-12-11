"""家庭与成员：查看家庭、邀请、加入、退出。

v2.0 / 第十批审查修正：
- 邀请码只存 SHA-256 摘要，不存明文；
- 加入时对邀请码行加锁（`FOR UPDATE`），一次性消费原子化；
- 退出时按孩子行加锁，最后管理员保护在并发下也成立；
- 孩子账号不能自行退出家庭；
- 管理员退出时，撤销他发出的未使用邀请。
"""
import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import get_current_family_id, get_current_user, get_family_context
from app.core.database import get_db
from app.models.child import ChildProfile
from app.models.child_permission import ChildPermissionGrant
from app.models.family import Family, FamilyInvite, FamilyMember
from app.models.user import User
from app.services import access_service

router = APIRouter(prefix="/families", tags=["家庭"])


class InviteCreate(BaseModel):
    role: str = Field(default="guardian", description="guardian 或 collaborator")
    expires_hours: int = Field(default=72, ge=1, le=24 * 30, description="邀请码有效期（小时）")


class JoinRequest(BaseModel):
    code: str = Field(min_length=8, max_length=64, description="邀请码")


def _is_member_unique_conflict(exc: IntegrityError) -> bool:
    """只认「同一家庭同一用户只能有一段在职关系」这个约束，别把别的完整性问题也吞成 409。"""
    orig = getattr(exc, "orig", None)
    name = getattr(getattr(orig, "diag", None), "constraint_name", None)
    if name == "uq_family_user_active":
        return True
    # SQLite 没有 diag，只能看消息（测试里也会走到）
    msg = str(orig or exc)
    return "uq_family_user_active" in msg or (
        "UNIQUE constraint failed" in msg and "family_members" in msg)


def _hash_code(code: str) -> str:
    return hashlib.sha256(code.strip().encode("utf-8")).hexdigest()


def _require_family_admin(db: Session, family_id, user) -> uuid.UUID:
    """家庭管理员 = 对该家庭至少一个在位孩子有 manage_permissions。

    返回并锁住命中的孩子行（`FOR UPDATE`），锁内再复查一次，
    避免「检查通过 → 权限被撤 → 操作仍完成」的窗口。
    """
    child_id = db.scalar(
        select(ChildPermissionGrant.child_id)
        .join(ChildProfile, ChildProfile.id == ChildPermissionGrant.child_id)
        .join(FamilyMember, FamilyMember.id == ChildPermissionGrant.family_member_id)
        .where(ChildProfile.family_id == family_id,
               FamilyMember.user_id == user.id,
               FamilyMember.left_at.is_(None),
               ChildPermissionGrant.permission == "manage_permissions",
               ChildPermissionGrant.revoked_at.is_(None))
        .limit(1)
    )
    if child_id is None:
        raise HTTPException(status_code=403, detail="只有家庭管理员才能邀请或管理成员")

    access_service._lock_child(db, family_id=family_id, child_id=child_id)
    still = db.scalar(
        select(ChildPermissionGrant.id)
        .join(FamilyMember, FamilyMember.id == ChildPermissionGrant.family_member_id)
        .join(ChildProfile, ChildProfile.id == ChildPermissionGrant.child_id)
        .where(ChildPermissionGrant.family_id == family_id,
               ChildPermissionGrant.child_id == child_id,
               FamilyMember.user_id == user.id,
               FamilyMember.left_at.is_(None),
               ChildPermissionGrant.permission == "manage_permissions",
               ChildPermissionGrant.revoked_at.is_(None))
        .limit(1)
    )
    if still is None:
        raise HTTPException(status_code=403, detail="你刚刚失去了管理权限，操作已取消")
    return child_id


@router.get("/me", summary="查看当前家庭信息")
def my_family(family_id=Depends(get_current_family_id),
              user=Depends(get_current_user),
              db: Session = Depends(get_db)):
    """返回家庭名字、语言、时区，以及当前账号是不是家庭后台管理员。

    一个账号属于多个家庭时，要额外传请求头 `X-Family-Id` 指定看哪个，否则返回 400。

    `is_console_owner` 给前端用：单家庭部署下家长凭后台密码进来，授权页对他隐藏
    （六项权限已由后台默认全权，页面只剩噪音）。
    """
    family = db.get(Family, family_id)
    if family is None:
        raise HTTPException(status_code=404, detail="没找到这个家庭")
    return {"id": str(family.id), "name": family.name,
            "locale": family.locale, "timezone": family.timezone,
            "is_console_owner": bool(family.console_owner_user_id
                                     and family.console_owner_user_id == user.id)}


@router.post("/invites", summary="生成一次性邀请码（管理员）")
def create_invite(payload: InviteCreate,
                  context: tuple = Depends(get_family_context),
                  user=Depends(get_current_user),
                  db: Session = Depends(get_db)):
    family_id, _role = context
    if payload.role not in ("guardian", "collaborator"):
        raise HTTPException(status_code=400, detail="邀请角色只能是 guardian 或 collaborator")
    _require_family_admin(db, family_id, user)

    now = datetime.now(timezone.utc)
    code = secrets.token_urlsafe(12)          # 12 字节 = 96 bit 熵
    invite = FamilyInvite(
        family_id=family_id,
        code_hash=_hash_code(code),           # 只存摘要
        role=payload.role,
        created_by=user.id,
        expires_at=now + timedelta(hours=payload.expires_hours),
    )
    db.add(invite)
    db.commit()
    db.refresh(invite)
    return {
        "id": str(invite.id),
        "code": code,                         # 明文只在这里出现一次
        "role": invite.role,
        "family_id": str(invite.family_id),
        "expires_at": invite.expires_at.isoformat(),
    }


@router.post("/invites/{invite_id}/revoke", summary="撤销一个还没用掉的邀请码")
def revoke_invite(invite_id: uuid.UUID,
                  context: tuple = Depends(get_family_context),
                  user=Depends(get_current_user),
                  db: Session = Depends(get_db)):
    family_id, _role = context
    _require_family_admin(db, family_id, user)
    # 与 join_family 抢同一行：先锁，再看状态——谁先拿到锁谁赢
    invite = db.scalar(
        select(FamilyInvite).where(FamilyInvite.id == invite_id).with_for_update()
    )
    if invite is None or invite.family_id != family_id:
        raise HTTPException(status_code=404, detail="没找到这个邀请码")
    if invite.used_at is not None:
        raise HTTPException(status_code=409, detail="邀请码已经被使用，不能撤销")
    if invite.revoked_at is None:
        invite.revoked_at = datetime.now(timezone.utc)
        db.commit()
    return {"revoked": True}


@router.get("/members", summary="家庭成员列表（不依赖某个孩子的权限接口）")
def list_members(context: tuple = Depends(get_family_context),
                 db: Session = Depends(get_db)):
    """家庭层级的信息：谁在职、什么角色。孩子各自的权限另走 /children/{id}/permissions。"""
    family_id, _role = context
    rows = db.execute(
        select(FamilyMember, User.display_name, User.email)
        .join(User, User.id == FamilyMember.user_id)
        .where(FamilyMember.family_id == family_id, FamilyMember.left_at.is_(None))
        .order_by(FamilyMember.created_at.asc())
    ).all()
    return [
        {
            "member_id": str(m.id),
            "user_id": str(m.user_id),
            "display_name": name,
            "email": email,
            "role": m.role,
            "joined_at": m.created_at.isoformat() if m.created_at else None,
        }
        for m, name, email in rows
    ]


@router.get("/invites", summary="列出还没用掉的邀请码（管理员）")
def list_invites(context: tuple = Depends(get_family_context),
                 user=Depends(get_current_user),
                 db: Session = Depends(get_db)):
    family_id, _role = context
    _require_family_admin(db, family_id, user)
    now = datetime.now(timezone.utc)
    rows = db.scalars(
        select(FamilyInvite)
        .where(FamilyInvite.family_id == family_id,
               FamilyInvite.used_at.is_(None),
               FamilyInvite.revoked_at.is_(None),
               FamilyInvite.expires_at > now)
        .order_by(FamilyInvite.created_at.desc())
    ).all()
    return [
        {
            "id": str(i.id),
            "role": i.role,
            "created_at": i.created_at.isoformat() if i.created_at else None,
            "expires_at": i.expires_at.isoformat(),
        }
        for i in rows
    ]


@router.post("/join", summary="凭邀请码加入家庭")
def join_family(payload: JoinRequest,
                user=Depends(get_current_user),
                db: Session = Depends(get_db)):
    now = datetime.now(timezone.utc)
    # FOR UPDATE：并发请求会排队，只有第一个能把 used_at 写掉
    invite = db.scalar(
        select(FamilyInvite).where(
            FamilyInvite.code_hash == _hash_code(payload.code),
            FamilyInvite.used_at.is_(None),
            FamilyInvite.revoked_at.is_(None),
            FamilyInvite.expires_at > now,
        ).with_for_update()
    )
    if invite is None:
        raise HTTPException(status_code=404, detail="邀请码无效、已被使用或已过期")

    existing = access_service.active_member(
        db, family_id=invite.family_id, user_id=user.id)
    if existing is not None:
        raise HTTPException(status_code=409, detail="你已经是这个家庭的成员")

    member = FamilyMember(family_id=invite.family_id, user_id=user.id, role=invite.role)
    db.add(member)
    invite.used_at = now
    invite.used_by_user_id = user.id
    try:
        db.flush()
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if _is_member_unique_conflict(exc):
            # 同一用户拿两张不同邀请码并发加入：锁的是两张码，唯一索引最后兜底
            raise HTTPException(status_code=409, detail="你已经是这个家庭的成员")
        raise
    return {
        "family_id": str(invite.family_id),
        "role": invite.role,
        "member_id": str(member.id),
        # 关键提示：加入 ≠ 获得任何孩子的权限
        "note": "你已加入家庭，但还没有任何孩子的访问权限；需要家庭管理员授权后才能使用。",
    }


@router.post("/leave", summary="退出当前家庭（保留成员史，不删行）")
def leave_family(context: tuple = Depends(get_family_context),
                 user=Depends(get_current_user),
                 db: Session = Depends(get_db)):
    family_id, _role = context
    member = access_service.active_member(db, family_id=family_id, user_id=user.id)
    if member is None:
        raise HTTPException(status_code=400, detail="你不是这个家庭的成员")
    if member.role == "child":
        raise HTTPException(status_code=403, detail="孩子账号不能自行退出家庭，请联系家长")

    # 最后管理员保护：先锁住他管理的孩子行，再数持有人。
    # 两个管理员同时退出时，第二个会在锁上等待，拿到锁后重新数，发现自己已是唯一管理员 → 409。
    managed_children = sorted(set(db.scalars(
        select(ChildPermissionGrant.child_id).where(
            ChildPermissionGrant.family_member_id == member.id,
            ChildPermissionGrant.permission == "manage_permissions",
            ChildPermissionGrant.revoked_at.is_(None),
        )
    ).all()))
    for child_id in managed_children:
        db.execute(select(ChildProfile.id).where(ChildProfile.id == child_id).with_for_update())
    for child_id in managed_children:
        holders = access_service.active_permission_holders(
            db, family_id=family_id, child_id=child_id, permission="manage_permissions")
        if len(holders) <= 1 and user.id in holders:
            db.rollback()
            raise HTTPException(
                status_code=409,
                detail="你是唯一能管理授权的人，请先把 manage_permissions 授予别人，再退出",
            )

    # 撤销他发出的、还没用掉的邀请（防止失权后旧码仍有效）
    db.query(FamilyInvite).filter(
        FamilyInvite.family_id == family_id,
        FamilyInvite.created_by == user.id,
        FamilyInvite.used_at.is_(None),
        FamilyInvite.revoked_at.is_(None),
    ).update({"revoked_at": datetime.now(timezone.utc)}, synchronize_session=False)

    member.left_at = datetime.now(timezone.utc)
    db.commit()
    return {"left_at": member.left_at.isoformat()}


