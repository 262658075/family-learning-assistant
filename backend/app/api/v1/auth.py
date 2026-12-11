import secrets
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.api.deps import get_current_user
from app.core import login_backoff
from app.core.config import settings
from app.core.database import get_db
from app.core.password_policy import min_length_for
from app.core.request_context import current_device
from app.core.security import create_access_token, hash_password, verify_password
from app.models.child import ChildProfile
from app.models.user import User
from app.models.family import Family, FamilyMember
from app.models.ai_settings import AiSettings
from app.services import access_service
from app.ai.base import AIError, ChatMessage
from app.ai.router import build_provider, reset_provider
from app.services import ai_settings_service
from app.services.ai_settings_service import AIConfig, AiSettingsError
from pydantic import BaseModel

from app.schemas.auth import (
    AISettingsResponse, AISettingsTestRequest, AISettingsTestResponse,
    AISettingsUpdateRequest,
    ConsoleFamilyChoice, ConsoleFamilyListResponse, ConsoleLoginRequest,
    ConsolePasswordChangeRequest, ConsoleSetupRequest, ConsoleStatusResponse,
    RegisterRequest, LoginRequest, TokenResponse, UserResponse,
)

class PasswordChangePayload(BaseModel):
    old_password: str
    new_password: str


def _login_client_ip() -> str | None:
    ip, _ua = current_device()
    return ip


def _guard_login_backoff() -> None:
    """失败退避：只拖慢、不锁定（12-07 拍板）。等的是调用方，不占我们的工作线程。"""
    wait = login_backoff.retry_after(_login_client_ip())
    if wait > 0:
        raise HTTPException(status_code=429,
                            detail=f"密码试错太多次，请等 {wait} 秒再试",
                            headers={"Retry-After": str(wait)})


router = APIRouter(prefix="/auth", tags=["认证"])

@router.post("/register", response_model=TokenResponse, status_code=201,
             summary="注册家长账号（同时自动创建一个家庭）")
def register(payload: RegisterRequest, db: Session = Depends(get_db)):
    """填邮箱、密码、昵称、家庭名就能注册。

    - 密码至少 12 位。
    - 注册成功会**同时创建家庭**，注册人自动成为这个家庭的家长（parent）。
    - 返回里带 `access_token`，后续接口都要用它。
    - 同一个邮箱重复注册返回 409。
    """
    email = str(payload.email).lower()
    if db.query(User).filter(User.email == email).first():
        raise HTTPException(status_code=409, detail="这个邮箱已经注册过了")
    try:
        user = User(email=email, password_hash=hash_password(payload.password),
                    display_name=payload.display_name)
        family = Family(name=payload.family_name)
        db.add_all([user, family])
        db.flush()
        db.add(FamilyMember(family_id=family.id, user_id=user.id, role="parent"))
        db.commit()
    except IntegrityError:
        # 并发下同邮箱同时注册：唯一约束兜住，转成 409 而不是 500
        db.rollback()
        raise HTTPException(status_code=409, detail="这个邮箱已经注册过了")
    return TokenResponse(access_token=create_access_token(str(user.id), user.token_version),
                         expires_in=settings.access_token_expire_minutes * 60)

@router.post("/login", response_model=TokenResponse, summary="登录，拿访问令牌")
def login(payload: LoginRequest, db: Session = Depends(get_db)):
    """用邮箱和密码换 `access_token`。

    邮箱不存在、密码不对、账号被停用，统一返回 401（不告诉对方具体是哪一种，避免被拿来试账号）。

    失败退避（12-07 拍板）：同一 IP 在 10 分钟内失败超过 5 次后，每次要多等几秒（429 + Retry-After），
    **只拖慢、不锁定** —— 家里老人输错密码不会被锁在门外。
    """
    _guard_login_backoff()
    raw = str(payload.email).strip().lower()
    user = db.query(User).filter(User.email == raw).first()
    if user is None and "@" not in raw:
        # 孩子端/家长端都可以只输名字；孩子账号形如「名字@kid.local」
        user = db.query(User).filter(User.email == f"{raw}@kid.local").first()
    if user is None or not user.is_active or not verify_password(payload.password, user.password_hash):
        login_backoff.record_failure(_login_client_ip())
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="邮箱或密码不对",
                            headers={"WWW-Authenticate": "Bearer"})
    login_backoff.record_success(_login_client_ip())
    return TokenResponse(access_token=create_access_token(str(user.id), user.token_version),
                         expires_in=settings.access_token_expire_minutes * 60)

