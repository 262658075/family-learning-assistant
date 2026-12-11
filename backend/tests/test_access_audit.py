"""敏感数据访问审计：读聊天/被拒都要留痕，且审计里不出现正文。"""
import uuid

from sqlalchemy import select

from app.models.access_audit import AccessAuditLog
from tests.conftest import auth, create_child, register


def _conv(client, token, child_id):
    return client.post(f"/api/v1/children/{child_id}/conversations",
                       headers=auth(token), json={}).json()["id"]


def test_reading_messages_writes_audit(client, db):
    token = register(client, email="audit-read@example.com")
    child_id = create_child(client, token, "审计读取").json()["id"]
    conv = _conv(client, token, child_id)

    r = client.get(f"/api/v1/conversations/{conv}/messages", headers=auth(token))
    assert r.status_code == 200

    rows = db.scalars(select(AccessAuditLog).where(
        AccessAuditLog.child_id == uuid.UUID(child_id))).all()
    assert any(a.action == "read_messages" and a.result == "success" for a in rows)
    # 审计里不存正文
    assert all(not hasattr(a, "content") for a in rows)


def test_denied_read_is_audited(client, db):
    """没有 read_chat 的人尝试读：403，并且留 denied 记录。"""
    token = register(client, email="audit-parent@example.com")
    child_id = create_child(client, token, "审计拒绝").json()["id"]
    conv = _conv(client, token, child_id)

    # 协作者加入（无任何孩子权限）
    client.post("/api/v1/auth/register", json={
        "email": "audit-collab@example.com", "password": "LocalOnly-ChangeThis123!",
        "display_name": "协作者", "family_name": "协作者家"})
    from app.models.family import FamilyMember
    from app.models.user import User
    me = db.scalar(select(User).where(User.email == "audit-parent@example.com"))
    member = db.scalar(select(FamilyMember).where(FamilyMember.user_id == me.id))
    collab = db.scalar(select(User).where(User.email == "audit-collab@example.com"))
    db.add(FamilyMember(family_id=member.family_id, user_id=collab.id, role="collaborator"))
    db.commit()
    collab_token = client.post("/api/v1/auth/login", json={
        "email": "audit-collab@example.com", "password": "LocalOnly-ChangeThis123!"}).json()["access_token"]

    r = client.get(f"/api/v1/conversations/{conv}/messages",
                   headers={"Authorization": f"Bearer {collab_token}",
                            "X-Family-Id": str(member.family_id)})
    assert r.status_code == 403
    db.expire_all()
    rows = db.scalars(select(AccessAuditLog).where(
        AccessAuditLog.child_id == uuid.UUID(child_id))).all()
    assert any(a.action == "read_messages" and a.result == "denied" for a in rows)


def test_child_can_see_own_audit(client, db):
    token = register(client, email="audit-self@example.com")
    resp = client.post("/api/v1/children", headers=auth(token), json={
        "display_name": "审计孩子", "grade": "小学四年级", "preferred_language": "zh-CN",
        "child_email": "audit-self-kid@example.com", "child_password": "Kid-Password-2026!"})
    child_id = resp.json()["id"]
    kid_token = client.post("/api/v1/auth/login", json={
        "email": "audit-self-kid@example.com", "password": "Kid-Password-2026!"}).json()["access_token"]

    r = client.get(f"/api/v1/children/{child_id}/access-audit",
                   headers={"Authorization": f"Bearer {kid_token}"})
    assert r.status_code == 200, r.text
    assert r.json()["child_id"] == child_id


def test_audit_does_not_leak_content(client, db):
    """审计接口返回的字段里不能有消息正文。"""
    token = register(client, email="audit-leak@example.com")
    child_id = create_child(client, token, "审计防泄漏").json()["id"]
    conv = _conv(client, token, child_id)
    client.post(f"/api/v1/conversations/{conv}/messages",
                headers=auth(token), json={"content": "这是不该出现在审计里的原话"})
    client.get(f"/api/v1/conversations/{conv}/messages", headers=auth(token))

    r = client.get(f"/api/v1/children/{child_id}/access-audit", headers=auth(token))
    assert r.status_code == 200, r.text
    body = r.text
    assert "不该出现在审计里" not in body


def test_list_conversations_success_writes_audit(client, db):
    token = register(client, email="audit-conv@example.com")
    child_id = create_child(client, token, "对话列表审计").json()["id"]
    _conv(client, token, child_id)

    r = client.get(f"/api/v1/children/{child_id}/conversations", headers=auth(token))
    assert r.status_code == 200
    db.expire_all()
    rows = db.scalars(select(AccessAuditLog).where(
        AccessAuditLog.child_id == uuid.UUID(child_id))).all()
    assert any(a.action == "read_conversations" and a.result == "success" for a in rows)


