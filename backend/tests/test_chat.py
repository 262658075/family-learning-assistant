"""聊天：会话隔离、消息只追加、模型失败不丢消息。"""
import uuid

import pytest
from sqlalchemy import select

from app.ai.base import AIError, ChatResult
from app.ai import router as ai_router
from app.models.conversation import Message
from app.models.family import Family, FamilyMember
from app.models.user import User
from tests.conftest import auth, create_child, register


class FakeProvider:
    name = "fake"

    def __init__(self, reply="我在的，你接着说。", error=None):
        self.reply = reply
        self.error = error
        self.calls = []

    async def chat(self, messages, *, temperature=0.6, max_tokens=800):
        self.calls.append(messages)
        if self.error:
            raise self.error
        return ChatResult(content=self.reply, model="fake-model")


@pytest.fixture()
def fake_ai(monkeypatch):
    provider = FakeProvider()
    monkeypatch.setattr(ai_router, "_provider", provider)
    monkeypatch.setattr("app.api.v1.chat.get_provider", lambda: provider)
    return provider


def _make_child(client, token, name="小明"):
    resp = create_child(client, token, name)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _new_conversation(client, token, child_id):
    resp = client.post(f"/api/v1/children/{child_id}/conversations",
                       headers=auth(token), json={})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def test_conversation_and_messages_persist(client, fake_ai):
    token = register(client, email="chat@example.com")
    child_id = _make_child(client, token)
    conv_id = _new_conversation(client, token, child_id)

    resp = client.post(f"/api/v1/conversations/{conv_id}/messages",
                       headers=auth(token), json={"content": "为什么除以二分之一等于乘以二？"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["assistant_message"]["content"] == "我在的，你接着说。"
    assert body["assistant_message"]["model_name"] == "fake-model"

    history = client.get(f"/api/v1/conversations/{conv_id}/messages", headers=auth(token)).json()
    assert [m["role"] for m in history] == ["user", "assistant"]
    assert history[0]["content"] == "为什么除以二分之一等于乘以二？"


def test_model_failure_keeps_user_message(client, monkeypatch):
    provider = FakeProvider(error=AIError("模型密钥无效或没有权限", kind="auth"))
    monkeypatch.setattr("app.api.v1.chat.get_provider", lambda: provider)

    token = register(client, email="fail@example.com")
    child_id = _make_child(client, token)
    conv_id = _new_conversation(client, token, child_id)

    resp = client.post(f"/api/v1/conversations/{conv_id}/messages",
                       headers=auth(token), json={"content": "你好"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["assistant_message"] is None
    assert "密钥" in body["ai_error"]

    # 用户那句话必须还在
    history = client.get(f"/api/v1/conversations/{conv_id}/messages", headers=auth(token)).json()
    assert len(history) == 1 and history[0]["role"] == "user"


def test_other_family_cannot_touch_conversation(client, fake_ai, db):
    token_a = register(client, email="a3@example.com", family_name="A3")
    token_b = register(client, email="b3@example.com", family_name="B3")
    child_a = _make_child(client, token_a, "A孩子")
    conv_a = _new_conversation(client, token_a, child_a)

    # B 拿 A 的会话编号发消息 → 404（不暴露「存在但没权限」）
    resp = client.post(f"/api/v1/conversations/{conv_a}/messages",
                       headers=auth(token_b), json={"content": "偷看"})
    assert resp.status_code == 404

    assert client.get(f"/api/v1/conversations/{conv_a}/messages", headers=auth(token_b)).status_code == 404

    # B 拿 A 的孩子编号开会话 → 404
    assert client.post(f"/api/v1/children/{child_a}/conversations",
                       headers=auth(token_b), json={}).status_code == 404


def test_unknown_conversation_is_404(client, fake_ai):
    token = register(client, email="404@example.com")
    fake_id = uuid.uuid4()
    resp = client.post(f"/api/v1/conversations/{fake_id}/messages",
                       headers=auth(token), json={"content": "hi"})
    assert resp.status_code == 404


def test_messages_are_append_only_no_write_endpoints():
    from app.main import app
    methods = {}
    for route in app.routes:
        path = getattr(route, "path", "")
        if "messages" in path:
            methods[path] = sorted(getattr(route, "methods", []) or [])
    for path, allowed in methods.items():
        assert "PATCH" not in allowed, f"{path} 不该有 PATCH"
        assert "DELETE" not in allowed, f"{path} 不该有 DELETE"
        assert "PUT" not in allowed, f"{path} 不该有 PUT"


def test_history_is_capped_by_settings(client, fake_ai, monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "ai_history_limit", 3)

    token = register(client, email="cap@example.com")
    child_id = _make_child(client, token)
    conv_id = _new_conversation(client, token, child_id)

    for i in range(4):
        client.post(f"/api/v1/conversations/{conv_id}/messages",
                    headers=auth(token), json={"content": f"第{i}句"})

    last_call = fake_ai.calls[-1]
    # system 1 条 + 最多 3 条历史
    assert len(last_call) <= 4
    assert last_call[0].role == "system"


def test_conversation_listed_per_child(client, fake_ai):
    token = register(client, email="list@example.com")
    child_1 = _make_child(client, token, "甲")
    child_2 = _make_child(client, token, "乙")
    _new_conversation(client, token, child_1)

    assert len(client.get(f"/api/v1/children/{child_1}/conversations", headers=auth(token)).json()) == 1
    assert client.get(f"/api/v1/children/{child_2}/conversations", headers=auth(token)).json() == []