@router.post("/change-password", summary="改自己的登录密码")
def change_password(payload: PasswordChangePayload,
                    user=Depends(get_current_user),
                    db: Session = Depends(get_db)):
    """孩子和家长都能改自己的密码。改完旧令牌全部失效，要重新登录。

    最小长度按账号类型走（12-07 拍板）：孩子 6 位、成年人 12 位。
    """
    if not verify_password(payload.old_password, user.password_hash):
        raise HTTPException(status_code=400, detail="原密码不对")
    min_len = min_length_for(db, user)
    if len(payload.new_password) < min_len:
        raise HTTPException(status_code=400, detail=f"新密码至少 {min_len} 位")
    if payload.new_password == payload.old_password:
        raise HTTPException(status_code=400, detail="新密码不能和原密码一样")
    user.password_hash = hash_password(payload.new_password)
    # 让所有旧令牌失效（token_version 机制）
    user.token_version = (user.token_version or 1) + 1
    db.commit()
    return {"status": "ok", "message": "密码已修改，请重新登录"}


@router.get("/me", response_model=UserResponse, summary="当前登录的是谁")
def me(user: User = Depends(get_current_user)):
    """把令牌对应的账号信息返回回来。用来确认令牌还有效。"""
    return UserResponse(id=str(user.id), email=user.email, display_name=user.display_name)


# ---------- 家庭后台（路由器式，12-07 拍板）----------
#
# 定位：本地单家庭部署，家长不进「注册 + 逐项授权」那套，只凭一个后台密码进管理后台。
# 做法是**只加前门**：密码哈希与 owner 账号记在 families 上，发的仍是现有 JWT，
# 所以 get_current_user / get_family_context / 权限 / 审计全部原样可用，邮箱登录也不受影响。
#
# 「全家一个密码」的代价（已接受）：审计里的操作人永远是同一个 owner。补救见后续的
# 审计设备信息（client_ip / user_agent）——不分人，但分设备。


def _console_families(db: Session) -> list[Family]:
    return db.query(Family).filter(Family.console_password_hash.is_not(None)).all()


def _console_family(db: Session) -> Family:
    """已设置后台密码的家庭。单家庭部署下最多一个；出现多个就报错，不猜。"""
    rows = _console_families(db)
    if not rows:
        raise HTTPException(status_code=404, detail="还没有设置后台密码，请先设置")
    if len(rows) > 1:
        raise HTTPException(status_code=409,
                            detail="检测到多个家庭都设了后台密码，无法自动判断（单家庭部署不应出现），请人工处理")
    return rows[0]


def _console_owner(db: Session, family: Family) -> User:
    owner = db.get(User, family.console_owner_user_id) if family.console_owner_user_id else None
    if owner is None or not owner.is_active:
        raise HTTPException(status_code=409, detail="后台绑定的管理员账号不可用，请重新设置后台密码")
    return owner


@router.get("/console/status", response_model=ConsoleStatusResponse,
            summary="后台密码是否已设置（免登录，前端用它决定显示设置框还是登录框）")
def console_status(db: Session = Depends(get_db)):
    return ConsoleStatusResponse(configured=len(_console_families(db)) > 0)


@router.get("/console/families", response_model=ConsoleFamilyListResponse,
            summary="设置后台密码时的候选家庭（仅在还没设置过时可用）")
def console_families(db: Session = Depends(get_db)):
    """库里存在多个家庭时，setup 不能再猜「绑哪个」—— 让装机器的人自己选。

    只在**还没设置过后台密码**时返回；设置过之后一律 409，避免把家庭名单长期暴露给
    局域网里任何能连上这台机器的人。
    """
    if _console_families(db):
        raise HTTPException(status_code=409, detail="后台密码已经设置过了，直接登录即可")

    families = db.query(Family).order_by(Family.created_at.asc()).all()
    out: list[ConsoleFamilyChoice] = []
    for fam in families:
        members = db.query(FamilyMember).filter(
            FamilyMember.family_id == fam.id, FamilyMember.left_at.is_(None)).all()
        parent = next((m for m in members if m.role == "parent"), None)
        parent_user = db.get(User, parent.user_id) if parent is not None else None
        children = db.query(ChildProfile).filter(ChildProfile.family_id == fam.id).count()
        out.append(ConsoleFamilyChoice(
            id=fam.id, name=fam.name,
            parent_name=parent_user.display_name if parent_user is not None else None,
            members=len(members), children=children, created_at=fam.created_at,
        ))
    return ConsoleFamilyListResponse(families=out)


