"""证据链（v1.5）：provenance_type / 人工 confidence 置空 / corrected_from。

覆盖：
- 模型提案 → provenance_type=model，confidence 保留；
- 人工纠正 → 新记忆 provenance_type=manual、confidence=NULL、corrected_from 指向旧记忆；
- API 列表能读出这两个字段，顺着 corrected_from 能找回旧记忆。
"""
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


def _create_memory(client, token, child_id, monkeypatch, **proposal):
    _patch(monkeypatch, [proposal])
    msg_id = _user_message(client, token, child_id, proposal["quote"])
    prop = client.post(f"/api/v1/children/{child_id}/messages/{msg_id}/memory-proposals",
                       headers=auth(token)).json()
    assert prop["saved"], prop
    return prop["saved"][0]["id"]


def test_model_proposal_keeps_confidence(client, db, monkeypatch):
    token = register(client, email="evidence-model@example.com")
    child_id = create_child(client, token, "证据链-模型").json()["id"]
    memory_id = _create_memory(client, token, child_id, monkeypatch,
                               category="fact", content="孩子在学分数",
                               quote="我在学分数", confidence=0.7)

    db.expire_all()
    row = db.get(MemoryEvent, uuid.UUID(memory_id))
    assert row.provenance_type == "model"
    assert float(row.confidence) == 0.7
    assert row.corrected_from is None


def test_manual_correction_has_evidence_chain(client, db, monkeypatch):
    token = register(client, email="evidence-manual@example.com")
    child_id = create_child(client, token, "证据链-人工").json()["id"]
    memory_id = _create_memory(client, token, child_id, monkeypatch,
                               category="fact", content="孩子在学分数",
                               quote="我在学分数", confidence=0.9)
    assert client.post(f"/api/v1/memories/{memory_id}/review",
                       headers=auth(token), json={"decision": "accept"}).status_code == 200

    r = client.post(f"/api/v1/memories/{memory_id}/correct",
                    headers=auth(token), json={"content": "孩子最近在补分数"})
    assert r.status_code == 200, r.text
    new_id = r.json()["new_memory_id"]

    db.expire_all()
    old = db.get(MemoryEvent, uuid.UUID(memory_id))
    new = db.get(MemoryEvent, uuid.UUID(new_id))
    assert new.provenance_type == "manual"
    assert new.confidence is None                 # 人工没有「模型置信度」
    assert str(new.corrected_from) == str(old.id)  # 正向指向被纠正的旧记忆
    assert str(old.superseded_by) == str(new.id)

    # API 列表把证据链字段一起吐出来
    accepted = client.get(f"/api/v1/children/{child_id}/memories?status=accepted",
                          headers=auth(token)).json()
    item = next(m for m in accepted if m["id"] == new_id)
    assert item["provenance_type"] == "manual"
    assert item["confidence"] is None
    assert item["corrected_from"] == memory_id


def test_correct_manual_again_chains_further(client, db, monkeypatch):
    """纠正过的记忆还能再纠一次，链条变成 A ← B ← C，每环都指得回去。"""
    token = register(client, email="evidence-chain@example.com")
    child_id = create_child(client, token, "证据链-两跳").json()["id"]
    first_id = _create_memory(client, token, child_id, monkeypatch,
                              category="interest", content="孩子对天文感兴趣",
                              quote="我最近老看星星", confidence=0.8)
    client.post(f"/api/v1/memories/{first_id}/review",
                headers=auth(token), json={"decision": "accept"})

    second = client.post(f"/api/v1/memories/{first_id}/correct",
                         headers=auth(token), json={"content": "孩子对星空感兴趣"}).json()
    second_id = second["new_memory_id"]
    third = client.post(f"/api/v1/memories/{second_id}/correct",
                        headers=auth(token), json={"content": "孩子喜欢观察夜空"}).json()
    third_id = third["new_memory_id"]

    db.expire_all()
    b = db.get(MemoryEvent, uuid.UUID(second_id))
    c = db.get(MemoryEvent, uuid.UUID(third_id))
    assert b.provenance_type == "manual" and c.provenance_type == "manual"
    assert str(c.corrected_from) == str(b.id)
    assert str(b.corrected_from) == first_id
    # 每一跳的旧记忆都指向下一跳
    assert str(b.superseded_by) == str(c.id)
