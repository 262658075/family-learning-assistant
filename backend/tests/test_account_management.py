"""账号管理：停用/恢复/密码重置；停用不退出家庭；旧 Token 立即失效。"""
import uuid

from sqlalchemy import select

from app.models.family import FamilyMember
from app.models.user import User
from tests.conftest import auth, register


def _setup(client, email="acct-parent@example.com"):
    token = register(client, email=email)
    resp = client.post("/api/v1/children", headers=auth(token), json={
        "display_name": "账号测试孩子", "grade": "小学四年级", "preferred_language": "zh-CN",
        "child_email": email.replace("acct-parent", "acct-kid"),
        "child_password": "Kid-Password-2026!"})
    assert resp.status_code == 201, resp.text
    return token, resp.json()["id"]


def _kid_login(client, email="acct-kid@example.com"):
    return client.post("/api/v1/auth/login", json={
        "email": email, "password": "Kid-Password-2026!"})


def test_parent_resets_child_password(client):
    token, child_id = _setup(client)
    r = client.post(f"/api/v1/children/{child_id}/account/password", headers=auth(token),
                    json={"password": "New-Kid-Password-2026!"})
    assert r.status_code == 200, r.text

    old = _kid_login(client)
    assert old.status_code == 401
    new = client.post("/api/v1/auth/login", json={
        "email": "acct-kid@example.com", "password": "New-Kid-Password-2026!"})
    assert new.status_code == 200


def test_disable_child_account_blocks_old_token(client, db):
    token, child_id = _setup(client, "acct-parent2@example.com")
    # 先把孩子邮箱统一成 acct-kid2
    kid = db.scalar(select(User).where(User.email == "acct-kid2@example.com"))
    assert kid is not None

    kid_token = _kid_login(client, "acct-kid2@example.com").json()["access_token"]
    assert client.get("/api/v1/auth/me", headers=auth(kid_token)).status_code == 200

    r = client.post(f"/api/v1/children/{child_id}/account/status", headers=auth(token),
                    json={"active": False})
    assert r.status_code == 200, r.text

    # 旧 Token 立即失效
    assert client.get("/api/v1/auth/me", headers=auth(kid_token)).status_code == 401
    # 登录也被拒
    assert _kid_login(client, "acct-kid2@example.com").status_code == 401

    # 但成员关系还在（停用 ≠ 退出）
    member = db.scalar(select(FamilyMember).where(FamilyMember.user_id == kid.id))
    assert member is not None and member.left_at is None


def test_restore_child_account(client, db):
    token, child_id = _setup(client, "acct-parent3@example.com")
    kid_email = "acct-kid3@example.com"
    kid = db.scalar(select(User).where(User.email == kid_email))

    client.post(f"/api/v1/children/{child_id}/account/status", headers=auth(token),
                json={"active": False})
    r = client.post(f"/api/v1/children/{child_id}/account/status", headers=auth(token),
                    json={"active": True})
    assert r.status_code == 200

    assert _kid_login(client, kid_email).status_code == 200


def test_child_cannot_manage_own_account(client, db):
    token, child_id = _setup(client, "acct-parent4@example.com")
    kid_token = _kid_login(client, "acct-kid4@example.com").json()["access_token"]
    r = client.post(f"/api/v1/children/{child_id}/account/status", headers=auth(kid_token),
                    json={"active": False})
    assert r.status_code == 403
    r = client.post(f"/api/v1/children/{child_id}/account/password", headers=auth(kid_token),
                    json={"password": "Hacked-Password-2026!"})
    assert r.status_code == 403


def test_reset_password_invalidates_old_token(client):
    """重置密码后，旧设备上已签发的 Token 立即失效（token_version 机制）。"""
    token, child_id = _setup(client, "acct-parent5@example.com")
    old_kid_token = _kid_login(client, "acct-kid5@example.com").json()["access_token"]
    assert client.get("/api/v1/auth/me", headers=auth(old_kid_token)).status_code == 200

    r = client.post(f"/api/v1/children/{child_id}/account/password", headers=auth(token),
                    json={"password": "Another-Kid-Password-2026!"})
    assert r.status_code == 200

    # 旧 Token 失效（不是靠密码哈希，而是 token_version）
    assert client.get("/api/v1/auth/me", headers=auth(old_kid_token)).status_code == 401


def test_restore_after_disable_does_not_revive_old_token(client, db):
    """停用 → 恢复：停用前签发的 Token 不能复活。"""
    token, child_id = _setup(client, "acct-parent6@example.com")
    old_kid_token = _kid_login(client, "acct-kid6@example.com").json()["access_token"]

    client.post(f"/api/v1/children/{child_id}/account/status", headers=auth(token),
                json={"active": False})
    assert client.get("/api/v1/auth/me", headers=auth(old_kid_token)).status_code == 401

    client.post(f"/api/v1/children/{child_id}/account/status", headers=auth(token),
                json={"active": True})
    # 恢复后：旧 Token 仍然无效，必须重新登录
    assert client.get("/api/v1/auth/me", headers=auth(old_kid_token)).status_code == 401
    assert _kid_login(client, "acct-kid6@example.com").status_code == 200


def test_child_cannot_leave_family(client, db):
    token, child_id = _setup(client, "acct-parent7@example.com")
    kid_token = _kid_login(client, "acct-kid7@example.com").json()["access_token"]
    r = client.post("/api/v1/families/leave", headers=auth(kid_token))
    assert r.status_code == 403, r.text
