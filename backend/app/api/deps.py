import uuid
import jwt
from fastapi import Depends, Header, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.core.security import decode_access_token
from app.models.user import User
from app.models.family import FamilyMember

# HTTPBearer 而不是 OAuth2PasswordBearer：Swagger 的 Authorize 会直接给一个 token 输入框，
# 与 JSON 体的 /auth/login 一致，不会去发 form-encoded 请求。
bearer_scheme = HTTPBearer(auto_error=False)

# 允许创建孩子档案的角色
CHILD_WRITE_ROLES = ("parent", "guardian")


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired access token",
        headers={"WWW-Authenticate": "Bearer"},
    )


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise _unauthorized()
    try:
        payload = decode_access_token(credentials.credentials)
        user_id = uuid.UUID(payload["sub"])
    except (jwt.InvalidTokenError, ValueError, KeyError):
        raise _unauthorized()
    user = db.get(User, user_id)
    if user is None or not user.is_active:
        raise _unauthorized()
    # 会话版本：重置密码/停用/恢复时递增，旧 Token 立即失效（v1.8）
    ver = payload.get("ver")
    if not isinstance(ver, int) or isinstance(ver, bool) or ver < 1:
        raise _unauthorized()
    if ver != user.token_version:
        raise _unauthorized()
    return user


def resolve_family(
    user: User, db: Session, requested_family_id: uuid.UUID | None = None
) -> tuple[uuid.UUID, str]:
    """确定这次请求作用于哪个家庭，返回 (family_id, role)。

    - 显式传了 family_id：必须是本人的家庭，否则 403。
    - 没传：恰好一个家庭就用它；属于多个家庭时必须显式指定，避免"默认取最早那个"这种隐式越权。
    - v2.0：已退出（left_at 非空）的成员关系不算数。
    """
    query = db.query(FamilyMember).filter(
        FamilyMember.user_id == user.id, FamilyMember.left_at.is_(None))

    if requested_family_id is not None:
        membership = query.filter(FamilyMember.family_id == requested_family_id).first()
        if membership is None:
            raise HTTPException(status_code=403, detail="No membership in that family")
        return membership.family_id, membership.role

    memberships = query.order_by(FamilyMember.created_at.asc()).all()
    if not memberships:
        raise HTTPException(status_code=403, detail="No family membership")
    if len(memberships) > 1:
        raise HTTPException(
            status_code=400,
            detail="You belong to multiple families; pass the X-Family-Id header to choose one",
        )
    return memberships[0].family_id, memberships[0].role


def get_family_context(
    x_family_id: uuid.UUID | None = Header(default=None, alias="X-Family-Id"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> tuple[uuid.UUID, str]:
    return resolve_family(user, db, x_family_id)


def get_current_family_id(
    context: tuple[uuid.UUID, str] = Depends(get_family_context),
) -> uuid.UUID:
    return context[0]
