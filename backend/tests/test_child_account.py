"""孩子登录账号（v2.0）：独立登录、只看自己、不能管档案/审核记忆。"""
from app.ai.base import ChatResult


class FakeProvider:
    name = "fake"

    async def chat(self, messages, **_):
        return ChatResult(content="我在", model="fake")


def _create_child_with_account(client, token):
    resp = client.post("/api/v1/children", headers={"Authorization": f"Bearer {token}"}, json={
        "display_name": "小明",
        "grade": "小学四年级",
        "preferred_language": "zh-CN",
        "child_email": "kid-demo@example.com",
        "child_password": "Kid-Password-2026!",
    })
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def test_child_can_login_and_only_sees_self(client, db, monkeypatch):
    import app.api.v1.chat as chat_mod

    token = client.post("/api/v1/auth/register", json={
        "email": "parent-kid@example.com",
        "password": "Parent-Password-2026!",
        "display_name": "家长",
        "family_name": "小明的家",
    }).json()["access_token"]
    child_id = _create_child_with_account(client, token)

    # 孩子用自己的账号登录
    login = client.post("/api/v1/auth/login", json={
        "email": "kid-demo@example.com", "password": "Kid-Password-2026!"})
    assert login.status_code == 200, login.text
    kid_token = login.json()["access_token"]
    kid_headers = {"Authorization": f"Bearer {kid_token}"}

    # 只能看到自己那一行
    kids = client.get("/api/v1/children", headers=kid_headers).json()
    assert [k["id"] for k in kids] == [child_id]

    # 没有 review_memory：看不了待审核记忆
    r = client.get(f"/api/v1/children/{child_id}/memories?status=pending", headers=kid_headers)
    assert r.status_code == 403

    # 孩子不能建孩子档案
    r = client.post("/api/v1/children", headers=kid_headers, json={
        "display_name": "又一个", "grade": "小学四年级", "preferred_language": "zh-CN"})
    assert r.status_code == 403

    # 孩子能开自己的会话、发消息
    monkeypatch.setattr(chat_mod, "get_provider", lambda: FakeProvider())
    conv = client.post(f"/api/v1/children/{child_id}/conversations",
                       headers=kid_headers, json={})
    assert conv.status_code == 201, conv.text
    msg = client.post(f"/api/v1/conversations/{conv.json()['id']}/messages",
                      headers=kid_headers, json={"content": "你好"})
    assert msg.status_code in (200, 201), msg.text


def test_child_email_must_be_unique(client):
    token = client.post("/api/v1/auth/register", json={
        "email": "parent-kid2@example.com",
        "password": "Parent-Password-2026!",
        "display_name": "家长二",
        "family_name": "第二家",
    }).json()["access_token"]
    _create_child_with_account(client, token)

    r = client.post("/api/v1/children", headers={"Authorization": f"Bearer {token}"}, json={
        "display_name": "小红",
        "grade": "小学三年级",
        "preferred_language": "zh-CN",
        "child_email": "kid-demo@example.com",
        "child_password": "Kid-Password-2026!",
    })
    assert r.status_code == 409

def test_child_profile_user_is_unique(client, db):
    """一个账号不能绑多个孩子档案——数据库唯一约束兜底（应用层 /children 的 409 只是冗余保护）。"""
    import uuid
    import pytest
    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError
    from app.models.child import ChildProfile
    from app.models.user import User
    from tests.conftest import auth, register

    token = register(client, email="multi-prof@example.com")
    client.post("/api/v1/children", headers=auth(token), json={
        "display_name": "档案A", "grade": "小学四年级", "preferred_language": "zh-CN",
        "child_email": "multi-prof-kid@example.com", "child_password": "Kid-Password-2026!"})
    b = client.post("/api/v1/children", headers=auth(token), json={
        "display_name": "档案B", "grade": "小学四年级", "preferred_language": "zh-CN"})
    kid = db.scalar(select(User).where(User.email == "multi-prof-kid@example.com"))
    child_b = db.get(ChildProfile, uuid.UUID(b.json()["id"]))
    child_b.user_id = kid.id
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
