"""规则 C（2026-12-06 拍板）：管理员可以给自己授予敏感权限，但必须显式确认 + 写明理由 + 留痕。"""
import uuid

from sqlalchemy import select

from app.models.child_permission import ChildPermissionEvent
from app.models.user import User
from tests.conftest import auth, register


def _setup(client, email="self-grant@example.com"):
    token = register(client, email=email)
    resp = client.post("/api/v1/children", headers=auth(token), json={
        "display_name": "敏感权限测试", "grade": "小学四年级", "preferred_language": "zh-CN"})
    assert resp.status_code == 201
    return token, resp.json()["id"]


def _me(client, token):
    return client.get("/api/v1/auth/me", headers=auth(token)).json()["id"]


def test_self_grant_sensitive_needs_confirm(client):
    token, child_id = _setup(client)
    me = _me(client, token)
    r = client.post(f"/api/v1/children/{child_id}/permissions", headers=auth(token),
                    json={"user_id": me, "permission": "read_chat", "granted": True})
    assert r.status_code == 400
    assert "显式确认" in r.json()["detail"]


def test_self_grant_sensitive_needs_reason(client):
    token, child_id = _setup(client, "self-grant2@example.com")
    me = _me(client, token)
    r = client.post(f"/api/v1/children/{child_id}/permissions", headers=auth(token),
                    json={"user_id": me, "permission": "read_chat", "granted": True,
                          "confirm_self_grant": True})
    assert r.status_code == 400
    assert "理由" in r.json()["detail"]


def test_self_grant_sensitive_with_reason_is_recorded(client, db):
    token, child_id = _setup(client, "self-grant3@example.com")
    me = _me(client, token)
    r = client.post(f"/api/v1/children/{child_id}/permissions", headers=auth(token),
                    json={"user_id": me, "permission": "review_memory", "granted": True,
                          "confirm_self_grant": True, "reason": "家长需要审核孩子的记忆"})
    assert r.status_code == 200, r.text

    # 事件里能查到 self_grant 依据（孩子端「谁有权」就是读这类记录）
    db.expire_all()
    user = db.scalar(select(User).where(User.id == uuid.UUID(me)))
    events = db.scalars(
        select(ChildPermissionEvent).where(
            ChildPermissionEvent.target_user_id == user.id,
            ChildPermissionEvent.permission == "review_memory",
            ChildPermissionEvent.action == "grant",
        )
    ).all()
    assert events, "必须留下 grant 事件"
    assert events[-1].authorization_basis == "self_grant"
    assert "审核" in (events[-1].reason or "")


def test_granting_others_does_not_require_confirm(client, db):
    """给别人授权（非自我）不需要 confirm；basis 记为 manual。"""
    token, child_id = _setup(client, "self-grant4@example.com")
    # 造第二个家庭成员：注册另一个账号，再直接加成员关系（邀请 API 还没做）
    register(client, email="self-grant-other@example.com", family_name="另一个家")
    other_user = db.scalar(select(User).where(User.email == "self-grant-other@example.com"))
    me_user = db.scalar(select(User).where(User.id == uuid.UUID(_me(client, token))))
    from app.models.family import FamilyMember
    my_member = db.scalar(select(FamilyMember).where(FamilyMember.user_id == me_user.id))
    db.add(FamilyMember(family_id=my_member.family_id, user_id=other_user.id, role="guardian"))
    db.commit()

    r = client.post(f"/api/v1/children/{child_id}/permissions", headers=auth(token),
                    json={"user_id": str(other_user.id), "permission": "read_chat", "granted": True})
    assert r.status_code == 200, r.text

    db.expire_all()
    ev = db.scalars(
        select(ChildPermissionEvent).where(
            ChildPermissionEvent.target_user_id == other_user.id,
            ChildPermissionEvent.permission == "read_chat",
        )
    ).all()[-1]
    assert ev.authorization_basis == "manual"
