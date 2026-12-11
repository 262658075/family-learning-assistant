"""孩子级授权：授权决定能不能看，不看角色。

v2.0 之后规则：
- 建档人默认只有 `manage_profile` + `manage_permissions`；
- 聊天三权与审核权必须显式授予（建档 ≠ 能读孩子全部私聊）；
- 想让人「不能看聊天」，要撤 `read_chat`，而不是改角色。
"""
import uuid

from sqlalchemy import select

from app.models.child import ChildProfile
from app.models.user import User
from app.services import access_service
from tests.conftest import auth, create_child, register


def _ids(db, email):
    user = db.scalar(select(User).where(User.email == email))
    return user


def test_revoke_read_chat_blocks_reading_but_keeps_sending(client, db, monkeypatch):
    import app.api.v1.chat as chat_mod
    from app.ai.base import ChatResult

    class P:
        name = "fake"

        async def chat(self, messages, *, temperature=0.6, max_tokens=800):
            return ChatResult(content="我在", model="fake")

    monkeypatch.setattr(chat_mod, "get_provider", lambda: P())

    email = "grant-test@example.com"
    token = register(client, email=email)
    child_id = create_child(client, token, "授权测试").json()["id"]

    conv = client.post(f"/api/v1/children/{child_id}/conversations",
                       headers=auth(token), json={}).json()["id"]
    client.post(f"/api/v1/conversations/{conv}/messages",
                headers=auth(token), json={"content": "你好"})

    # 建档人默认五项都有：能读
    assert client.get(f"/api/v1/conversations/{conv}/messages",
                      headers=auth(token)).status_code == 200

    user = _ids(db, email)
    child = db.get(ChildProfile, uuid.UUID(child_id))
    access_service.revoke(db, family_id=child.family_id, child_id=child.id,
                          user_id=user.id, permission="read_chat",
                          actor_id=user.id, reason="测试撤销读取权")
    db.commit()

    # 撤销后：不能读，但还能发
    assert client.get(f"/api/v1/conversations/{conv}/messages",
                      headers=auth(token)).status_code == 403
    assert client.get(f"/api/v1/children/{child_id}/conversations",
                      headers=auth(token)).status_code == 403
    assert client.post(f"/api/v1/conversations/{conv}/messages",
                       headers=auth(token), json={"content": "我还能说"}).status_code == 200


def test_send_message_can_be_revoked_independently(client, db):
    email = "grant-test2@example.com"
    token = register(client, email=email)
    child_id = create_child(client, token, "授权测试二").json()["id"]
    conv = client.post(f"/api/v1/children/{child_id}/conversations",
                       headers=auth(token), json={}).json()["id"]

    user = _ids(db, email)
    child = db.get(ChildProfile, uuid.UUID(child_id))
    access_service.revoke(db, family_id=child.family_id, child_id=child.id,
                          user_id=user.id, permission="send_message", actor_id=user.id)
    db.commit()

    assert client.post(f"/api/v1/conversations/{conv}/messages",
                       headers=auth(token), json={"content": "x"}).status_code == 403
    # 读还在
    assert client.get(f"/api/v1/conversations/{conv}/messages",
                      headers=auth(token)).status_code == 200


def test_new_child_gives_creator_manage_rights_only(client, db):
    """v2.0：建档人默认只有管理两项，不再自动拿聊天三权与审核权。"""
    email = "grant-test3@example.com"
    token = register(client, email=email)
    resp = client.post("/api/v1/children", headers=auth(token), json={
        "display_name": "授权测试三", "grade": "小学四年级", "preferred_language": "zh-CN"})
    assert resp.status_code == 201, resp.text
    child_id = resp.json()["id"]

    user = _ids(db, email)
    child = db.get(ChildProfile, uuid.UUID(child_id))
    perms = access_service.permissions_of(db, family_id=child.family_id,
                                          child_id=child.id, user_id=user.id)
    assert perms == {"manage_profile", "manage_permissions"}

    # 没有 create_chat 时，连会话都开不了
    conv = client.post(f"/api/v1/children/{child_id}/conversations",
                       headers=auth(token), json={})
    assert conv.status_code == 403
