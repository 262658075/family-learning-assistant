"""会话与聊天接口。

三条硬规矩，写在这里也写进测试里：
1. **每次请求都先从登录身份推出家庭**，孩子编号、会话编号都拿来做二次校验；
   前端传什么编号都不能越权——所以这里查不到就一律 404（不告诉你「存在但你没权限」）。
2. **消息只追加**：没有修改、没有删除的接口。
3. **模型失败不吞消息**：孩子说的话先落库再调模型；模型挂了也要把这条消息还回去。
"""
import time
import uuid
from datetime import datetime, timedelta, timezone

from pydantic import BaseModel, Field

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, UploadFile, File, Form
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai.base import AIError, ChatMessage
from app.ai.grading import encouragement_for
from app.ai.identity import build_identity_block
from app.ai.postprocess import clean_reply
from app.ai.prompts import build_system_prompt
from app.ai.teaching_intent import TeachingDecision
from app.ai.teaching_output import safe_fallback_question, validate_guided_payload
from app.ai.stages import stage_for_grade
from app.services import (
    ai_trace_service,
    assessment_access,
    audit_service,
    memory_service,
    teaching_service,
)
from app.ai.router import get_provider
from app.api.deps import get_current_user, get_family_context
from app.services import access_service
from app.core.config import settings
from app.core.database import get_db
from app.models.child import ChildProfile
from app.models.conversation import Conversation, Message
from app.schemas.chat import (
    ChatResponse,
    ConversationCreate,
    ConversationResponse,
    MessageCreate,
    MessageResponse,
)

class TTSRequest(BaseModel):
    text: str = Field(min_length=1, max_length=800, description="要朗读的文字")


import logging

logger = logging.getLogger(__name__)

router = APIRouter(tags=["聊天"])

# 谁能读孩子的聊天记录：家长与监护人。协作者（家教/长辈）可以陪聊，但默认不能翻记录。
CHAT_READ_ROLES = ("parent", "guardian")
# 谁能发起对话/发消息
CHAT_WRITE_ROLES = ("parent", "guardian", "collaborator")


def _require_role(role: str, allowed: tuple[str, ...], what: str) -> None:
    if role not in allowed:
        raise HTTPException(status_code=403, detail=f"没有权限{what}")


def _msg_response(m: Message) -> MessageResponse:
    return MessageResponse(
        id=str(m.id), role=m.role, content=m.content,
        model_name=m.model_name, created_at=m.created_at,
    )




def _require_perm(db: Session, family_id, child_id, user, permission: str, *,
                  action: str | None = None, target_type: str | None = None,
                  target_id=None) -> str | None:
    """孩子的每件事都单独查授权，不看角色。

    给了 `action` 时同时写敏感访问审计（成功记依据，失败记 denied）。
    """
    basis = access_service.permission_basis(
        db, family_id=family_id, child_id=child_id, user_id=user.id, permission=permission)
    if basis is None:
        if action:
            audit_service.log_access(
                db, family_id=family_id, child_id=child_id, actor_user_id=user.id,
                action=action, target_type=target_type or "unknown",
                target_id=target_id, result="denied")
            db.commit()          # 拒绝也要留痕
        raise HTTPException(status_code=403, detail=f"没有权限：{permission}")
    return basis


def _next_seq(db: Session, conversation_id: uuid.UUID) -> int:
    """会话内取下一个序号：锁住会话行再算 max+1，避免并发拿到同一个号。"""
    from sqlalchemy import func
    db.execute(select(Conversation).where(Conversation.id == conversation_id).with_for_update())
    current = db.query(func.coalesce(func.max(Message.seq), 0)).filter(
        Message.conversation_id == conversation_id).scalar()
    return int(current or 0) + 1


def _get_child(db: Session, family_id: uuid.UUID, child_id: uuid.UUID) -> ChildProfile:
    child = db.get(ChildProfile, child_id)
    if child is None or child.family_id != family_id or not child.is_active:
        raise HTTPException(status_code=404, detail="没找到这个孩子")
    return child


def _get_conversation(db: Session, family_id: uuid.UUID, conversation_id: uuid.UUID) -> Conversation:
    conv = db.get(Conversation, conversation_id)
    if conv is None or conv.family_id != family_id:
        raise HTTPException(status_code=404, detail="没找到这个会话")
    return conv


@router.post("/children/{child_id}/conversations", response_model=ConversationResponse, status_code=201,
             summary="给这个孩子开一段新对话")
