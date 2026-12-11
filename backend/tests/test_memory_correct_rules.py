"""纠正的两条 P0 回归：并发只允许一个成功；人工纠正也要过基础规则。"""
import uuid

from sqlalchemy import select

from app.models.memory import MemoryEvent
from app.services import memory_service
from tests.conftest import auth, create_child, register


def _accepted_memory(client, token, child_id):
    """直接造一条 accepted 记忆（走服务层规则，避免依赖模型）。"""
    from app.models.conversation import Message
    from app.core.database import get_db  # noqa: F401  （仅说明依赖来源）

    conv = client.post(f"/api/v1/children/{child_id}/conversations",
                       headers=auth(token), json={}).json()["id"]
    client.post(f"/api/v1/conversations/{conv}/messages",
                headers=auth(token), json={"content": "我在学分数"})
    msgs = client.get(f"/api/v1/conversations/{conv}/messages", headers=auth(token)).json()
    return [m for m in msgs if m["role"] == "user"][-1]["id"]


def test_correct_rejects_label_and_pii(client, db, monkeypatch):
    """人工纠正不能把孩子评价成「粗心」，也不能塞手机号。"""
    import app.api.v1.chat as chat_mod
    import app.api.v1.memories as mem_mod
    from app.ai.base import ChatResult

    class P:
        name = "fake"

        async def chat(self, messages, **_):
            return ChatResult(content="好", model="fake")

    async def fake_extract(provider, message):
        return [{"category": "fact", "content": "孩子在学分数",
                 "quote": "我在学分数", "confidence": 0.9}], None

    monkeypatch.setattr(chat_mod, "get_provider", lambda: P())
    monkeypatch.setattr(mem_mod, "get_provider", lambda: P())
    monkeypatch.setattr(mem_mod.memory_service, "extract_proposals_async", fake_extract)

    token = register(client, email="corr-rules@example.com")
    child_id = create_child(client, token, "纠错规则").json()["id"]
    msg_id = _accepted_memory(client, token, child_id)

    prop = client.post(f"/api/v1/children/{child_id}/messages/{msg_id}/memory-proposals",
                       headers=auth(token)).json()
    mem_id = prop["saved"][0]["id"]
    client.post(f"/api/v1/memories/{mem_id}/review",
                headers=auth(token), json={"decision": "accept"})

    bad1 = client.post(f"/api/v1/memories/{mem_id}/correct",
                       headers=auth(token), json={"content": "孩子很粗心"})
    assert bad1.status_code == 409, bad1.text

    bad2 = client.post(f"/api/v1/memories/{mem_id}/correct",
                       headers=auth(token), json={"content": "孩子电话是13800138000"})
    assert bad2.status_code == 409, bad2.text

    good = client.post(f"/api/v1/memories/{mem_id}/correct",
                       headers=auth(token), json={"content": "孩子最近在补分数"})
    assert good.status_code == 200, good.text


def test_correct_twice_only_one_wins(client, db, monkeypatch):
    """第二次纠正（旧记忆已 superseded）必须失败，不能留下两条有效记忆。"""
    import app.api.v1.chat as chat_mod
    import app.api.v1.memories as mem_mod
    from app.ai.base import ChatResult

    class P:
        name = "fake"

        async def chat(self, messages, **_):
            return ChatResult(content="好", model="fake")

    async def fake_extract(provider, message):
        return [{"category": "fact", "content": "孩子在学分数",
                 "quote": "我在学分数", "confidence": 0.9}], None

    monkeypatch.setattr(chat_mod, "get_provider", lambda: P())
    monkeypatch.setattr(mem_mod, "get_provider", lambda: P())
    monkeypatch.setattr(mem_mod.memory_service, "extract_proposals_async", fake_extract)

    token = register(client, email="corr-twice@example.com")
    child_id = create_child(client, token, "纠错并发").json()["id"]
    msg_id = _accepted_memory(client, token, child_id)
    prop = client.post(f"/api/v1/children/{child_id}/messages/{msg_id}/memory-proposals",
                       headers=auth(token)).json()
    mem_id = prop["saved"][0]["id"]
    client.post(f"/api/v1/memories/{mem_id}/review",
                headers=auth(token), json={"decision": "accept"})

    first = client.post(f"/api/v1/memories/{mem_id}/correct",
                        headers=auth(token), json={"content": "孩子最近在补分数"})
    assert first.status_code == 200
    second = client.post(f"/api/v1/memories/{mem_id}/correct",
                         headers=auth(token), json={"content": "孩子最近在补几何"})
    assert second.status_code == 409, second.text

    db.expire_all()
    old = db.get(MemoryEvent, uuid.UUID(mem_id))
    assert old.status == "superseded"
    accepted = db.scalars(select(MemoryEvent).where(MemoryEvent.status == "accepted")).all()
    assert len([m for m in accepted if m.child_id == old.child_id]) == 1
