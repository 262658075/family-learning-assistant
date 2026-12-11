"""纠正流程：人工确认「这条记错了」，旧作废、新生效。"""
import uuid

from app.ai.base import ChatResult
from app.models.memory import MemoryEvent
from tests.conftest import auth, create_child, register


class FakeProvider:
    name = "fake"

    async def chat(self, messages, **_):
        return ChatResult(content="好", model="fake")


def _patch(monkeypatch, proposals):
    import app.api.v1.chat as chat_mod
    import app.api.v1.memories as mem_mod

    async def fake_extract(provider, message):
        return proposals, None

    monkeypatch.setattr(chat_mod, "get_provider", lambda: FakeProvider())
    monkeypatch.setattr(mem_mod, "get_provider", lambda: FakeProvider())
    monkeypatch.setattr(mem_mod.memory_service, "extract_proposals_async", fake_extract)


def _user_message(client, token, child_id, text):
    conv = client.post(f"/api/v1/children/{child_id}/conversations",
                       headers=auth(token), json={}).json()["id"]
    client.post(f"/api/v1/conversations/{conv}/messages",
                headers=auth(token), json={"content": text})
    msgs = client.get(f"/api/v1/conversations/{conv}/messages", headers=auth(token)).json()
    return [m for m in msgs if m["role"] == "user"][-1]["id"]


def test_correct_replaces_old_memory(client, db, monkeypatch):
    _patch(monkeypatch, [{"category": "fact", "content": "孩子在学分数",
                          "quote": "我在学分数", "confidence": 0.9}])

    token = register(client, email="correct@example.com")
    child_id = create_child(client, token, "纠正测试").json()["id"]
    msg_id = _user_message(client, token, child_id, "我在学分数")

    prop = client.post(f"/api/v1/children/{child_id}/messages/{msg_id}/memory-proposals",
                       headers=auth(token)).json()
    memory_id = prop["saved"][0]["id"]
    assert client.post(f"/api/v1/memories/{memory_id}/review",
                       headers=auth(token), json={"decision": "accept"}).status_code == 200

    r = client.post(f"/api/v1/memories/{memory_id}/correct",
                    headers=auth(token), json={"content": "孩子最近在补分数"})
    assert r.status_code == 200, r.text
    assert r.json()["old_status"] == "superseded"

    db.expire_all()
    old = db.get(MemoryEvent, uuid.UUID(memory_id))
    new = db.get(MemoryEvent, uuid.UUID(r.json()["new_memory_id"]))
    assert old.status == "superseded"
    assert str(old.superseded_by) == str(new.id)
    assert new.status == "accepted"
    assert new.content == "孩子最近在补分数"

    accepted = client.get(f"/api/v1/children/{child_id}/memories?status=accepted",
                          headers=auth(token)).json()
    contents = [m["content"] for m in accepted]
    assert "孩子最近在补分数" in contents
    assert "孩子在学分数" not in contents


def test_cannot_correct_pending(client, db, monkeypatch):
    _patch(monkeypatch, [{"category": "interest", "content": "孩子对天文感兴趣",
                          "quote": "我喜欢看星星", "confidence": 0.8}])

    token = register(client, email="correct2@example.com")
    child_id = create_child(client, token, "纠正测试二").json()["id"]
    msg_id = _user_message(client, token, child_id, "我喜欢看星星")

    prop = client.post(f"/api/v1/children/{child_id}/messages/{msg_id}/memory-proposals",
                       headers=auth(token)).json()
    memory_id = prop["saved"][0]["id"]

    r = client.post(f"/api/v1/memories/{memory_id}/correct",
                    headers=auth(token), json={"content": "孩子喜欢看云"})
    assert r.status_code == 409