@router.post("/console/setup", response_model=TokenResponse,
             summary="首次设置家庭后台密码（全家一个）")
def console_setup(payload: ConsoleSetupRequest, db: Session = Depends(get_db)):
    """只允许在「还没设置过」时调用。

    - 有家庭就绑到现有家庭（不会把你已有的孩子和数据孤立出去）；没有就建一个。
    - **库里有多个家庭时必须显式给 `family_id`**：装机时库里常会留着联调/评测数据，
      猜「哪个是真的」迟早绑错。候选名单见 `GET /auth/console/families`。
    - owner 优先用现有家长账号；没有就建一个后台管理员账号（`console-xxxx@console.local`）。
    - 设置时给 owner 对**现有所有孩子**补齐六项授权 —— 家长不用再点授权页。
    - 填了 `family_name` 就把绑定的那个家庭改成这个名字（新建时则是它的初始名字）。
    """
    if _console_families(db):
        raise HTTPException(status_code=409, detail="后台密码已经设置过了，直接登录即可")

    families = db.query(Family).order_by(Family.created_at.asc()).all()
    if payload.family_id is not None:
        family = next((f for f in families if f.id == payload.family_id), None)
        if family is None:
            raise HTTPException(status_code=404, detail="指定的那个家庭不存在（family_id 写错了？）")
    elif len(families) > 1:
        raise HTTPException(
            status_code=409,
            detail=f"检测到 {len(families)} 个家庭，无法自动判断后台该绑哪一个，"
                   "请在候选里选一个（GET /api/v1/auth/console/families）再传 family_id")
    else:
        family = families[0] if families else None

    if family is None:
        family = Family(name=(payload.family_name or "我的家"))
        db.add(family)
        db.flush()
    elif payload.family_name:
        family.name = payload.family_name        # 装机时顺手把「我家吗」改成「家长的家」

    member = (db.query(FamilyMember)
              .filter(FamilyMember.family_id == family.id,
                      FamilyMember.left_at.is_(None),
                      FamilyMember.role == "parent")
              .order_by(FamilyMember.created_at.asc())
              .first())
    owner = db.get(User, member.user_id) if member is not None else None
    if owner is None or not owner.is_active:
        owner = User(email=f"console-{uuid.uuid4().hex[:12]}@console.local",
                     password_hash=hash_password(secrets.token_urlsafe(24)),
                     display_name="家庭后台")
        db.add(owner)
        db.flush()
        db.add(FamilyMember(family_id=family.id, user_id=owner.id, role="parent"))
        db.flush()

    family.console_password_hash = hash_password(payload.password)
    family.console_owner_user_id = owner.id

    for child in db.query(ChildProfile).filter(ChildProfile.family_id == family.id).all():
        access_service.grant_all(db, family_id=family.id, child_id=child.id,
                                 user_id=owner.id, actor_id=owner.id,
                                 basis="console", reason="家庭后台管理员默认全权")

    db.commit()
    return TokenResponse(access_token=create_access_token(str(owner.id), owner.token_version),
                         expires_in=settings.access_token_expire_minutes * 60)


@router.post("/console/login", response_model=TokenResponse, summary="凭家庭后台密码进管理后台")
def console_login(payload: ConsoleLoginRequest, db: Session = Depends(get_db)):
    """密码不对统一 401；失败退避同 /auth/login：只拖慢、不锁定。"""
    _guard_login_backoff()
    family = _console_family(db)
    if not verify_password(payload.password, family.console_password_hash):
        login_backoff.record_failure(_login_client_ip())
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="后台密码不对",
                            headers={"WWW-Authenticate": "Bearer"})
    login_backoff.record_success(_login_client_ip())
    owner = _console_owner(db, family)
    return TokenResponse(access_token=create_access_token(str(owner.id), owner.token_version),
                         expires_in=settings.access_token_expire_minutes * 60)


@router.post("/console/change-password", summary="改家庭后台密码（改完所有后台会话失效）")
def console_change_password(payload: ConsolePasswordChangeRequest,
                            user: User = Depends(get_current_user),
                            db: Session = Depends(get_db)):
    family = _console_family(db)
    if family.console_owner_user_id != user.id:
        raise HTTPException(status_code=403, detail="只有后台管理员能改后台密码")
    if not verify_password(payload.old_password, family.console_password_hash):
        raise HTTPException(status_code=400, detail="现在的后台密码不对")
    if payload.new_password == payload.old_password:
        raise HTTPException(status_code=400, detail="新密码不能和原来一样")

    family.console_password_hash = hash_password(payload.new_password)
    # 旧的后台令牌全部失效（token_version 机制）
    user.token_version = (user.token_version or 1) + 1
    db.commit()
    return {"status": "ok", "message": "后台密码已修改，请重新登录"}


