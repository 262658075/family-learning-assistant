"""AI trace 读取（T1-3）。

只有持有 `review_memory` 的家长/监护人（或管理员）能看；孩子侧没有接口。
每次读取写审计。trace 只在测试/排障环境开启，生产默认关闭。
"""
import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_family_context
from app.core.database import get_db
from app.models.trace import AiTrace
from app.services import access_service, audit_service

router = APIRouter(prefix="/ai-traces", tags=["AI trace"])


@router.get("/{trace_id}", summary="看一次 AI 调用的 prompt / 原始响应 trace")
def get_trace(
    trace_id: uuid.UUID,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    family_id, role = context
    row = db.get(AiTrace, trace_id)
    if row is None or row.family_id != family_id:
        raise HTTPException(status_code=404, detail="没找到这条 trace")
    if role not in ("parent", "guardian") or not access_service.has_permission(
            db, family_id=family_id, child_id=row.child_id,
            user_id=user.id, permission="review_memory"):
        raise HTTPException(status_code=403, detail="没有审核权限，不能看 trace")

    audit_service.log_access(
        db, family_id=family_id, child_id=row.child_id, actor_user_id=user.id,
        action="read_ai_trace", target_type="ai_trace", target_id=row.trace_id,
        result="success")
    db.commit()

    return {
        "trace_id": str(row.trace_id),
        "family_id": str(row.family_id),
        "child_id": str(row.child_id),
        "conversation_id": str(row.conversation_id) if row.conversation_id else None,
        "user_message_id": str(row.user_message_id) if row.user_message_id else None,
        "assistant_message_id": str(row.assistant_message_id) if row.assistant_message_id else None,
        "source": row.source,
        "provider": row.provider,
        "model": row.model,
        "params": row.params,
        "system_prompt": row.system_prompt,
        "history": row.history,
        "blocks": row.blocks,
        "decision": row.decision,
        "raw_content": row.raw_content,
        "clean_content": row.clean_content,
        "finish_reason": row.finish_reason,
        "usage": row.usage,
        "validation": row.validation,
        "thinking": row.thinking,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
    }
