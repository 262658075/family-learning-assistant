"""T1/T2 验收：prompt/raw trace、权限、7 天清理、写失败不阻断。"""
import logging
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

import app.services.ai_trace_service as trace_service
from app.ai.base import ChatResult
from app.core.config import settings
from app.models.child import ChildProfile
from app.models.family import Family
from app.models.trace import AiTrace
from app.models.access_audit import AccessAuditLog
from tests.conftest import auth, create_child, register


class RawProvider:
    name = "fake"

    def __init__(self):
        self.calls = []

    async def chat(self, messages, **kwargs):
        self.calls.append(messages)
        payload = (
            '  {"say": "先算 10 个 5，得到 50。", "ask": "再想想还剩几个 5？", '
            '"step_kind": "hint", "values_used": [50], '
            '"final_answer_included": false, "done": false}  '
        )
        return ChatResult(
            content=payload,
            model="fake-raw-model",
            input_tokens=11, output_tokens=7,
            raw_content=payload,
            finish_reason="length",
        )


def _setup(client, db):
    token = register(client, email="trace@example.com", family_name="Trace Family")
    resp = create_child(client, token, name="小迹")
    assert resp.status_code == 201, resp.text
    child = db.get(ChildProfile, uuid.UUID(resp.json()["id"]))
    headers = auth(token)
    conv = client.post(f"/api/v1/children/{child.id}/conversations",
                       headers=headers, json={})
    assert conv.status_code == 201, conv.text
    return token, headers, child, conv.json()["id"]


def test_text_trace_has_prompt_history_decision_and_raw(client, db, monkeypatch):
    monkeypatch.setattr(settings, "ai_trace_enabled", True)
    token, headers, child, conv_id = _setup(client, db)
    import app.api.v1.chat as chat
    provider = RawProvider()
    monkeypatch.setattr(chat, "get_provider", lambda: provider)

    resp = client.post(f"/api/v1/conversations/{conv_id}/messages",
                       headers=headers, json={"content": "11×5得多少？"})
    assert resp.status_code == 200, resp.text

    row = db.scalar(select(AiTrace).where(AiTrace.child_id == child.id))
    assert row is not None
    assert row.source == "text"
    assert row.provider == "fake"
    assert row.model == "fake-raw-model"
    assert len(row.system_prompt) > 1000
    assert row.history and row.history[-1]["content"] == "11×5得多少？"
    assert row.blocks["skill"] is True
    assert row.decision["mode"] == "guided"
    assert row.raw_content.startswith("  {")
    assert row.clean_content.startswith("先算 10 个 5")
    assert row.raw_content != row.clean_content
    assert row.finish_reason == "length"
    assert row.usage == {"input_tokens": 11, "output_tokens": 7}
    assert row.thinking is False
    # 7 天保留
    assert row.expires_at - row.created_at == timedelta(days=7)


def test_trace_read_requires_review_permission_and_audits(client, db, monkeypatch):
    monkeypatch.setattr(settings, "ai_trace_enabled", True)
    token, headers, child, conv_id = _setup(client, db)
    import app.api.v1.chat as chat
    provider = RawProvider()
    monkeypatch.setattr(chat, "get_provider", lambda: provider)
    assert client.post(f"/api/v1/conversations/{conv_id}/messages",
                       headers=headers, json={"content": "11×5得多少？"}).status_code == 200

    row = db.scalar(select(AiTrace).where(AiTrace.child_id == child.id))
    kid = client.post("/api/v1/auth/login",
                      json={"email": "小迹@kid.local", "password": "123456"})
    assert kid.status_code == 200, kid.text
    kid_headers = auth(kid.json()["access_token"])
    assert client.get(f"/api/v1/ai-traces/{row.trace_id}", headers=kid_headers).status_code == 403

    got = client.get(f"/api/v1/ai-traces/{row.trace_id}", headers=headers)
    assert got.status_code == 200, got.text
    assert got.json()["raw_content"].startswith("  {")
    audit = db.scalar(select(AccessAuditLog).where(
        AccessAuditLog.action == "read_ai_trace"))
    assert audit is not None and audit.target_id == row.trace_id


def test_trace_write_failure_does_not_block_chat(client, db, monkeypatch, caplog):
    monkeypatch.setattr(settings, "ai_trace_enabled", True)
    token, headers, child, conv_id = _setup(client, db)
    import app.api.v1.chat as chat
    provider = RawProvider()
    monkeypatch.setattr(chat, "get_provider", lambda: provider)

    def boom(*args, **kwargs):
        raise RuntimeError("trace table unavailable")

    monkeypatch.setattr(trace_service, "AiTrace", boom)
    with caplog.at_level(logging.WARNING):
        resp = client.post(f"/api/v1/conversations/{conv_id}/messages",
                           headers=headers, json={"content": "11×5得多少？"})
    assert resp.status_code == 200, resp.text
    assert "写 AI trace 失败" in caplog.text
    assert db.scalar(select(AiTrace).where(AiTrace.child_id == child.id)) is None


def test_expired_trace_is_hard_deleted(db):
    family = Family(name="过期 trace 测试家庭")
    db.add(family)
    db.flush()
    child = ChildProfile(family_id=family.id, display_name="小迹")
    db.add(child)
    db.flush()
    tid = uuid.uuid4()
    old = AiTrace(
        trace_id=tid, family_id=family.id, child_id=child.id,
        expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        created_at=datetime.now(timezone.utc) - timedelta(days=8),
    )
    db.add(old)
    db.commit()
    assert trace_service.purge_expired(db) >= 1
    db.commit()
    db.expire_all()
    assert db.scalar(select(AiTrace).where(AiTrace.trace_id == tid)) is None


def test_voice_trace_has_said_reply_and_no_audio(client, db, monkeypatch):
    monkeypatch.setattr(settings, "ai_trace_enabled", True)
    token, headers, child, conv_id = _setup(client, db)
    import app.api.v1.chat as chat
    import app.ai.omni as omni
    payload = (
        '{"say": "先算 10 个 5，得到 50。", "ask": "再想想还剩几个 5？", '
        '"step_kind": "hint", "values_used": [50], '
        '"final_answer_included": false, "done": false}'
    )
    monkeypatch.setattr(omni, "available", lambda: True)

    async def transcribe(audio, **kwargs):
        return "11×5得多少？"

    async def reply(audio, **kwargs):
        return {"said": "11×5得多少？", "reply": payload}

    monkeypatch.setattr(omni, "transcribe_only", transcribe)
    monkeypatch.setattr(omni, "voice_reply", reply)

    resp = client.post(
        f"/api/v1/children/{child.id}/voice-chat", headers=headers,
        files={"file": ("voice.webm", b"fake-audio-bytes", "audio/webm")},
        data={"conversation_id": conv_id, "thinking": "false"})
    assert resp.status_code == 200, resp.text
    row = db.scalar(select(AiTrace).where(AiTrace.child_id == child.id))
    assert row is not None
    assert row.source == "omni"
    assert row.decision["heard"] == "11×5得多少？"
    assert row.raw_content == payload
    assert row.clean_content.startswith("先算 10 个 5")
    assert row.thinking is False
    # 原始音频不进 trace：没有任何列能装下 fake-audio-bytes。
    assert "fake-audio-bytes" not in repr(row.__dict__)
