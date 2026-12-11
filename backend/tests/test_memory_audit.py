"""记忆审核/纠正的审计：成功与被拒都留痕，审计写不进去就整体回滚（失败关闭）。

口径与读聊天一致（tests/test_access_audit.py）：
- 成功 → result=success，带 authorization_basis（凭什么权限改的）；
- 被拒（403）→ result=denied，同样留痕；
- 404 不记（避免泄露记忆是否存在）、409 不记（状态冲突，数据没变）；
- 审计里不出现记忆正文。
"""
import uuid

import pytest
from sqlalchemy import select

from app.ai.base import ChatResult
from app.models.access_audit import AccessAuditLog
from app.models.family import FamilyMember
from app.models.memory import MemoryEvent
from app.models.user import User
from tests.conftest import auth, create_child, register

PWD = "LocalOnly-ChangeThis123!"
BASES = {"grant", "self_grant", "manual", "child_self"}


def _kid(client, token, name="审计记忆"):
    return create_child(client, token, name).json()["id"]


def _say(client, token, child_id, text):
    conv = client.post(f"/api/v1/children/{child_id}/conversations",
                       headers=auth(token), json={}).json()["id"]
    client.post(f"/api/v1/conversations/{conv}/messages",
                headers=auth(token), json={"content": text})
    msgs = client.get(f"/api/v1/conversations/{conv}/messages", headers=auth(token)).json()
    return [m for m in msgs if m["role"] == "user"][-1]["id"]


@pytest.fixture()
def proposer(monkeypatch):
    """假的提案器：直接给定要返回的 JSON。"""
    state = {"raw": "[]", "error": None}

    class P:
        name = "fake"

        async def chat(self, messages, *, temperature=0.6, max_tokens=800):
            if state["error"]:
                raise state["error"]
            return ChatResult(content=state["raw"], model="fake-model")

    import app.api.v1.memories as mem_mod
    monkeypatch.setattr(mem_mod, "get_provider", lambda: P())
    return state


def _pending_memory(client, token, child_id, proposer, *, content="孩子在学分数",
                    quote="通分老是搞错"):
    msg_id = _say(client, token, child_id, "我在学分数，通分老是搞错")
    proposer["raw"] = ('[{"category":"fact","content":"%s",'
                       '"quote":"%s","confidence":0.8}]' % (content, quote))
    saved = client.post(f"/api/v1/children/{child_id}/messages/{msg_id}/memory-proposals",
                        headers=auth(token))
    assert saved.status_code == 200, saved.text
    rows = client.get(f"/api/v1/children/{child_id}/memories?status=pending",
                      headers=auth(token)).json()
    return rows[0]["id"]


def _accepted_memory(client, token, child_id, proposer):
    mem_id = _pending_memory(client, token, child_id, proposer)
    r = client.post(f"/api/v1/memories/{mem_id}/review", headers=auth(token),
                    json={"decision": "accept"})
    assert r.status_code == 200, r.text
    return mem_id


def _audit_rows(db, child_id, action):
    db.expire_all()
    return [a for a in db.scalars(select(AccessAuditLog).where(
        AccessAuditLog.child_id == uuid.UUID(child_id))).all()
        if a.action == action]


def _collaborator(client, db, *, parent_email, collab_email):
    """在家长家庭里加一个没有任何孩子权限的协作者，返回 (token, family_id)。"""
    client.post("/api/v1/auth/register", json={
        "email": collab_email, "password": PWD,
        "display_name": "协作者", "family_name": "协作者家"})
    me = db.scalar(select(User).where(User.email == parent_email))
    member = db.scalar(select(FamilyMember).where(FamilyMember.user_id == me.id))
    collab = db.scalar(select(User).where(User.email == collab_email))
    db.add(FamilyMember(family_id=member.family_id, user_id=collab.id, role="collaborator"))
    db.commit()
    token = client.post("/api/v1/auth/login", json={
        "email": collab_email, "password": PWD}).json()["access_token"]
    return token, member.family_id


# ---------- 成功留痕 ----------

def test_review_accept_writes_audit(client, proposer, db):
    token = register(client, email="mem-audit-accept@example.com")
    child_id = _kid(client, token)
    mem_id = _pending_memory(client, token, child_id, proposer)

    r = client.post(f"/api/v1/memories/{mem_id}/review", headers=auth(token),
                    json={"decision": "accept"})
    assert r.status_code == 200, r.text

    rows = _audit_rows(db, child_id, "review_memory")
    assert len(rows) == 1
    assert rows[0].result == "success"
    assert rows[0].target_type == "memory"
    assert str(rows[0].target_id) == mem_id
    assert rows[0].authorization_basis in BASES
    assert rows[0].actor_user_id is not None


def test_review_reject_writes_audit(client, proposer, db):
    token = register(client, email="mem-audit-reject@example.com")
    child_id = _kid(client, token)
    mem_id = _pending_memory(client, token, child_id, proposer)

    r = client.post(f"/api/v1/memories/{mem_id}/review", headers=auth(token),
                    json={"decision": "reject"})
    assert r.status_code == 200, r.text

    rows = _audit_rows(db, child_id, "review_memory")
    assert len(rows) == 1 and rows[0].result == "success"


