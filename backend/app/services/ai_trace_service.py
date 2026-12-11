"""T1/T2 trace 写入与清理（best effort）。

- 默认 `AI_TRACE_ENABLED=false`，生产不落盘；
- 一行 = 一次模型调用，T1 请求字段与 T2 原始响应字段在同一行；
- 保留 7 天，过期硬删；
- 任何写入失败只记 warning，绝不阻断聊天。
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.trace import AiTrace

logger = logging.getLogger(__name__)
TRACE_TTL = timedelta(days=7)


def trace_enabled() -> bool:
    return bool(settings.ai_trace_enabled)


def purge_expired(db: Session) -> int:
    """删除过期 trace；返回删除行数（失败返回 0，不抛）。"""
    try:
        now = datetime.now(timezone.utc)
        with db.begin_nested():
            result = db.execute(delete(AiTrace).where(AiTrace.expires_at <= now))
        return int(result.rowcount or 0)
    except Exception:                       # noqa: BLE001
        logger.warning("清理过期 AI trace 失败", exc_info=True)
        return 0


def record_trace(db: Session, **fields) -> uuid.UUID | None:
    """写一行 trace；未开启或写失败都返回 None，不影响调用方事务。"""
    if not trace_enabled():
        return None
    # 每次开启 trace 时顺手清一次 7 天前的行；不另起定时任务。
    purge_expired(db)
    now = datetime.now(timezone.utc)
    trace_id = fields.pop("trace_id", None) or uuid.uuid4()
    try:
        row = AiTrace(
            trace_id=trace_id,
            created_at=now,
            expires_at=now + TRACE_TTL,
            family_id=fields.get("family_id"),
            child_id=fields.get("child_id"),
            conversation_id=fields.get("conversation_id"),
            user_message_id=fields.get("user_message_id"),
            assistant_message_id=fields.get("assistant_message_id"),
            source=fields.get("source") or "text",
            provider=fields.get("provider") or "",
            model=fields.get("model") or "",
            params=fields.get("params") or {},
            system_prompt=fields.get("system_prompt") or "",
            history=fields.get("history") or [],
            blocks=fields.get("blocks") or {},
            decision=fields.get("decision") or {},
            raw_content=fields.get("raw_content"),
            clean_content=fields.get("clean_content"),
            finish_reason=fields.get("finish_reason"),
            usage=fields.get("usage") or {},
            validation=fields.get("validation") or {},
            thinking=bool(fields.get("thinking")),
        )
        with db.begin_nested():
            db.add(row)
            db.flush()
        return trace_id
    except Exception:                       # noqa: BLE001
        logger.warning("写 AI trace 失败（聊天继续）", exc_info=True)
        return None
