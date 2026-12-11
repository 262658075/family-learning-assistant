"""教学状态机的持久化部分（W3/W4 前置）。

只做「取状态、过期、开始、收尾、排队」；判断意图在 `ai.teaching_intent`，
判断回复是否泄露在 `ai.teaching_output`。状态机四个值：

- `none`：没有等待中的教学对话；
- `awaiting_answer`：问出去了，等孩子回答（30 分钟硬上限）；
- `processing`：模型正在生成（2 分钟租约，租约内只允许一个 owner）；
- `retryable`：这一轮失败/被拦，允许重试（10 分钟，最多 2 次）。

所有写回都检查 `processing_owner` 和 `version`；租约丢了就只记日志，不覆盖
另一个请求已经推进过的状态。
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai.teaching_intent import TeachingDecision, resolve_teaching_intent, state_dict
from app.models.conversation import Conversation
from app.models.teaching import ConversationTeachingState

logger = logging.getLogger(__name__)

AWAITING_TTL = timedelta(minutes=30)
PROCESSING_LEASE = timedelta(minutes=2)
RETRYABLE_TTL = timedelta(minutes=10)
MAX_FAILURES = 2
MAX_QUEUE = 3


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    """SQLite 取回来是 naive；统一按 UTC 解释后再比较。"""
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def get_state(db: Session, conversation_id: uuid.UUID) -> ConversationTeachingState | None:
    return db.get(ConversationTeachingState, conversation_id)


def get_or_create(db: Session, conv: Conversation) -> ConversationTeachingState:
    row = get_state(db, conv.id)
    if row is not None:
        return row
    row = ConversationTeachingState(
        conversation_id=conv.id, family_id=conv.family_id, child_id=conv.child_id,
        state="none", queue=[], version=0, failure_count=0,
    )
    db.add(row)
    db.flush()
    return row


def lock_state(db: Session, conv: Conversation) -> ConversationTeachingState:
    """锁住这段会话的教学状态行；没有就先建再锁。"""
    row = db.execute(
        select(ConversationTeachingState)
        .where(ConversationTeachingState.conversation_id == conv.id)
        .with_for_update()
    ).scalars().first()
    if row is None:
        row = get_or_create(db, conv)
        # SQLite 不支持 SELECT ... FOR UPDATE；新建行本来就在当前事务里
        db.execute(
            select(ConversationTeachingState)
            .where(ConversationTeachingState.conversation_id == conv.id)
            .with_for_update()
        ).scalars().first()
    return row


def expire(db: Session, row: ConversationTeachingState, now: datetime | None = None) -> None:
    """把超时的状态收掉；任何读取前都先跑一次。"""
    now = now or utcnow()
    if row.state == "awaiting_answer":
        expires = _aware(row.expires_at)
        if expires is not None and expires <= now:
            row.state = "none"
            row.last_question = None
            row.pending_answer_seq = None
            row.expires_at = None
            row.version += 1
    elif row.state == "processing":
        lease = _aware(row.processing_lease_expires_at)
        if lease is not None and lease <= now:
            row.state = "retryable"
            row.processing_owner = None
            row.processing_started_at = None
            row.processing_lease_expires_at = None
            row.failure_count = (row.failure_count or 0) + 1
            row.expires_at = now + RETRYABLE_TTL
            row.version += 1
    elif row.state == "retryable":
        expires = _aware(row.expires_at)
        if expires is not None and expires <= now:
            row.state = "none"
            row.expires_at = None
            row.version += 1
    db.flush()


def resolve_in_state(db: Session, row: ConversationTeachingState, text: str,
                     source: str, **kwargs) -> TeachingDecision:
    """W2-5：一次锁内只调一次 resolver。"""
    expire(db, row)
    return resolve_teaching_intent(text, state_dict(row), source, **kwargs)


def processing_is_active(row: ConversationTeachingState, now: datetime | None = None) -> bool:
    if row.state != "processing" or not row.processing_owner:
        return False
    lease = _aware(row.processing_lease_expires_at)
    return lease is None or lease > (now or utcnow())


def queue_message(db: Session, row: ConversationTeachingState, message_id, seq: int,
                  text: str) -> bool:
    """排队最多 3 条；返回 False 表示队列已满。"""
    queue = list(row.queue or [])
    if len(queue) >= MAX_QUEUE:
        return False
    queue.append({"message_id": str(message_id), "seq": int(seq), "text": text})
    row.queue = queue
    # 排队只改附属字段，不是一次状态推进，不能 bump `version`。
    # 否则正在生成的 owner 收尾时 CAS 必然失败，状态会卡在 `processing`
    # 直到 2 分钟租约过期——PG 并发首轮实测踩到过。
    db.flush()
    return True


def begin_processing(db: Session, row: ConversationTeachingState, owner: str,
                     user_seq: int, decision: TeachingDecision, *, now: datetime | None = None
                     ) -> int:
    """把状态推到 processing 并返回本次 version（收尾时用它做 CAS）。"""
    now = now or utcnow()
    expire(db, row, now)
    row.state = "processing"
    row.processing_owner = owner
    row.processing_started_at = now
    row.processing_lease_expires_at = now + PROCESSING_LEASE
    row.pending_answer_seq = user_seq if decision.role == "answer" else None
    if decision.problem_id:
        row.problem_id = decision.problem_id
    if decision.topic:
        row.topic = decision.topic
    if decision.concept:
        row.concept = decision.concept
    row.cancel_requested = False
    row.version += 1
    db.flush()
    return row.version


def _locked_version(db: Session, row: ConversationTeachingState, owner: str,
                    expected_version: int) -> ConversationTeachingState | None:
    fresh = db.execute(
        select(ConversationTeachingState)
        .where(ConversationTeachingState.conversation_id == row.conversation_id)
        .with_for_update()
    ).scalars().first()
    if fresh is None:
        return None
    if fresh.processing_owner != owner or fresh.version != expected_version:
        logger.warning("教学状态收尾时租约/版本已变，放弃写回 conversation=%s",
                       row.conversation_id)
        return None
    return fresh


def finish_none(db: Session, row: ConversationTeachingState, owner: str,
                expected_version: int, *, assistant_seq: int | None = None) -> bool:
    fresh = _locked_version(db, row, owner, expected_version)
    if fresh is None:
        return False
    fresh.state = "none"
    fresh.processing_owner = None
    fresh.processing_started_at = None
    fresh.processing_lease_expires_at = None
    fresh.pending_answer_seq = None
    fresh.last_question = None
    fresh.last_question_seq = assistant_seq
    fresh.expires_at = None
    fresh.failure_count = 0
    fresh.cancel_requested = False
    fresh.version += 1
    db.flush()
    return True


def finish_awaiting(db: Session, row: ConversationTeachingState, owner: str,
                    expected_version: int, *, question: str, assistant_seq: int,
                    decision: TeachingDecision, now: datetime | None = None) -> bool:
    fresh = _locked_version(db, row, owner, expected_version)
    if fresh is None:
        return False
    now = now or utcnow()
    fresh.state = "awaiting_answer"
    fresh.processing_owner = None
    fresh.processing_started_at = None
    fresh.processing_lease_expires_at = None
    fresh.last_question = question
    fresh.last_question_seq = assistant_seq
    fresh.expires_at = now + AWAITING_TTL
    fresh.failure_count = 0
    fresh.cancel_requested = False
    if decision.problem_id:
        fresh.problem_id = decision.problem_id
    if decision.topic:
        fresh.topic = decision.topic
    if decision.concept:
        fresh.concept = decision.concept
    fresh.version += 1
    db.flush()
    return True


def finish_retryable(db: Session, row: ConversationTeachingState, owner: str,
                     expected_version: int, *, assistant_seq: int | None = None,
                     child_answer: str | None = None, now: datetime | None = None) -> bool:
    """失败/被拦：可重试；连续两次失败就回到 none，不让状态永久卡住。"""
    fresh = _locked_version(db, row, owner, expected_version)
    if fresh is None:
        return False
    now = now or utcnow()
    failures = (fresh.failure_count or 0) + 1
    fresh.failure_count = failures
    fresh.processing_owner = None
    fresh.processing_started_at = None
    fresh.processing_lease_expires_at = None
    fresh.last_question_seq = assistant_seq
    if child_answer:
        fresh.last_child_answer = child_answer[:500]
    if failures >= MAX_FAILURES:
        fresh.state = "none"
        fresh.expires_at = None
    else:
        fresh.state = "retryable"
        fresh.expires_at = now + RETRYABLE_TTL
    fresh.version += 1
    db.flush()
    return True


def request_cancel(db: Session, row: ConversationTeachingState) -> None:
    """P2-2：`stop/switch` 只置取消位（调用方已持行锁），不抢当前 owner。

    这里不能 bump `version`：取消位是给当前 owner 的信号，不是一次状态推进。
    bump 会让 owner 收尾 CAS 失败，状态卡在 `processing`。owner 在模型返回后
    refresh 这一行，看到 `cancel_requested` 就把状态收成 `none`（不再发起
    第二次模型调用）。
    """
    row.cancel_requested = True
    db.flush()


def cancel_processing(db: Session, row: ConversationTeachingState, owner: str,
                      expected_version: int) -> None:
    """当前 owner 自己收尾时清掉取消位。"""
    fresh = _locked_version(db, row, owner, expected_version)
    if fresh is None:
        return
    fresh.cancel_requested = False
    fresh.version += 1
    db.flush()


def reset(db: Session, row: ConversationTeachingState) -> None:
    row.state = "none"
    row.topic = None
    row.problem_id = None
    row.concept = None
    row.last_question = None
    row.last_question_seq = None
    row.pending_answer_seq = None
    row.last_child_answer = None
    row.processing_owner = None
    row.processing_started_at = None
    row.processing_lease_expires_at = None
    row.cancel_requested = False
    row.expires_at = None
    row.failure_count = 0
    row.queue = []
    row.version += 1
    db.flush()
