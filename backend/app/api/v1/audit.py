"""审计链自检接口（迁移 0018 防篡改）。

只有家庭后台管理员能看：这是「审计有没有被改过」的体检，不是普通功能。
返回 `ok=false` 时带 `broken_at_seq` 和 `reason`，家长看得懂是哪里断了。
"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_family_context
from app.core.database import get_db
from app.models.family import Family
from app.models.user import User

router = APIRouter(prefix="/audit", tags=["审计"])


@router.get("/chain/verify", summary="审计链自检（有没有被改过）")
def verify_audit_chain(context: tuple = Depends(get_family_context),
                       user: User = Depends(get_current_user),
                       db: Session = Depends(get_db)):
    family_id, _role = context
    family = db.get(Family, family_id)
    if family is None:
        raise HTTPException(status_code=404, detail="找不到这个家庭")
    if family.console_owner_user_id != user.id:
        raise HTTPException(status_code=403, detail="只有家庭后台管理员能做审计链自检")

    from app.services import audit_chain

    report = audit_chain.verify_chain(db)
    report["retention_note"] = (
        "从保留策略锚点之后开始校验；锚点之前的行已按保留策略清理。"
        if report.get("anchored") else "从创世开始校验，库里的审计行一条都没清理过。"
    )
    return report
