import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import update
from sqlalchemy.orm import Session
from app.ai.stages import stage_for_grade
from app.ai.identity import (assistant_name_for, child_call_name, clean_name, speaking_as)
from app.api.deps import CHILD_WRITE_ROLES, get_current_user, get_family_context
from app.core.database import get_db
from app.core.password_policy import CHILD_PASSWORD_MIN
from app.core.security import hash_password
from app.models.child import ChildProfile
from app.models.family import Family, FamilyMember
from app.models.user import User
from app.schemas.child import ChildCreate, ChildResponse
from app.services import access_service

DEFAULT_CHILD_PASSWORD = "123456"


def _slugify_username(name: str) -> str:
    """把名字变成能当账号用的串：去空格、去特殊字符（中文保留）。"""
    keep = "".join(ch for ch in (name or "").strip() if ch.isalnum() or ch in "-_")
    return keep or "kid"


router = APIRouter(prefix="/children", tags=["孩子档案"])

# 建档人自动获得的管理权（v2.0：聊天三权与审核权不再自动给）
CREATOR_PERMISSIONS = ("manage_profile", "manage_permissions")
# 孩子账号对自己的默认权限（能聊、能看自己的会话；不能管档案、不能审核记忆）
CHILD_SELF_PERMISSIONS = ("create_chat", "send_message", "read_chat")


def _to_response(child: ChildProfile) -> ChildResponse:
    stage = stage_for_grade(child.grade)
    return ChildResponse(
        id=str(child.id),
        display_name=child.display_name,
        grade=child.grade,
        preferred_language=child.preferred_language,
        created_at=child.created_at,
        stage=stage.key,
        stage_label=f"{stage.label} · {stage.persona}",
    )


@router.post("", response_model=ChildResponse, status_code=status.HTTP_201_CREATED,
             summary="创建一个孩子档案（可选同时建孩子登录账号）")
def create_child(payload: ChildCreate,
                 context: tuple = Depends(get_family_context),
                 user=Depends(get_current_user),
                 db: Session = Depends(get_db)):
    """给当前家庭添加一个孩子。

    - 只有**家长**或**监护人**能建；协作者返回 403。
    - `grade` 会用来判定说话方式：小学1-2年级=陪伴型、3-6年级=启发型、初中=教练型、高中=研究伙伴型。
    - **v2.0**：建档人自动获得 `manage_profile` + `manage_permissions`；
      聊天三权（create_chat/send_message/read_chat）与 `review_memory` **不再自动给**，
      需要在授权页显式勾选——这是「建档 ≠ 能读孩子全部私聊」的产品原则。
    - 填 `child_email` + `child_password` 会同时创建孩子登录账号，
      孩子对自己的记录默认有聊天三权。
    """
    family_id, role = context
    if role not in CHILD_WRITE_ROLES:
        raise HTTPException(status_code=403, detail="只有家长或监护人可以创建孩子档案")

    has_email = bool(payload.child_email)
    has_password = bool(payload.child_password)
    if has_email != has_password:
        raise HTTPException(status_code=400, detail="孩子的邮箱和初始密码要一起填，或者都不填")

    # 没填邮箱密码时也默认开孩子账号：用名字当账号，初始密码 123456（孩子可以自己改）
    child_email = None
    child_password = None
    if has_email:
        child_email = payload.child_email.strip().lower()
        child_password = payload.child_password
    else:
        base = _slugify_username(payload.display_name)
        candidate = f"{base}@kid.local"
        # 同家庭内撞名：直接让家长换名字，不要悄悄加数字变成「小明4」（12-07 拍板）
        taken = db.query(User).filter(User.email == candidate).first()
        if taken is not None:
            same_family = db.query(FamilyMember).filter(
                FamilyMember.family_id == family_id,
                FamilyMember.user_id == taken.id,
                FamilyMember.left_at.is_(None),
            ).first()
            if same_family is not None:
                raise HTTPException(
                    status_code=409,
                    detail="这个名字在家里已经有一个孩子了，换个名字（孩子账号名要唯一）")
        n = 1
        while db.query(User).filter(User.email == candidate).first():
            # 别的家庭占用了同名账号（历史多家庭数据）：只能加序号避开唯一约束
            n += 1
            candidate = f"{base}{n}@kid.local"
        if len(candidate) > 254:
            raise HTTPException(status_code=400, detail="孩子名字太长了，先改短一点再建账号")
        child_email = candidate
        child_password = DEFAULT_CHILD_PASSWORD

    if child_email and db.query(User).filter(User.email == child_email).first():
        raise HTTPException(status_code=409, detail="这个账号已经存在了，换一个")

    child = ChildProfile(family_id=family_id, display_name=payload.display_name,
                         grade=payload.grade, preferred_language=payload.preferred_language)
    db.add(child)
    db.flush()

    # 记录建档人（成员关系 id）；应用层创建的来源是 verified，不是迁移推测
    creator = access_service.active_member(db, family_id=family_id, user_id=user.id)
    child.created_by_member_id = creator.id if creator else None
    child.created_by_source = "verified"

    if child_email:
        child_user = User(
            email=child_email,
            password_hash=hash_password(child_password),
            display_name=payload.display_name,
        )
        db.add(child_user)
        db.flush()
        db.add(FamilyMember(family_id=family_id, user_id=child_user.id, role="child"))
        db.flush()
        child.user_id = child_user.id
        for perm in CHILD_SELF_PERMISSIONS:
            access_service.grant(db, family_id=family_id, child_id=child.id,
                                 user_id=child_user.id, permission=perm,
                                 actor_id=user.id, basis="self",
                                 reason="孩子本人的账号：只能聊自己的会话")

    # 建档人只自动拿管理两项
    for perm in CREATOR_PERMISSIONS:
        access_service.grant(db, family_id=family_id, child_id=child.id,
                             user_id=user.id, permission=perm,
                             actor_id=user.id, basis="creator", reason="创建档案")

    # 家庭后台（单家庭部署）：后台管理员自动拿全权，家长不用再点授权页
    family = db.get(Family, family_id)
    if family is not None and family.console_owner_user_id:
        access_service.grant_all(db, family_id=family_id, child_id=child.id,
                                 user_id=family.console_owner_user_id,
                                 actor_id=user.id, basis="console",
                                 reason="家庭后台管理员默认全权")

    db.commit()
    db.refresh(child)
    resp = _to_response(child)
    if child_email:
        resp = resp.model_copy(update={
            "child_login": child_email,
            "child_initial_password": None if has_email else child_password,
        })
    return resp