def test_list_conversations_denied_is_audited(client, db):
    token = register(client, email="audit-conv-denied@example.com")
    child_id = create_child(client, token, "对话列表拒绝").json()["id"]

    # 协作者没有任何权限
    client.post("/api/v1/auth/register", json={
        "email": "audit-conv-collab@example.com", "password": "LocalOnly-ChangeThis123!",
        "display_name": "协作者", "family_name": "协作者家"})
    from app.models.family import FamilyMember
    from app.models.user import User
    me = db.scalar(select(User).where(User.email == "audit-conv-denied@example.com"))
    member = db.scalar(select(FamilyMember).where(FamilyMember.user_id == me.id))
    collab = db.scalar(select(User).where(User.email == "audit-conv-collab@example.com"))
    db.add(FamilyMember(family_id=member.family_id, user_id=collab.id, role="collaborator"))
    db.commit()
    collab_token = client.post("/api/v1/auth/login", json={
        "email": "audit-conv-collab@example.com",
        "password": "LocalOnly-ChangeThis123!"}).json()["access_token"]

    r = client.get(f"/api/v1/children/{child_id}/conversations",
                   headers={"Authorization": f"Bearer {collab_token}",
                            "X-Family-Id": str(member.family_id)})
    assert r.status_code == 403
    db.expire_all()
    rows = db.scalars(select(AccessAuditLog).where(
        AccessAuditLog.child_id == uuid.UUID(child_id))).all()
    assert any(a.action == "read_conversations" and a.result == "denied" for a in rows)


def test_read_fails_closed_when_audit_write_fails(client, db, monkeypatch):
    """审计写不进去时，绝不能把聊天内容返回出去（fail-closed）。"""
    import pytest

    import app.api.v1.chat as chat_mod

    token = register(client, email="audit-fail@example.com")
    child_id = create_child(client, token, "审计失败").json()["id"]
    conv = _conv(client, token, child_id)
    client.post(f"/api/v1/conversations/{conv}/messages",
                headers=auth(token), json={"content": "审计挂了也不能漏出去"})

    def boom(*args, **kwargs):
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(chat_mod.audit_service, "log_access", boom)
    with pytest.raises(RuntimeError):
        client.get(f"/api/v1/conversations/{conv}/messages", headers=auth(token))


def test_read_fails_closed_when_audit_commit_fails(client, db, monkeypatch):
    """数据库层面写失败（NOT NULL 违约）时，同样不返回聊天内容。"""
    import pytest

    import app.api.v1.chat as chat_mod
    from app.models.access_audit import AccessAuditLog

    token = register(client, email="audit-commit-fail@example.com")
    child_id = create_child(client, token, "审计提交失败").json()["id"]
    conv = _conv(client, token, child_id)
    client.post(f"/api/v1/conversations/{conv}/messages",
                headers=auth(token), json={"content": "提交失败也不能漏出去"})

    def broken_log(db_, **kwargs):
        # 合法 Python 对象、非法数据库行：commit 时触 NOT NULL 约束
        db_.add(AccessAuditLog(family_id=None, child_id=None, action="x",
                               target_type="x", result="success"))

    monkeypatch.setattr(chat_mod.audit_service, "log_access", broken_log)
    with pytest.raises(Exception):
        client.get(f"/api/v1/conversations/{conv}/messages", headers=auth(token))


def test_child_a_cannot_read_child_b_audit(client, db):
    """孩子 A 改 URL 里的 child_id 也读不到孩子 B 的审计。"""
    token = register(client, email="audit-iso@example.com")
    a = client.post("/api/v1/children", headers=auth(token), json={
        "display_name": "孩子A", "grade": "小学四年级", "preferred_language": "zh-CN",
        "child_email": "audit-iso-a@example.com", "child_password": "Kid-Password-2026!"})
    b = client.post("/api/v1/children", headers=auth(token), json={
        "display_name": "孩子B", "grade": "小学四年级", "preferred_language": "zh-CN",
        "child_email": "audit-iso-b@example.com", "child_password": "Kid-Password-2026!"})
    a_token = client.post("/api/v1/auth/login", json={
        "email": "audit-iso-a@example.com", "password": "Kid-Password-2026!"}).json()["access_token"]

    r = client.get(f"/api/v1/children/{b.json()['id']}/access-audit",
                   headers={"Authorization": f"Bearer {a_token}"})
    assert r.status_code == 403, r.text
