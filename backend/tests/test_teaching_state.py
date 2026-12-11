"""W3 状态机单元验收：TTL、CAS/租约、队列上限、两次失败回收。"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.ai.teaching_intent import TeachingDecision
from app.models.conversation import Conversation
from app.services import teaching_service as svc
from tests.conftest import auth, create_child, register


def _conv(client, db):
    token = register(client, email=f"state-{uuid.uuid4().hex[:8]}@example.com",
                     family_name="State Family")
    resp = create_child(client, token, name="小态")
    assert resp.status_code == 201, resp.text
    child_id = uuid.UUID(resp.json()["id"])
    headers = auth(token)
    c = client.post(f"/api/v1/children/{child_id}/conversations",
                    headers=headers, json={})
    assert c.status_code == 201, c.text
    conv = db.get(Conversation, uuid.UUID(c.json()["id"]))
    row = svc.get_or_create(db, conv)
    db.commit()
    return conv, row


def _decision(role="answer", problem_id="expr:9+8"):
    return TeachingDecision(
        mode="guided", domain="math_problem", reason="test", topic="进位加法",
        problem_id=problem_id, role=role, source="text")


def test_awaiting_answer_expires_after_30_minutes(client, db):
    _conv_obj, row = _conv(client, db)
    row.state = "awaiting_answer"
    row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    old_version = row.version
    svc.expire(db, row)
    assert row.state == "none"
    assert row.expires_at is None
    assert row.version == old_version + 1


def test_processing_lease_expiry_becomes_retryable(client, db):
    _conv_obj, row = _conv(client, db)
    row.state = "processing"
    row.processing_owner = "owner-a"
    row.processing_lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    svc.expire(db, row)
    assert row.state == "retryable"
    assert row.processing_owner is None
    assert row.failure_count == 1


def test_version_cas_rejects_stale_finish(client, db):
    _conv_obj, row = _conv(client, db)
    owner = "owner-a"
    version = svc.begin_processing(db, row, owner, 1, _decision(), now=svc.utcnow())
    assert version > 0
    # 另一个推进者把 version 改了（模拟第二次请求/取消）
    row.version += 1
    assert svc.finish_awaiting(
        db, row, owner, version, question="下一步呢？", assistant_seq=2,
        decision=_decision()) is False
    assert row.state == "processing"


def test_wrong_owner_cannot_finish(client, db):
    _conv_obj, row = _conv(client, db)
    version = svc.begin_processing(db, row, "owner-a", 1, _decision())
    assert svc.finish_none(db, row, "owner-b", version) is False


def test_queue_caps_at_three(client, db):
    _conv_obj, row = _conv(client, db)
    ids = [uuid.uuid4() for _ in range(4)]
    assert svc.queue_message(db, row, ids[0], 1, "一") is True
    assert svc.queue_message(db, row, ids[1], 2, "二") is True
    assert svc.queue_message(db, row, ids[2], 3, "三") is True
    assert svc.queue_message(db, row, ids[3], 4, "四") is False
    assert len(row.queue) == svc.MAX_QUEUE


def test_two_failures_return_to_none(client, db):
    _conv_obj, row = _conv(client, db)
    version = svc.begin_processing(db, row, "owner-a", 1, _decision())
    assert svc.finish_retryable(db, row, "owner-a", version, child_answer="55")
    assert row.state == "retryable"
    # 重试一次：重新进入 processing（version 已变）
    version2 = svc.begin_processing(db, row, "owner-b", 2, _decision())
    assert svc.finish_retryable(db, row, "owner-b", version2, child_answer="56")
    assert row.state == "none"
    assert row.failure_count == svc.MAX_FAILURES