def test_correct_writes_audit(client, proposer, db):
    token = register(client, email="mem-audit-correct@example.com")
    child_id = _kid(client, token)
    mem_id = _accepted_memory(client, token, child_id, proposer)

    r = client.post(f"/api/v1/memories/{mem_id}/correct", headers=auth(token),
                    json={"content": "孩子在学分数，通分容易出错"})
    assert r.status_code == 200, r.text

    rows = _audit_rows(db, child_id, "correct_memory")
    assert len(rows) == 1
    assert rows[0].result == "success"
    # target 记被纠正的那条（旧记忆），新记忆通过 superseded_by 找
    assert str(rows[0].target_id) == mem_id
    assert rows[0].authorization_basis in BASES


# ---------- 被拒留痕 ----------

def test_denied_review_is_audited(client, proposer, db):
    token = register(client, email="mem-audit-denied@example.com")
    child_id = _kid(client, token)
    mem_id = _pending_memory(client, token, child_id, proposer)
    collab_token, family_id = _collaborator(
        client, db, parent_email="mem-audit-denied@example.com",
        collab_email="mem-audit-denied-collab@example.com")

    r = client.post(f"/api/v1/memories/{mem_id}/review",
                    headers={"Authorization": f"Bearer {collab_token}",
                             "X-Family-Id": str(family_id)},
                    json={"decision": "accept"})
    assert r.status_code == 403, r.text

    rows = _audit_rows(db, child_id, "review_memory")
    assert len(rows) == 1 and rows[0].result == "denied"
    assert rows[0].authorization_basis is None


def test_denied_correct_is_audited(client, proposer, db):
    token = register(client, email="mem-audit-cdenied@example.com")
    child_id = _kid(client, token)
    mem_id = _accepted_memory(client, token, child_id, proposer)
    collab_token, family_id = _collaborator(
        client, db, parent_email="mem-audit-cdenied@example.com",
        collab_email="mem-audit-cdenied-collab@example.com")

    r = client.post(f"/api/v1/memories/{mem_id}/correct",
                    headers={"Authorization": f"Bearer {collab_token}",
                             "X-Family-Id": str(family_id)},
                    json={"content": "协作者偷偷改一句"})
    assert r.status_code == 403, r.text

    rows = _audit_rows(db, child_id, "correct_memory")
    assert len(rows) == 1 and rows[0].result == "denied"


# ---------- 失败关闭 ----------

def test_review_fails_closed_when_audit_write_fails(client, proposer, db, monkeypatch):
    """审计写不进去：审核不能生效，记忆仍是 pending。"""
    import app.services.audit_service as audit_mod

    token = register(client, email="mem-audit-fail@example.com")
    child_id = _kid(client, token)
    mem_id = _pending_memory(client, token, child_id, proposer)

    def boom(*args, **kwargs):
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(audit_mod, "log_access", boom)
    r = client.post(f"/api/v1/memories/{mem_id}/review", headers=auth(token),
                    json={"decision": "accept"})
    assert r.status_code == 503, r.text

    db.expire_all()
    row = db.get(MemoryEvent, uuid.UUID(mem_id))
    assert row.status == "pending"
    assert row.reviewed_by is None


def test_correct_fails_closed_when_audit_write_fails(client, proposer, db, monkeypatch):
    """审计写不进去：旧记忆保持 accepted，新记忆一条都不留。"""
    import app.services.audit_service as audit_mod

    token = register(client, email="mem-audit-cfail@example.com")
    child_id = _kid(client, token)
    mem_id = _accepted_memory(client, token, child_id, proposer)

    def boom(*args, **kwargs):
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(audit_mod, "log_access", boom)
    r = client.post(f"/api/v1/memories/{mem_id}/correct", headers=auth(token),
                    json={"content": "审计挂了也不许生效"})
    assert r.status_code == 503, r.text

    db.expire_all()
    old = db.get(MemoryEvent, uuid.UUID(mem_id))
    assert old.status == "accepted"
    assert old.superseded_by is None
    leaked = db.scalars(select(MemoryEvent).where(
        MemoryEvent.content == "审计挂了也不许生效")).all()
    assert leaked == []


# ---------- 审计里不出现正文 ----------

def test_memory_audit_does_not_leak_content(client, proposer, db):
    token = register(client, email="mem-audit-leak@example.com")
    child_id = _kid(client, token)
    mem_id = _accepted_memory(client, token, child_id, proposer)
    secret = "这段纠正内容不该出现在审计里"
    assert client.post(f"/api/v1/memories/{mem_id}/correct", headers=auth(token),
                       json={"content": secret}).status_code == 200

    r = client.get(f"/api/v1/children/{child_id}/access-audit", headers=auth(token))
    assert r.status_code == 200, r.text
    assert "correct_memory" in r.text
    assert secret not in r.text
    assert "孩子在学分数" not in r.text