def create_conversation(
    child_id: uuid.UUID,
    payload: ConversationCreate | None = None,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """新建一段会话。孩子必须属于你所在的家庭，否则 404。"""
    family_id, role = context
    child = _get_child(db, family_id, child_id)
    _require_perm(db, family_id, child.id, user, "create_chat")
    payload = payload or ConversationCreate()
    title = payload.title or f"{child.display_name} · {datetime.now():%m月%d日}"
    conv = Conversation(family_id=family_id, child_id=child.id, title=title[:200])
    db.add(conv)
    db.commit()
    db.refresh(conv)
    return ConversationResponse(id=str(conv.id), child_id=str(conv.child_id),
                                title=conv.title, created_at=conv.created_at)


@router.get("/children/{child_id}/conversations", response_model=list[ConversationResponse],
            summary="列出这个孩子的所有对话")
def list_conversations(
    child_id: uuid.UUID,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    family_id, role = context
    child = _get_child(db, family_id, child_id)
    basis = _require_perm(db, family_id, child.id, user, "read_chat",
                          action="read_conversations", target_type="conversation")
    rows = (db.query(Conversation)
            .filter(Conversation.child_id == child.id, Conversation.family_id == family_id)
            .order_by(Conversation.created_at.desc()).all())
    audit_service.log_access(
        db, family_id=family_id, child_id=child.id, actor_user_id=user.id,
        action="read_conversations", target_type="conversation", basis=basis)
    db.commit()
    return [ConversationResponse(id=str(c.id), child_id=str(c.child_id),
                                title=c.title, created_at=c.created_at) for c in rows]


@router.get("/conversations/{conversation_id}/messages", response_model=list[MessageResponse],
            summary="看这段对话的全部原始消息")
def list_messages(
    conversation_id: uuid.UUID,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """按时间正序返回。这些是**原始记录**，永远不会被 AI 的总结覆盖。"""
    family_id, role = context
    conv = _get_conversation(db, family_id, conversation_id)
    basis = _require_perm(db, family_id, conv.child_id, user, "read_chat",
                          action="read_messages", target_type="conversation",
                          target_id=conv.id)
    rows = (db.query(Message)
            .filter(Message.conversation_id == conv.id)
            .order_by(Message.seq.asc()).all())
    audit_service.log_access(
        db, family_id=family_id, child_id=conv.child_id, actor_user_id=user.id,
        action="read_messages", target_type="conversation", target_id=conv.id, basis=basis)
    db.commit()
    return [_msg_response(m) for m in rows]


@router.post("/children/{child_id}/tts", summary="把一段文字读出来（云端语音合成）")
def text_to_speech(
    child_id: uuid.UUID,
    payload: TTSRequest,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """孩子字认不全：把助理的话读出来。

    没配置云端 TTS 时返回 503，前端会自动退回浏览器自带朗读。
    """
    from fastapi import Response

    from app.ai import tts

    family_id, role = context
    child = _get_child(db, family_id, child_id)
    _require_perm(db, family_id, child.id, user, "send_message")

    import logging

    logging.getLogger(__name__).info("TTS 请求 %d 字：%s",
                                    len(payload.text), payload.text[:30])
    try:
        audio = tts.synthesize(payload.text)
    except tts.TTSError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    # 本地 Melo/Piper 出的是 wav，云端回退是 mp3：按字节认，别写死 audio/mpeg
    media = "audio/wav" if audio[:4] == b"RIFF" else "audio/mpeg"
    return Response(content=audio, media_type=media,
                    headers={"Cache-Control": "no-store"})


class TTSTaskRequest(BaseModel):
    """分段朗读：只切段、不合成，首段请求能立刻发出。"""
    text: str = Field(min_length=1, max_length=800, description="要朗读的文字")
    speed: float | None = Field(None, ge=0.5, le=2.0, description="语速，1.0 正常，越小越慢")
    session_id: str | None = Field(None, max_length=80, description="前端会话号，便于排查")


@router.post("/children/{child_id}/tts-tasks", summary="分段朗读：建任务（懂得分段表）")
async def create_tts_task(
    child_id: uuid.UUID,
    payload: TTSTaskRequest,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """把文字切成适合边播边合成的段落，**先返回段落表，不合成**。

    客户端拿到段落表立刻请求第 0 段，出声比整段快得多（115 字 8.7s → 1.5s 级）。
    本地服务不可用返回 503，前端据此回退整段 `/tts` 或浏览器朗读。
    """
    from app.ai import tts_local

    family_id, _role = context
    child = _get_child(db, family_id, child_id)
    _require_perm(db, family_id, child.id, user, "send_message")

    meta = await tts_local.create_task(payload.text, speed=payload.speed,
                                      session_id=payload.session_id)
    if meta is None:
        raise HTTPException(status_code=503, detail="本地语音服务不可用（分段模式）")
    return meta


@router.get("/children/{child_id}/tts-tasks/{task_id}/segments/{index}",
            summary="分段朗读：取第 index 段音频")
async def get_tts_task_segment(
    child_id: uuid.UUID,
    task_id: str,
    index: int,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """返回 audio/wav。任务已取消/过期时 404，客户端据此丢弃。"""
    from fastapi import Response

    from app.ai import tts_local

    if len(task_id) > 64 or task_id.strip() != task_id or not task_id.isalnum():
        raise HTTPException(status_code=404, detail="任务号不合法")
    family_id, _role = context
    child = _get_child(db, family_id, child_id)
    _require_perm(db, family_id, child.id, user, "send_message")

    data = await tts_local.fetch_segment(task_id, index)
    if data is None:
        raise HTTPException(status_code=404, detail="这段音频取不到（任务已取消或过期）")
    return Response(content=data, media_type="audio/wav",
                    headers={"Cache-Control": "no-store",
                             "X-Task-Id": task_id, "X-Segment-Index": str(index)})


@router.delete("/children/{child_id}/tts-tasks/{task_id}", summary="分段朗读：取消任务")
async def cancel_tts_task(
    child_id: uuid.UUID,
    task_id: str,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """插话/切轮次时调用：服务端标记取消，后面的段一律不再出声。"""
    from app.ai import tts_local

    if len(task_id) > 64 or not task_id.isalnum():
        raise HTTPException(status_code=404, detail="任务号不合法")
    family_id, _role = context
    child = _get_child(db, family_id, child_id)
    _require_perm(db, family_id, child.id, user, "send_message")

    await tts_local.cancel_task(task_id)
    return {"ok": True}


@router.post("/children/{child_id}/voice-chat", summary="全模态语音对话（独立实验，不替换老链路）")
async def voice_chat(
    child_id: uuid.UUID,
    background: BackgroundTasks,
    file: UploadFile = File(...),
    conversation_id: uuid.UUID | None = Form(None),
    thinking: bool = Form(False),
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """录音一次到位：音频 → 转写 → 教学门 → 文字回复。

    W2-3：先拿到**最终转写**再定教学路径，不在部分识别结果上叫模型。
    所以这里比旧链路多一趟「只转写」调用；回复仍由全模态模型生成，
    存消息、取记忆、状态机和文字通道共用同一套。
    """
    from app.ai import omni

    family_id, role = context
    child = _get_child(db, family_id, child_id)
    _require_perm(db, family_id, child.id, user, "send_message")

    allowed = {"audio/webm", "audio/ogg", "audio/mp4", "audio/wav",
               "audio/mpeg", "audio/x-m4a", "audio/aac"}
    mime = (file.content_type or "").split(";")[0].strip().lower()
    if mime not in allowed:
        raise HTTPException(status_code=422, detail=f"不支持的录音格式：{mime or '（未声明）'}")
    if not omni.available():
        raise HTTPException(status_code=503, detail="没配置全模态模型，走原来的语音链路")

    audio = await file.read()
    if not audio:
        raise HTTPException(status_code=422, detail="没录到声音")
    if len(audio) > omni.MAX_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail="录音太长了，说短一点")

    conv = None
    if conversation_id:
        conv = db.get(Conversation, conversation_id)
        if conv is None or conv.child_id != child.id:
            raise HTTPException(status_code=404, detail="没找到这段对话")
    if conv is None:
        conv = Conversation(child_id=child.id, family_id=family_id, title="")
        db.add(conv)
        db.flush()
    conv_id = conv.id

    started = datetime.now(timezone.utc)
    try:
        heard_text = await omni.transcribe_only(
            audio, filename=file.filename or "voice.webm")
    except AIError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail=f"全模态没回上来（{exc}）")
    if not heard_text.strip():
        db.rollback()
        raise HTTPException(status_code=503, detail="语音转写结果为空")

    owner = uuid.uuid4().hex
    row = teaching_service.lock_state(db, conv)
    decision = teaching_service.resolve_in_state(db, row, heard_text, "voice")

    user_seq = _next_seq(db, conv_id)
    user_msg = Message(conversation_id=conv_id, family_id=family_id,
                       child_id=child.id, role="user", seq=user_seq,
                       content=heard_text, created_at=started)
    db.add(user_msg)
    db.flush()

    if teaching_service.processing_is_active(row):
        if decision.role in ("stop", "switch"):
            teaching_service.request_cancel(db, row)
            reply_text = "好，那先停在这儿，等这一句说完我就不往下问了。"
            model_name = "teaching-cancel"
        else:
            queued = teaching_service.queue_message(
                db, row, user_msg.id, user_msg.seq, heard_text)
            reply_text = ("我先记住你这句话，等上一句想完就接着说。" if queued
                          else "上一句还在想，这段我先记着；等会儿再接着说。")
            model_name = "teaching-queue"
        assistant_msg = Message(conversation_id=conv_id, family_id=family_id,
                                child_id=child.id, role="assistant",
                                seq=_next_seq(db, conv_id), content=reply_text,
                                model_name=model_name,
                                created_at=datetime.now(timezone.utc))
        db.add(assistant_msg)
        if not conv.title:
            conv.title = reply_text[:30]
        db.commit()
        db.refresh(assistant_msg)
        return {
            "conversation_id": str(conv_id), "reply": reply_text,
            "heard": heard_text, "source": "omni",
            "assistant_message": _msg_response(assistant_msg),
        }

    if decision.role == "hold":
        assistant_msg = Message(conversation_id=conv_id, family_id=family_id,
                                child_id=child.id, role="assistant",
                                seq=_next_seq(db, conv_id), content=_hold_reply(),
                                model_name="teaching-hold",
                                created_at=datetime.now(timezone.utc))
        db.add(assistant_msg)
        if not conv.title:
            conv.title = heard_text[:30]
        db.commit()
        db.refresh(assistant_msg)
        return {
            "conversation_id": str(conv_id), "reply": _hold_reply(),
            "heard": heard_text, "source": "omni",
            "assistant_message": _msg_response(assistant_msg),
        }

    expected_version: int | None = None
    if decision.role in ("stop", "switch"):
        teaching_service.reset(db, row)
    elif decision.mode in ("direct", "guided"):
        expected_version = teaching_service.begin_processing(
            db, row, owner, user_seq, decision)
    if not conv.title:
        conv.title = heard_text[:30]
    db.commit()
    db.refresh(user_msg)

    history_rows = (db.query(Message)
                    .filter(Message.conversation_id == conv_id)
                    .order_by(Message.seq.desc())
                    .limit(max(1, settings.ai_history_limit)).all())
    history_rows.reverse()
    remembered = memory_service.accepted_memories(db, child=child)
    item_no = assessment_access.item_no_in(heard_text)
    history_rows = _assessment_history(
        db, child, history_rows, current_id=user_msg.id, item_no=item_no)
    system_prompt = _system_prompt_for(
        db, child, family_id=family_id, user=user, role=role,
        remembered=remembered, decision=decision,
        item_no=item_no, user_text=heard_text)

    heard: dict | None = None
    check = None
    regenerated = False
    try:
        heard = await omni.voice_reply(
            audio, system_prompt=system_prompt,
            history=[{"role": m.role, "content": m.content} for m in history_rows],
            thinking=thinking,
            filename=file.filename or "voice.webm")
        if decision.mode == "guided":
            check = validate_guided_payload(
                heard["reply"], final_answer=decision.final_answer,
                child_answer=(heard_text if decision.role == "answer" else None))
            if not check.ok:
                regenerated = True
                heard = await omni.voice_reply(
                    audio, system_prompt=system_prompt + "\n\n" + _GUIDED_REPAIR,
                    history=[{"role": m.role, "content": m.content} for m in history_rows],
                    thinking=thinking,
                    filename=file.filename or "voice.webm")
                check = validate_guided_payload(
                    heard["reply"], final_answer=decision.final_answer,
                    child_answer=(heard_text if decision.role == "answer" else None))
    except AIError as exc:
        if expected_version is not None:
            teaching_service.finish_retryable(
                db, row, owner, expected_version,
                child_answer=(heard_text if decision.role == "answer" else None))
            db.commit()
        raise HTTPException(status_code=503, detail=f"全模态没回上来（{exc}）")

    if decision.mode == "guided":
        reply_text = clean_reply(check.rendered) if (check and check.ok) else safe_fallback_question()
    else:
        reply_text = clean_reply((heard or {}).get("reply") or "")

    reply_text = _assessment_guard(reply_text, db, child, item_no=item_no)

    replied_at = datetime.now(timezone.utc)
    if replied_at <= started:
        replied_at = started + timedelta(microseconds=1)
    assistant_msg = Message(conversation_id=conv_id, family_id=family_id,
                            child_id=child.id, role="assistant",
                            seq=_next_seq(db, conv_id), content=reply_text,
                            model_name="omni", created_at=replied_at)
    db.add(assistant_msg)
    db.flush()

    # T1/T2 语音：source=omni，存最终 ASR `heard_text` 与模型回复原文；
    # 原始音频不进入 trace。
    ai_trace_service.record_trace(
        db,
        family_id=family_id, child_id=child.id, conversation_id=conv_id,
        user_message_id=user_msg.id, assistant_message_id=assistant_msg.id,
        source="omni", provider="omni", model="omni",
        params={"thinking": bool(thinking), "max_tokens": None},
        system_prompt=system_prompt,
        history=[{"role": m.role, "content": m.content, "seq": m.seq}
                 for m in history_rows],
        blocks=_trace_blocks(
            child, decision, remembered,
            _assessment_context(db, child, item_no=item_no, user_text=heard_text)),
        decision={**_trace_decision(decision), "heard": heard_text},
        raw_content=(heard or {}).get("reply"),
        clean_content=reply_text,
        finish_reason=None,
        usage={},
        validation=_validation_trace(check, regenerated=regenerated),
        thinking=bool(thinking),
    )

    if expected_version is not None:
        # 另一个请求可能在模型调用期间置了 cancel_requested；当前 Session 里的
        # row 是旧快照，先 refresh 再收尾。P2-2：当前调用结束，不再发第二次模型调用，
        # 状态收成 none，而不是继续 awaiting 或卡在 processing。
        db.refresh(row)
        if row.cancel_requested:
            teaching_service.finish_none(
                db, row, owner, expected_version, assistant_seq=assistant_msg.seq)
        elif decision.mode == "guided" and check is not None and check.ok:
            if check.confirmed_by_child or (check.payload or {}).get("done"):
                teaching_service.finish_none(
                    db, row, owner, expected_version, assistant_seq=assistant_msg.seq)
            elif (check.payload or {}).get("ask"):
                teaching_service.finish_awaiting(
                    db, row, owner, expected_version,
                    question=(check.payload or {}).get("ask") or "",
                    assistant_seq=assistant_msg.seq, decision=decision)
            else:
                teaching_service.finish_retryable(
                    db, row, owner, expected_version,
                    assistant_seq=assistant_msg.seq,
                    child_answer=(heard_text if decision.role == "answer" else None))
        elif decision.mode == "guided":
            teaching_service.finish_retryable(
                db, row, owner, expected_version,
                assistant_seq=assistant_msg.seq,
                child_answer=(heard_text if decision.role == "answer" else None))
        else:
            teaching_service.finish_none(
                db, row, owner, expected_version, assistant_seq=assistant_msg.seq)

    if not conv.title:
        conv.title = heard_text[:30]
    db.commit()
    db.refresh(assistant_msg)

    if heard_text:
        background.add_task(_auto_propose, user_msg.id)

    return {
        "conversation_id": str(conv_id),
        "reply": reply_text,
        "heard": heard_text,
        "source": "omni",
        "assistant_message": _msg_response(assistant_msg),
    }


@router.post("/children/{child_id}/transcribe", summary="把孩子的语音转成文字（本地转写）")
async def transcribe_voice(
    child_id: uuid.UUID,
    file: UploadFile = File(...),
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """孩子不会打字时：录音 → 这里转文字 → 前端填进输入框，孩子确认后再发。

    只做转写，不直接发消息；录音不落库、不发给第三方模型。
    """
    import logging
    import os as _os
    import tempfile

    from starlette.concurrency import run_in_threadpool

    from app.ai import asr

    family_id, role = context
    child = _get_child(db, family_id, child_id)
    _require_perm(db, family_id, child.id, user, "send_message")

    # 格式白名单（只信声明类型；真实内容下面再解码验证）
    allowed = {"audio/webm", "audio/ogg", "audio/mp4", "audio/wav",
               "audio/mpeg", "audio/x-m4a", "audio/aac"}
    mime = (file.content_type or "").split(";")[0].strip().lower()
    if mime not in allowed:
        raise HTTPException(
            status_code=422, detail=f"不支持的录音格式：{mime or '（未声明）'}")

    # 先占并发名额，再读上传：上传、写盘、转写都纳入同一个限制
    if not asr.try_acquire():
        raise HTTPException(status_code=429, detail="正在转写另一段语音，稍等一下再试")

    suffix = {"audio/webm": ".webm", "audio/ogg": ".ogg", "audio/mp4": ".m4a",
              "audio/wav": ".wav", "audio/mpeg": ".mp3", "audio/x-m4a": ".m4a",
              "audio/aac": ".aac"}.get(mime, ".webm")
    tmp = None
    try:
        # 临时文件创建也可能失败（磁盘满/权限）；tmp 提到 try 外面，
        # 保证最外层 finally 一定能释放信号量，不会让语音功能永久 429。
        tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)

        # 分块读取：不信 Content-Length/file.size；边读边写，超限立刻停
        limit = 8 * 1024 * 1024
        total = 0
        while True:
            chunk = await file.read(64 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise HTTPException(status_code=413, detail="录音太长了，说短一点再试")
            tmp.write(chunk)
        tmp.close()

        # 真实音频校验：解码一帧；不是音频 → 422；解码库缺失 → 503
        try:
            ok = await run_in_threadpool(asr.probe, tmp.name)
        except asr.ASRDependencyError as exc:
            logging.getLogger(__name__).error("音频探测环境不可用：%s", exc)
            raise HTTPException(status_code=503, detail="语音识别暂时不可用，请稍后再试")
        if not ok:
            raise HTTPException(status_code=422, detail="这个文件不是能识别的录音")

        try:
            _t0 = time.perf_counter()
            text = await run_in_threadpool(asr.transcribe, tmp.name)
            logger.info("ASR 耗时 %.1fs，%d 字", time.perf_counter() - _t0, len(text))
        except asr.ASRError as exc:
            # 详细原因（含安装命令）只进日志；给孩子看的是人话
            logging.getLogger(__name__).warning("语音转写不可用：%s", exc)
            raise HTTPException(
                status_code=503, detail="语音识别暂时不可用，请稍后再试")
    finally:
        try:
            # 清理本身也可能被取消/抛错；放在内层 try，外层 finally 保证释放名额
            try:
                await file.close()
            except Exception:          # noqa: BLE001
                logging.getLogger(__name__).warning("上传文件关闭失败", exc_info=True)
            if tmp is not None:
                try:
                    tmp.close()
                except Exception:      # noqa: BLE001
                    logging.getLogger(__name__).warning("临时文件句柄关闭失败", exc_info=True)
                try:
                    _os.unlink(tmp.name)
                except FileNotFoundError:
                    pass
                except Exception:      # noqa: BLE001 清理失败不掩盖原始错误，但要留痕
                    logging.getLogger(__name__).warning("临时录音文件清理失败", exc_info=True)
        finally:
            asr.release()              # 即使清理过程被取消，也要还名额
    return {"text": text}


async def _auto_propose(message_id: uuid.UUID) -> None:
    """后台任务：给孩子刚说的那句话提记忆候选。失败只记日志，不影响聊天。

    停用边界（后台任务没有 JWT，要自己查）：
    - 任务开始时：孩子档案停用 / 孩子账号停用 → 跳过；
    - 写入阶段：对 `ChildProfile` 行 `FOR UPDATE`，锁内复查后再写——
      与暂停账号的接口共用同一把孩子行锁，写入和检查在同一事务提交。
    - 模型调用期间被停用：已经发出的请求无法撤回，这是已知边界（产品规则接受）。
    """
    from app.core.database import SessionLocal
    from app.models.child import ChildProfile
    from app.models.conversation import Message as Msg
    from app.models.user import User
    from app.services import audit_service, memory_service as ms
    from sqlalchemy import select as sa_select

    def child_account_active(db, child_id) -> bool:
        child = db.get(ChildProfile, child_id)
        if child is None or not child.is_active:
            return False
        if child.user_id is None:
            return True
        account = db.get(User, child.user_id)
        return account is not None and account.is_active

    db = SessionLocal()
    try:
        message = db.get(Msg, message_id)
        if message is None or message.role != "user":
            return
        if not child_account_active(db, message.child_id):
            return
        provider = get_provider()
        proposals, err = await ms.extract_proposals_async(provider, message)
        if err or not proposals:
            return

        # 写入阶段：锁孩子行 + 锁内复查（与 set_account_status 的锁互斥）
        db.expire_all()
        locked = db.execute(
            sa_select(ChildProfile).where(ChildProfile.id == message.child_id).with_for_update()
        ).scalar_one_or_none()
        if locked is None or not locked.is_active:
            db.rollback()
            return
        if locked.user_id is not None:
            account = db.get(User, locked.user_id)
            if account is None or not account.is_active:
                db.rollback()
                return
        ms.store_proposals(db, family_id=message.family_id, child=locked, source=message,
                           proposals=proposals, proposed_by="memory-proposer/auto")
    except Exception:                      # noqa: BLE001 后台任务不许把主流程拖挂
        import logging
        logging.getLogger(__name__).warning("自动提炼记忆失败（忽略）", exc_info=True)
    finally:
        db.close()


def _teaching_skill(decision: TeachingDecision) -> str | None:
    """W2-2：教学 Skill 只在 guided 加载；direct/none 一律不加载。"""
    return "child-learning-science" if decision.mode == "guided" else None


def _system_prompt_for(db: Session, child: ChildProfile, *, family_id, user, role,
                       remembered, decision: TeachingDecision,
                       item_no: int | None = None, user_text: str = "") -> str:
    scope = ("当前这段对话 + 下面这些「经过确认」的历史记忆（每条都带来源）"
             if remembered else None)
    return build_system_prompt(
        child, memory_scope=scope, memories=remembered,
        skill=_teaching_skill(decision),
        assessment=_assessment_context(
            db, child, item_no=item_no, user_text=user_text),
        identity=build_identity_block(db, family_id=family_id, child=child,
                                      user=user, role=role),
        teaching_mode=decision.mode,
        guided_json=(decision.mode == "guided"),
    )


def _trace_decision(decision: TeachingDecision) -> dict:
    return {
        "mode": decision.mode,
        "domain": decision.domain,
        "reason": decision.reason,
        "topic": decision.topic,
        "problem_id": decision.problem_id,
        "role": decision.role,
        "explicit_direct": decision.explicit_direct,
        "is_math": decision.is_math,
    }


def _trace_blocks(child: ChildProfile, decision: TeachingDecision,
                  remembered, assessment_ctx: dict | None) -> dict:
    return {
        "identity": True,       # route 每次都会拼身份块（build_identity_block）
        "stage": stage_for_grade(child.grade).key,
        "skill": decision.mode == "guided",
        "assessment": bool(assessment_ctx),
        "assessment_phase": (assessment_ctx or {}).get("phase"),
        "memory": bool(remembered),
        "teaching_mode": decision.mode,
    }


def _validation_trace(check, *, regenerated: bool) -> dict:
    if check is None:
        return {"ok": None, "reason": "not_guided", "regenerated": regenerated}
    return {
        "ok": bool(check.ok),
        "reason": check.reason,
        "confirmed_by_child": bool(check.confirmed_by_child),
        "regenerated": regenerated,
    }


_GUIDED_REPAIR = (
    "上一次回复没有按规定的 JSON 格式，或者把最终答案写出来了。"
    "请重新只输出一个合法 JSON 对象：say / ask / step_kind / values_used / "
    "final_answer_included / done。只讲当前这一小步，不要出现最终答案。"
)


def _queued_reply() -> str:
    return "我先记住你这句话，等上一句想完就接着说。"


def _hold_reply() -> str:
    return "好，我先不催你，想好了再告诉我。"


def _assessment_context(db: Session, child: ChildProfile, *,
                        item_no: int | None = None,
                        user_text: str = "") -> dict | None:
    """家长点了「让他做」的那份摸底卷 → 提示词用的纯数据。

    W4：先判五相位，再决定答案准入；**默认零答案**。
    只有 `submitted/graded` 且孩子明确指向某一道题时，才放这一道题的答案/提示；
    `answering/not_started/abandoned` 一律 []，任何相位都不整卷注入。
    """
    access = assessment_access.current_for_child(db, child)
    if access is None or not (access.assessment.items or []):
        return None

    row = access.assessment
    from app.models.exam import KnowledgeState
    states = db.execute(
        select(KnowledgeState).where(
            KnowledgeState.child_id == child.id,
            KnowledgeState.subject == row.subject,
            KnowledgeState.status.in_(("weak", "learning")),
        ).order_by(KnowledgeState.last_seen_at.desc()).limit(5)
    ).scalars().all()

    allowed = access.answer_for(item_no)
    # 交卷后他问「为什么错」却没说第几题：先追问，不猜、不翻整卷。
    review_needs_item = bool(
        access.reviewing and not allowed
        and assessment_access.asks_about_item(user_text)
    )
    return {
        "title": row.title, "subject": row.subject,
        "grade": row.grade_snapshot or "没说",
        "phase": access.phase,
        "answering": access.phase == assessment_access.PHASE_ANSWERING,
        "reviewing": access.reviewing,
        "review_item_no": item_no,
        "review_needs_item": review_needs_item,
        "weak_points": [
            {"point": state.point, "status": state.status, "error_type": state.error_type}
            for state in states
        ],
        "questions": assessment_access.visible_questions(row),
        "answers": allowed,
    }


def _assessment_history(db: Session, child: ChildProfile, rows, *,
                        current_id, item_no: int | None):
    """W4-5：复习时不过滤历史就等于把整卷答案又送回去。

    只过滤**已经发生过**的消息；孩子刚说的这句（current_id）原样保留，
    否则他问「第五题对吗」会被自己的问题挡掉。当前题答案可留在历史里，
    其他题的答案片段一律跳过。
    """
    access = assessment_access.current_for_child(db, child)
    if access is None:
        return rows
    items = list(access.assessment.items or [])
    allowed_no = item_no if (access.reviewing and access.answer_for(item_no)) else None
    kept = []
    for row in rows:
        if getattr(row, "id", None) == current_id:
            kept.append(row)
            continue
        if assessment_access.unauthorized_leak(
                getattr(row, "content", "") or "", items, allowed_no=allowed_no):
            continue
        kept.append(row)
    return kept


def _assessment_guard(reply_text: str, db: Session, child: ChildProfile, *,
                      item_no: int | None) -> str:
    """W4-6 输出侧兜底：未经允许的答案出现就换成安全回应。

    - 作答中：退回固定鼓励池（不调模型，物理上不可能含答案）；
    - 未开始/已放弃：不给答案，让他先自己做；
    - 已交卷：只允许当前题；没给题号就先追问。
    """
    access = assessment_access.current_for_child(db, child)
    if access is None:
        return reply_text
    items = list(access.assessment.items or [])
    if access.phase == assessment_access.PHASE_ANSWERING:
        # 短答案（选择题 A）也要拦，不能沿用旧 leaks_answer 的「少于 2 字跳过」。
        if assessment_access.unauthorized_leak(reply_text, items, allowed_no=None):
            return encouragement_for(0, len(items))
        return reply_text
    if not access.reviewing:
        if assessment_access.unauthorized_leak(reply_text, items, allowed_no=None):
            return "先自己走一遍，交完卷我们再一起看。"
        return reply_text
    allowed_no = item_no if access.answer_for(item_no) else None
    if assessment_access.unauthorized_leak(reply_text, items, allowed_no=allowed_no):
        if allowed_no is None:
            return "你说的是第几题呀？我们先只看你问的那一道。"
        return f"我们只看你说的第 {allowed_no} 题；其他题先留着慢慢复盘。"
    return reply_text


@router.post("/conversations/{conversation_id}/messages", response_model=ChatResponse,
             summary="说一句话，助理回一句")
async def send_message(
    conversation_id: uuid.UUID,
    payload: MessageCreate,
    background: BackgroundTasks,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """孩子说一句，助理回一句。

    - 先把你这句话**存进库**，再调模型——模型挂了这句话也不会丢。
    - 模型出错时返回 200，`assistant_message` 为空、`ai_error` 里是中文原因。
    - 上下文只带最近 N 条（默认 20），不会把全部历史塞给模型。
    - 这一轮走哪条教学路径，由 `resolve_teaching_intent` 在状态行锁内定一次；
      路由不再自己 `skill_pick()`，避免提示词和实际行为两套判断。
    """
    family_id, role = context
    conv = _get_conversation(db, family_id, conversation_id)
    _require_perm(db, family_id, conv.child_id, user, "send_message")
    child = _get_child(db, family_id, conv.child_id)

    owner = uuid.uuid4().hex
    row = teaching_service.lock_state(db, conv)
    decision = teaching_service.resolve_in_state(db, row, payload.content, "text")

    user_seq = _next_seq(db, conv.id)
    user_msg = Message(
        conversation_id=conv.id, family_id=family_id, child_id=child.id,
        seq=user_seq,
        role="user", content=payload.content,
        # 显式给时间：SQLite 的 CURRENT_TIMESTAMP 只到秒，两条消息同一秒会并列、
        # 排序随机；用 Python 的微秒时间戳让「先问后答」永远稳定。
        created_at=datetime.now(timezone.utc),
    )
    db.add(user_msg)
    if not conv.title:
        conv.title = payload.content[:30]
    db.flush()

    # P2：上一轮还在生成时，不另起一轮。stop/switch 只置取消位；其余排队。
    if teaching_service.processing_is_active(row):
        if decision.role in ("stop", "switch"):
            teaching_service.request_cancel(db, row)
            reply_text = "好，那先停在这儿，等这一句说完我就不往下问了。"
            model_name = "teaching-cancel"
        else:
            queued = teaching_service.queue_message(
                db, row, user_msg.id, user_msg.seq, payload.content)
            reply_text = ("我先记住你这句话，等上一句想完就接着说。" if queued
                          else "上一句还在想，这段我先记着；等会儿再接着说。")
            model_name = "teaching-queue"
        assistant_msg = Message(
            conversation_id=conv.id, family_id=family_id, child_id=child.id,
            seq=_next_seq(db, conv.id), role="assistant", content=reply_text,
            model_name=model_name, created_at=datetime.now(timezone.utc),
        )
        db.add(assistant_msg)
        db.commit()
        db.refresh(assistant_msg)
        return ChatResponse(
            conversation_id=str(conv.id),
            user_message=_msg_response(user_msg),
            assistant_message=_msg_response(assistant_msg),
            ai_error=None,
        )

    # P2 `hold`：孩子说「等一下 / 先别说」，不推进状态，也不延长 30 分钟硬上限。
    if decision.role == "hold":
        assistant_msg = Message(
            conversation_id=conv.id, family_id=family_id, child_id=child.id,
            seq=_next_seq(db, conv.id), role="assistant", content=_hold_reply(),
            model_name="teaching-hold", created_at=datetime.now(timezone.utc),
        )
        db.add(assistant_msg)
        db.commit()
        db.refresh(assistant_msg)
        return ChatResponse(
            conversation_id=str(conv.id),
            user_message=_msg_response(user_msg),
            assistant_message=_msg_response(assistant_msg),
            ai_error=None,
        )

    expected_version: int | None = None
    if decision.role in ("stop", "switch"):
        # 明确不做了/换题：清掉等待中的状态，这一轮按普通聊天回。
        teaching_service.reset(db, row)
    elif decision.mode in ("direct", "guided"):
        expected_version = teaching_service.begin_processing(
            db, row, owner, user_seq, decision)
    # mode=none 且不是 stop/switch：保留原来的等待状态（孩子只是闲聊了一句）。

    db.commit()
    db.refresh(user_msg)

    # 只取最近 N 条，正序送进去（包含刚存进去的这条 user 消息）
    history = (db.query(Message)
               .filter(Message.conversation_id == conv.id)
               .order_by(Message.seq.desc())
               .limit(max(1, settings.ai_history_limit)).all())
    history.reverse()

    remembered = memory_service.accepted_memories(db, child=child)
    item_no = assessment_access.item_no_in(payload.content)
    history = _assessment_history(
        db, child, history, current_id=user_msg.id, item_no=item_no)
    system_prompt = _system_prompt_for(
        db, child, family_id=family_id, user=user, role=role,
        remembered=remembered, decision=decision,
        item_no=item_no, user_text=payload.content)
    messages = [ChatMessage(role="system", content=system_prompt)]
    messages += [ChatMessage(role=m.role, content=m.content)
                 for m in history if m.role in ("user", "assistant")]

    result = None
    check = None
    regenerated = False
    provider = None
    try:
        provider = get_provider()
        result = await provider.chat(
            messages,
            temperature=settings.ai_temperature,
            max_tokens=settings.ai_max_tokens,
        )
        if decision.mode == "guided":
            check = validate_guided_payload(
                result.content, final_answer=decision.final_answer,
                child_answer=(payload.content if decision.role == "answer" else None))
            if not check.ok:
                # W3-2：只重新生成一次，仍不合格就发安全追问，绝不发原文。
                regenerated = True
                repair = [ChatMessage(role="system",
                                      content=system_prompt + "\n\n" + _GUIDED_REPAIR)]
                repair += messages[1:]
                result = await provider.chat(
                    repair,
                    temperature=settings.ai_temperature,
                    max_tokens=settings.ai_max_tokens,
                )
                check = validate_guided_payload(
                    result.content, final_answer=decision.final_answer,
                    child_answer=(payload.content if decision.role == "answer" else None))
    except AIError as exc:
        if expected_version is not None:
            teaching_service.finish_retryable(
                db, row, owner, expected_version,
                child_answer=(payload.content if decision.role == "answer" else None))
            db.commit()
        return ChatResponse(
            conversation_id=str(conv.id),
            user_message=_msg_response(user_msg),
            assistant_message=None,
            ai_error=str(exc),
        )

    if decision.mode == "guided":
        if check is not None and check.ok:
            reply_text = clean_reply(check.rendered)
        else:
            reply_text = safe_fallback_question()
    else:
        reply_text = clean_reply(result.content)

    # W4-6 输出侧兜底：按相位和当前题 allowlist 拦一次。
    reply_text = _assessment_guard(reply_text, db, child, item_no=item_no)

    # 回复的时间必须严格晚于孩子那句：两个 datetime.now() 可能落在同一微秒，
    # 那样 ORDER BY created_at 会并列，顺序变成随机（实测踩到过）。
    replied_at = datetime.now(timezone.utc)
    asked_at = user_msg.created_at
    if asked_at is not None:
        if asked_at.tzinfo is None:
            asked_at = asked_at.replace(tzinfo=timezone.utc)
        if replied_at <= asked_at:
            replied_at = asked_at + timedelta(microseconds=1)

    assistant_msg = Message(
        conversation_id=conv.id, family_id=family_id, child_id=child.id,
        # 不能再写 user_seq + 1：user 消息那次 commit 已经释放了会话行锁，
        # 这期间别人可能拿走了 user_seq+1，直接插会撞 UNIQUE(conversation_id, seq)。
        # 重新取号（同一个锁）后插入；连续对话时结果仍是 user_seq+1，
        # 有人插队时 assistant 按真实时间排在后面——这是正确的聊天记录顺序。
        seq=_next_seq(db, conv.id),
        role="assistant", content=reply_text, model_name=result.model,
        created_at=replied_at,
    )
    db.add(assistant_msg)
    db.flush()

    # T1/T2：在 assistant message 拿到 id 之后、同一事务提交之前写一行 trace。
    # 写失败由服务层吞掉并 warning；绝不改变这次回复。
    ai_trace_service.record_trace(
        db,
        family_id=family_id, child_id=child.id, conversation_id=conv.id,
        user_message_id=user_msg.id, assistant_message_id=assistant_msg.id,
        source="text", provider=getattr(provider, "name", ""),
        model=result.model, params={
            "temperature": settings.ai_temperature,
            "max_tokens": settings.ai_max_tokens,
            "thinking": False,
        },
        system_prompt=system_prompt,
        history=[{"role": m.role, "content": m.content, "seq": m.seq} for m in history],
        blocks=_trace_blocks(
            child, decision, remembered,
            _assessment_context(db, child, item_no=item_no, user_text=payload.content)),
        decision=_trace_decision(decision),
        raw_content=(result.raw_content if result.raw_content is not None else result.content),
        clean_content=reply_text,
        finish_reason=result.finish_reason,
        usage={"input_tokens": result.input_tokens, "output_tokens": result.output_tokens},
        validation=_validation_trace(check, regenerated=regenerated),
        thinking=False,
    )

    if expected_version is not None:
        # 另一个请求可能在模型调用期间置了 cancel_requested；当前 Session 里的
        # row 是旧快照，先 refresh 再收尾。P2-2：当前调用结束，不再发第二次模型调用，
        # 状态收成 none，而不是继续 awaiting 或卡在 processing。
        db.refresh(row)
        if row.cancel_requested:
            teaching_service.finish_none(
                db, row, owner, expected_version, assistant_seq=assistant_msg.seq)
        elif decision.mode == "guided" and check is not None and check.ok:
            if check.confirmed_by_child or (check.payload or {}).get("done"):
                teaching_service.finish_none(
                    db, row, owner, expected_version, assistant_seq=assistant_msg.seq)
            elif (check.payload or {}).get("ask"):
                teaching_service.finish_awaiting(
                    db, row, owner, expected_version,
                    question=(check.payload or {}).get("ask") or "",
                    assistant_seq=assistant_msg.seq, decision=decision)
            else:
                teaching_service.finish_retryable(
                    db, row, owner, expected_version,
                    assistant_seq=assistant_msg.seq,
                    child_answer=(payload.content if decision.role == "answer" else None))
        elif decision.mode == "guided":
            teaching_service.finish_retryable(
                db, row, owner, expected_version,
                assistant_seq=assistant_msg.seq,
                child_answer=(payload.content if decision.role == "answer" else None))
        else:
            teaching_service.finish_none(
                db, row, owner, expected_version, assistant_seq=assistant_msg.seq)

    db.commit()
    db.refresh(assistant_msg)

    # 自动提炼记忆候选（只入库为 pending，进不进聊天要人审核）
    if settings.auto_memory_proposal:
        background.add_task(_auto_propose, user_msg.id)

    return ChatResponse(
        conversation_id=str(conv.id),
        user_message=_msg_response(user_msg),
        assistant_message=_msg_response(assistant_msg),
        ai_error=None,
    )
