"""记忆接口。

四段链路里的「提案」和「审核」两端口子都在这里；
模型永远只能走 /propose，写库和状态由服务层决定。
"""
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.ai.router import get_provider
from app.api.deps import CHILD_WRITE_ROLES, get_current_user, get_family_context
from app.core.database import get_db
from app.models.child import ChildProfile
from app.models.conversation import Message
from app.models.exam import AssessmentAttempt
from app.models.memory import MemoryEvent
from app.models.user import User
from app.schemas.memory import ExtractResult, MemoryProposalResponse, MemoryResponse, ReviewRequest
from app.services import access_service, memory_service

class CorrectRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=120, description="正确的说法")


router = APIRouter(tags=["记忆"])


def _get_child(db: Session, family_id: uuid.UUID, child_id: uuid.UUID) -> ChildProfile:
    child = db.get(ChildProfile, child_id)
    if child is None or child.family_id != family_id or not child.is_active:
        raise HTTPException(status_code=404, detail="没找到这个孩子")
    return child


def _to_response(db: Session, event: MemoryEvent) -> MemoryResponse:
    message = db.get(Message, event.source_message_id) if event.source_message_id else None
    attempt = (db.get(AssessmentAttempt, event.source_attempt_id)
               if event.source_attempt_id else None)
    if attempt is not None:
        when = attempt.submitted_at or attempt.graded_at or attempt.started_at
        source_type = "assessment"
    elif message is not None:
        when = message.created_at
        source_type = "message"
    else:
        when = event.created_at
        source_type = "unknown"
    return MemoryResponse(
        id=str(event.id),
        category=event.category,
        content=event.content,
        source_quote=event.source_quote,
        source_message_id=str(event.source_message_id) if event.source_message_id else None,
        source_attempt_id=str(event.source_attempt_id) if event.source_attempt_id else None,
        source_item_no=event.source_item_no,
        source_type=source_type,
        source_date=when.strftime("%Y-%m-%d") if when else None,
        confidence=float(event.confidence) if event.confidence is not None else None,
        provenance_type=event.provenance_type,
        corrected_from=str(event.corrected_from) if event.corrected_from else None,
        status=event.status,
        proposed_by=event.proposed_by,
        created_at=event.created_at,
        reviewed_at=event.reviewed_at,
    )


@router.post("/children/{child_id}/messages/{message_id}/memory-proposals",
             response_model=ExtractResult, summary="让模型从这句话里提记忆候选")
async def propose_memories(
    child_id: uuid.UUID,
    message_id: uuid.UUID,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """模型只产候选，入库一律 pending。

    - 模型**没有**直接写库的权限：它返回结构化提案，校验与入库在这里做。
    - 来源消息必须真实、且属于这个家庭这个孩子；引用必须是原文子串。
    """
    family_id, _role = context
    child = _get_child(db, family_id, child_id)
    if not access_service.has_permission(
        db, family_id=family_id, child_id=child.id,
        user_id=user.id, permission="send_message",
    ):
        raise HTTPException(status_code=403, detail="没有权限：send_message")

    message = db.get(Message, message_id)
    if message is None or message.family_id != family_id or message.child_id != child.id:
        raise HTTPException(status_code=404, detail="没找到这条消息")
    if message.role != "user":
        raise HTTPException(status_code=400, detail="只能从孩子说的话里提记忆")

    provider = get_provider()
    proposals, ai_error = await memory_service.extract_proposals_async(provider, message)
    if ai_error:
        return ExtractResult(message_id=str(message.id), saved=[], rejected=[], ai_error=ai_error)

    result = memory_service.store_proposals(
        db, family_id=family_id, child=child, source=message,
        proposals=proposals, proposed_by="memory-proposer/ark",
    )
    saved = [
        MemoryProposalResponse(id=str(e.id), category=e.category, content=e.content,
                               source_quote=e.source_quote,
                               confidence=float(e.confidence) if e.confidence is not None else None,
                               status=e.status, saved=True)
        for e in result["saved"]
    ]
    rejected = [
        MemoryProposalResponse(category=str(r["proposal"].get("category", "?")),
                               content=str(r["proposal"].get("content", "")),
                               source_quote=str(r["proposal"].get("quote", "")),
                               saved=False, reason=r["reason"])
        for r in result["rejected"]
    ]
    return ExtractResult(message_id=str(message.id), saved=saved, rejected=rejected)


@router.get("/children/{child_id}/memories", response_model=list[MemoryResponse],
            summary="看这个孩子的记忆（可按状态筛）")
def list_memories(
    child_id: uuid.UUID,
    status: str | None = None,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    family_id, _role = context
    child = _get_child(db, family_id, child_id)
    # 按「目的」拆数据范围（评审意见）：
    # - 看「待审核」= 审核工作，需要 review_memory，只看得到待审条目及其来源证据；
    # - 看其他状态（含 accepted）= 阅读记忆内容（含孩子原话），需要 read_chat。
    # 不再把 review_memory 当成「能翻整个记忆库」的通行证。
    from app.services import access_service
    ALLOWED = {"pending", "accepted", "rejected", "superseded"}
    if status is not None and status not in ALLOWED:
        raise HTTPException(status_code=400, detail="状态只能是 pending/accepted/rejected/superseded")
    # 不传状态 = 只看已确认（最保守的默认），而不是「全部」
    status = status or "accepted"
    needed = "review_memory" if status == "pending" else "read_chat"
    if not access_service.has_permission(db, family_id=family_id, child_id=child.id,
                                         user_id=user.id, permission=needed):
        raise HTTPException(status_code=403, detail=f"没有权限：{needed}")
    rows = memory_service.list_memories(db, child=child, status=status)
    return [_to_response(db, r) for r in rows]


@router.post("/memories/{memory_id}/correct", summary="这条记错了：写个正确说法，旧的自动作废")
def correct_memory(memory_id: uuid.UUID,
                   payload: CorrectRequest,
                   context: tuple = Depends(get_family_context),
                   user=Depends(get_current_user),
                   db: Session = Depends(get_db)):
    family_id, _role = context
    try:
        fresh, old = memory_service.correct_memory(
            db, family_id=family_id, memory_id=memory_id,
            new_content=payload.content, reviewer_id=user.id,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except memory_service.AuditWriteError as exc:
        # 失败关闭：审计写不进去，纠正已整体回滚，宁可这次不改
        raise HTTPException(status_code=503, detail=str(exc))
    return {"new_memory_id": str(fresh.id), "old_status": old.status,
            "content": fresh.content}


@router.post("/memories/{memory_id}/review", response_model=MemoryResponse,
             summary="家长/监护人审核一条记忆（accept / reject）")
def review_memory(
    memory_id: uuid.UUID,
    payload: ReviewRequest,
    context: tuple = Depends(get_family_context),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """只有家长/监护人能审。审核后**原始来源不动**，rejected 也不删除。"""
    family_id, role = context
    try:
        event = memory_service.review_memory(
            db, family_id=family_id, memory_id=memory_id,
            decision=payload.decision, reviewer_id=user.id,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except LookupError:
        raise HTTPException(status_code=404, detail="没找到这条记忆")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except memory_service.AuditWriteError as exc:
        # 失败关闭：审计写不进去，审核已整体回滚，记忆仍是 pending
        raise HTTPException(status_code=503, detail=str(exc))
    return _to_response(db, event)