@router.get("", response_model=list[ChildResponse], summary="列出本家庭的孩子")
def list_children(context: tuple = Depends(get_family_context),
                  user=Depends(get_current_user),
                  db: Session = Depends(get_db)):
    """只返回**当前家庭**里还启用着的孩子。别的家庭的孩子看不到。

    v2.0：孩子账号只能看到自己那一行，不能浏览全家孩子的档案。
    """
    family_id, role = context
    query = db.query(ChildProfile).filter(
        ChildProfile.family_id == family_id, ChildProfile.is_active.is_(True))
    if role == "child":
        # 孩子账号只能看到自己那一条；绑多了说明数据异常，不能静默选第一条
        rows = query.filter(ChildProfile.user_id == user.id).order_by(
            ChildProfile.created_at.asc()).all()
        if len(rows) > 1:
            raise HTTPException(
                status_code=409, detail="这个账号绑定了多个孩子档案，请联系家长处理")
        return [_to_response(c) for c in rows]
    rows = query.order_by(ChildProfile.created_at.asc()).all()
    return [_to_response(c) for c in rows]


class AccountStatus(BaseModel):
    active: bool = Field(description="true=恢复登录，false=暂停登录（不退出家庭）")


class AccountPassword(BaseModel):
    password: str = Field(min_length=CHILD_PASSWORD_MIN, max_length=128,
                          description=f"孩子的新密码，至少 {CHILD_PASSWORD_MIN} 位")


def _get_child_or_404(db: Session, family_id, child_id: uuid.UUID) -> ChildProfile:
    child = db.get(ChildProfile, child_id)
    if child is None or child.family_id != family_id:
        raise HTTPException(status_code=404, detail="没找到这个孩子")
    return child


@router.post("/{child_id}/account/status", summary="暂停或恢复孩子的登录（不退出家庭）")
def set_account_status(child_id: uuid.UUID,
                       payload: AccountStatus,
                       context: tuple = Depends(get_family_context),
                       user=Depends(get_current_user),
                       db: Session = Depends(get_db)):
    """v2.0：停用账号改的是 `users.is_active`，**不是**成员退出。

    - 孩子忘记密码、家长临时锁一下 → 停用；恢复后原家庭关系与授权都还在；
    - 旧 Token 会在下一次请求时被 `get_current_user` 拒绝（401）。
    """
    family_id, _role = context
    child = _get_child_or_404(db, family_id, child_id)
    # 先锁孩子行，再复查 manage_profile（避免检查后被撤权仍完成操作）
    access_service._lock_child(db, family_id=family_id, child_id=child.id)
    if not access_service.has_permission(
            db, family_id=family_id, child_id=child.id,
            user_id=user.id, permission="manage_profile"):
        raise HTTPException(status_code=403, detail="没有权限管理这个孩子的账号")
    if child.user_id is None:
        raise HTTPException(status_code=400, detail="这个孩子还没有登录账号")

    account = db.get(User, child.user_id)
    if account is None:
        raise HTTPException(status_code=404, detail="孩子账号不存在")
    account.is_active = payload.active
    # 原子自增（不是 ORM 读-改-写）：并发时两次递增不会丢一次
    db.execute(update(User).where(User.id == account.id)
               .values(token_version=User.token_version + 1))
    db.commit()
    return {"child_id": str(child.id), "active": payload.active}