# ---------- 模型与密钥（batch 40）----------

def _require_console_owner(db: Session, user: User) -> Family:
    """只有后台管理员能看/改模型配置。"""
    family = _console_family(db)
    if family.console_owner_user_id != user.id:
        raise HTTPException(status_code=403, detail="只有后台管理员能改模型与密钥")
    return family


def _check_base_url(value: str | None) -> str | None:
    if value is None:
        return None
    v = value.strip()
    if not v:
        return None
    if not v.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="接口地址要以 http:// 或 https:// 开头")
    if any(ch.isspace() for ch in v):
        raise HTTPException(status_code=400, detail="接口地址里不能有空格")
    return v


def _ai_settings_response(db: Session, cfg: AIConfig) -> AISettingsResponse:
    row = db.get(AiSettings, 1)
    return AISettingsResponse(
        provider=cfg.provider, base_url=cfg.base_url, model=cfg.model,
        has_key=bool(cfg.api_key),
        key_masked=ai_settings_service.mask_key(cfg.api_key),
        source=cfg.source,
        updated_at=(row.updated_at if row is not None else None),
        suggested_models=list(ai_settings_service.SUGGESTED_MODELS),
    )


@router.get("/console/ai-settings", response_model=AISettingsResponse,
            summary="查看当前模型与密钥（密钥只回掩码）")
def console_ai_settings_get(user: User = Depends(get_current_user),
                            db: Session = Depends(get_db)):
    _require_console_owner(db, user)
    try:
        cfg = ai_settings_service.refresh_cache(db)
    except AiSettingsError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return _ai_settings_response(db, cfg)


@router.put("/console/ai-settings", response_model=AISettingsResponse,
            summary="改模型与密钥（改完立即生效，不用重启）")
def console_ai_settings_put(payload: AISettingsUpdateRequest,
                            user: User = Depends(get_current_user),
                            db: Session = Depends(get_db)):
    _require_console_owner(db, user)
    model = payload.model.strip()
    if not model:
        raise HTTPException(status_code=400, detail="模型名不能为空")
    base_url = _check_base_url(payload.base_url)
    api_key = (payload.api_key or "").strip() or None
    try:
        cfg, _changed = ai_settings_service.save(
            db, model=model, base_url=base_url, api_key=api_key, actor_id=user.id,
            provider=payload.provider)
    except AiSettingsError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    # 进程内缓存已刷新；这里再显式清一次 provider 缓存，双保险
    reset_provider()
    return _ai_settings_response(db, cfg)


@router.post("/console/ai-settings/test", response_model=AISettingsTestResponse,
             summary="用「表单里填的」或「已保存的」配置连一次模型")
async def console_ai_settings_test(payload: AISettingsTestRequest,
                                   user: User = Depends(get_current_user),
                                   db: Session = Depends(get_db)):
    _require_console_owner(db, user)
    try:
        stored = ai_settings_service.refresh_cache(db)
    except AiSettingsError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    cfg = AIConfig(
        provider=stored.provider,
        api_key=(payload.api_key or "").strip() or stored.api_key,
        base_url=_check_base_url(payload.base_url) or stored.base_url,
        model=(payload.model or "").strip() or stored.model,
        source=stored.source,
    )
    try:
        provider = build_provider(cfg)
        result = await provider.chat(
            [ChatMessage(role="user", content="请只回复一个字：好")],
            temperature=0.1, max_tokens=16,
        )
    except AIError as exc:
        ai_settings_service.record_test(db, actor_id=user.id, ok=False,
                                        detail=f"{exc.kind}: {exc}")
        return AISettingsTestResponse(ok=False, message=str(exc), kind=exc.kind)
    except Exception as exc:                      # 不让「测试连接」自己 500
        ai_settings_service.record_test(db, actor_id=user.id, ok=False,
                                        detail=f"unknown: {exc.__class__.__name__}")
        return AISettingsTestResponse(ok=False, message=f"连不上：{exc.__class__.__name__}",
                                      kind="unknown")

    ai_settings_service.record_test(db, actor_id=user.id, ok=True,
                                    detail=f"model={result.model}")
    return AISettingsTestResponse(ok=True, message="连上了", model=result.model)
