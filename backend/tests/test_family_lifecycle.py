"""成员生命周期 API：邀请、加入、退出、重新加入、最后管理员保护。"""
import uuid

from sqlalchemy import select

from app.models.family import FamilyMember
from app.models.user import User
from tests.conftest import auth, create_child, register


def _me(client, token):
    return client.get("/api/v1/auth/me", headers=auth(token)).json()


def _invite(client, token, role="guardian", hours=72):
    r = client.post("/api/v1/families/invites", headers=auth(token),
                    json={"role": role, "expires_hours": hours})
    assert r.status_code == 200, r.text
    return r.json()


def _register_other(client, email="invitee@example.com"):
    r = client.post("/api/v1/auth/register", json={
        "email": email, "password": "Invitee-Password-2026!",
        "display_name": "受邀者", "family_name": "受邀者自己的家"})
    assert r.status_code == 201, r.text
    return r.json()["access_token"]


def test_invite_and_join(client, db):
    token = register(client, email="inviter@example.com")
    create_child(client, token, "邀请测试")
    code = _invite(client, token, role="guardian")["code"]

    other = _register_other(client)
    r = client.post("/api/v1/families/join", headers=auth(other), json={"code": code})
    assert r.status_code == 200, r.text
    assert r.json()["role"] == "guardian"

    # 同一邀请码不能再用
    r2 = client.post("/api/v1/families/join", headers=auth(other), json={"code": code})
    assert r2.status_code == 404

    # 受邀者现在属于两个家庭：带 X-Family-Id 能看邀请者的家庭
    fid = r.json()["family_id"]
    me = client.get("/api/v1/families/me", headers={**auth(other), "X-Family-Id": fid})
    assert me.status_code == 200


def test_invite_role_validation(client):
    token = register(client, email="inviter2@example.com")
    create_child(client, token, "角色校验")
    r = client.post("/api/v1/families/invites", headers=auth(token),
                    json={"role": "child", "expires_hours": 1})
    assert r.status_code == 400


def test_expired_invite_rejected(client, db):
    token = register(client, email="inviter3@example.com")
    create_child(client, token, "过期邀请")
    from datetime import datetime, timedelta, timezone
    import hashlib
    from app.models.family import FamilyInvite
    # 直接造一个已过期的码（API 最小 1 小时，不好等）
    raw = "expired-code-123456"
    invite = FamilyInvite(family_id=db.scalar(select(FamilyMember.family_id).where(
        FamilyMember.user_id == uuid.UUID(_me(client, token)["id"]))),
        code_hash=hashlib.sha256(raw.encode()).hexdigest(), role="guardian",
        expires_at=datetime.now(timezone.utc) - timedelta(hours=1))
    db.add(invite)
    db.commit()
    other = _register_other(client, "expired-invitee@example.com")
    r = client.post("/api/v1/families/join", headers=auth(other), json={"code": raw})
    assert r.status_code == 404


def test_leave_and_rejoin_creates_new_member(client, db):
    token = register(client, email="leaver-parent@example.com")
    create_child(client, token, "退出测试")
    code = _invite(client, token)["code"]
    other = _register_other(client, "leaver@example.com")
    join = client.post("/api/v1/families/join", headers=auth(other), json={"code": code})
    fid = join.json()["family_id"]
    headers = {**auth(other), "X-Family-Id": fid}

    # 退出
    r = client.post("/api/v1/families/leave", headers=headers)
    assert r.status_code == 200, r.text

    # 退出后不再是成员：拿不到家庭信息
    r = client.get("/api/v1/families/me", headers=headers)
    assert r.status_code == 403

    # 重新邀请加入 → 新的 member 行
    code2 = _invite(client, token)["code"]
    r = client.post("/api/v1/families/join", headers=auth(other), json={"code": code2})
    assert r.status_code == 200
    new_member_id = r.json()["member_id"]

    user = db.scalar(select(User).where(User.email == "leaver@example.com"))
    members = db.scalars(select(FamilyMember).where(
        FamilyMember.family_id == uuid.UUID(fid), FamilyMember.user_id == user.id)).all()
    assert len(members) == 2  # 旧行（left_at 非空）+ 新行
    assert str(new_member_id) in {str(m.id) for m in members}


def test_last_admin_cannot_leave(client, db):
    token = register(client, email="lonely-admin@example.com")
    create_child(client, token, "唯一管理员")
    r = client.post("/api/v1/families/leave", headers=auth(token))
    assert r.status_code == 409, r.text
    assert "唯一" in r.json()["detail"] or "管理" in r.json()["detail"]


def test_non_admin_cannot_invite(client, db):
    token = register(client, email="nonadmin-parent@example.com")
    create_child(client, token, "非管理员")
    code = _invite(client, token)["code"]
    other = _register_other(client, "nonadmin@example.com")
    client.post("/api/v1/families/join", headers=auth(other), json={"code": code})
    fid = db.scalar(select(FamilyMember.family_id).where(
        FamilyMember.user_id == uuid.UUID(_me(client, other)["id"])))
    # 协作者没有 manage_permissions → 不能邀请
    r = client.post("/api/v1/families/invites",
                    headers={**auth(other), "X-Family-Id": str(fid)},
                    json={"role": "collaborator", "expires_hours": 1})
    assert r.status_code == 403


def test_invite_stored_as_hash(client, db):
    """数据库里不能出现邀请码明文（只存 SHA-256 摘要）。"""
    token = register(client, email="hash-parent@example.com")
    create_child(client, token, "摘要测试")
    inv = _invite(client, token)
    code = inv["code"]
    from app.models.family import FamilyInvite
    rows = db.scalars(select(FamilyInvite)).all()
    assert rows
    assert all(r.code_hash != code for r in rows)
    assert all(len(r.code_hash) == 64 for r in rows)


def test_revoke_invite(client):
    token = register(client, email="revoke-parent@example.com")
    create_child(client, token, "撤销邀请")
    inv = _invite(client, token)
    r = client.post(f"/api/v1/families/invites/{inv['id']}/revoke", headers=auth(token))
    assert r.status_code == 200, r.text

    other = _register_other(client, "revoked-invitee@example.com")
    r = client.post("/api/v1/families/join", headers=auth(other), json={"code": inv["code"]})
    assert r.status_code == 404


def test_family_members_and_invites_listing(client, db):
    """成员列表与未用邀请列表（家长端页面依赖这两个接口）。"""
    token = register(client, email="listing@example.com")
    create_child(client, token, "列表测试")

    r = client.get("/api/v1/families/members", headers=auth(token))
    assert r.status_code == 200, r.text
    # 建孩子会自动开孩子账号（名字@kid.local），所以是家长 + 孩子两条
    assert len(r.json()) == 2
    roles = {m.get("role") for m in r.json()}
    assert "child" in roles
    # 成员顺序不保证：家长 + 自动创建的孩子账号，用集合判断
    assert {m.get("role") for m in r.json()} == {"parent", "child"}

    _invite(client, token)
    r = client.get("/api/v1/families/invites", headers=auth(token))
    assert r.status_code == 200, r.text
    assert len(r.json()) == 1

    # 非管理员（无孩子权限的协作者）不能看邀请列表
    other = _register_other(client, "listing-collab@example.com")
    collab_headers = auth(other)
    r = client.get("/api/v1/families/invites", headers=collab_headers)
    assert r.status_code == 403