@router.post("/{child_id}/account/password", summary="重置孩子的登录密码")
def reset_account_password(child_id: uuid.UUID,
                           payload: AccountPassword,
                           context: tuple = Depends(get_family_context),
                           user=Depends(get_current_user),
                           db: Session = Depends(get_db)):
    family_id, _role = context
    child = _get_child_or_404(db, family_id, child_id)
    # 先锁孩子行，再复查 manage_profile（避免检查后被撤权仍完成操作）
    access_service._lock_child(db, family_id=family_id, child_id=child.id)
    if not access_service.has_permission(
            db, family_id=family_id, child_id=child.id,
            user_id=user.id, permission="manage_profile"):
        raise HTTPException(status_code=403, detail="没有权限管理这个孩子的账号")
    if child.user_id is None:
        raise HTTPException(status_code=400, detail="这个孩子还没有登录账号")

    account = db.get(User, child.user_id)
    if account is None:
        raise HTTPException(status_code=404, detail="孩子账号不存在")
    account.password_hash = hash_password(payload.password)
    # 原子自增：重置密码后旧设备上的 Token 立即失效，并发多次重置也不丢递增
    db.execute(update(User).where(User.id == account.id)
               .values(token_version=User.token_version + 1))
    db.commit()
    return {"child_id": str(child.id), "password_reset": True}


# ---------------------------------------------------------------------------
# P0 身份档案（2026-12-09 第一批）
# ---------------------------------------------------------------------------

class IdentityPatch(BaseModel):
    """只改身份信息：助理叫什么、孩子想被怎么叫。不动别的东西。"""
    assistant_name: str | None = Field(default=None, max_length=20,
                                       description="助理在这个家里的名字（留空表示不改）")
    nickname: str | None = Field(default=None, max_length=20,
                                 description="孩子希望被怎么叫（空字符串表示清空）")


class IdentityResponse(BaseModel):
    child_id: str
    child_name: str
    nickname: str | None = None
    assistant_name: str
    speaking_as: str
    role: str


def _can_manage_identity(db: Session, *, family_id, child: ChildProfile, user: User,
                         role: str, write: bool) -> None:
    """身份信息的读写权限。

    - 写（改名）：家长/监护人，或者孩子**自己的**账号；
    - 读：以上两者 + 对这个孩子有 `send_message` 的协作者。
    """
    is_self = child.user_id is not None and child.user_id == user.id
    is_adult = role in CHILD_WRITE_ROLES
    if write:
        if is_self or is_adult:
            return
        raise HTTPException(status_code=403, detail="只有家长或孩子本人能改称呼")
    if is_self or is_adult:
        return
    if access_service.permission_basis(
            db, family_id=family_id, child_id=child.id,
            user_id=user.id, permission="send_message") is not None:
        return
    raise HTTPException(status_code=403, detail="没有权限查看这个孩子的称呼")


def _identity_response(db: Session, *, family_id, child: ChildProfile,
                       user: User, role: str) -> IdentityResponse:
    return IdentityResponse(
        child_id=str(child.id),
        child_name=child_call_name(child),
        nickname=getattr(child, "nickname", None),
        assistant_name=assistant_name_for(db, family_id),
        speaking_as=speaking_as(child, user, role),
        role=role,
    )


@router.get("/{child_id}/identity", response_model=IdentityResponse,
            summary="助手叫什么、孩子想被怎么叫（身份档案）")
def get_identity(child_id: uuid.UUID,
                 context: tuple = Depends(get_family_context),
                 user=Depends(get_current_user),
                 db: Session = Depends(get_db)):
    family_id, role = context
    child = _get_child_or_404(db, family_id, child_id)
    _can_manage_identity(db, family_id=family_id, child=child, user=user,
                         role=role, write=False)
    return _identity_response(db, family_id=family_id, child=child, user=user, role=role)


@router.patch("/{child_id}/identity", response_model=IdentityResponse,
              summary="改助理的名字 / 孩子的小名")
def patch_identity(child_id: uuid.UUID,
                   payload: IdentityPatch,
                   context: tuple = Depends(get_family_context),
                   user=Depends(get_current_user),
                   db: Session = Depends(get_db)):
    """只写身份信息：`families.assistant_name` 与 `child_profiles.nickname`。

    - 名字会压成一行、限 12 字（`identity.clean_name`），防止往提示词里塞段落；
    - 改完**下一轮对话立刻生效**——身份块是每轮重新拼的，不靠模型记；
    - 留空/省略 = 不改；`nickname` 传空字符串 = 清空，回到 display_name。
    """
    family_id, role = context
    child = _get_child_or_404(db, family_id, child_id)
    _can_manage_identity(db, family_id=family_id, child=child, user=user,
                         role=role, write=True)

    if payload.assistant_name is not None:
        name = clean_name(payload.assistant_name)
        if not name:
            raise HTTPException(status_code=422, detail="助理名字不能是空的")
        family = db.get(Family, family_id)
        family.assistant_name = name
    if payload.nickname is not None:
        child.nickname = clean_name(payload.nickname) or None
    db.commit()
    db.refresh(child)
    return _identity_response(db, family_id=family_id, child=child, user=user, role=role)
