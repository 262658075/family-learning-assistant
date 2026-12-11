"""成员生命周期（v2.0）：退出不删行、授权随成员关系失效、重新加入不复活旧授权。"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import select

from app.models.child import ChildProfile
from app.models.family import FamilyMember
from app.models.user import User
from app.services import access_service
from tests.conftest import auth, create_child, register


def _user_by_email(db, email):
    return db.scalar(select(User).where(User.email == email))


def _member(db, family_id, user_id):
    return db.scalar(select(FamilyMember).where(
        FamilyMember.family_id == family_id,
        FamilyMember.user_id == user_id,
        FamilyMember.left_at.is_(None),
    ))


def test_member_exit_revokes_permissions(client, db):
    token = register(client, email="lifecycle-exit@example.com")
    child_id = create_child(client, token, "退出测试").json()["id"]
    user = _user_by_email(db, "lifecycle-exit@example.com")
    child = db.get(ChildProfile, uuid.UUID(child_id))
    member = _member(db, child.family_id, user.id)
    assert member is not None

    assert access_service.has_permission(
        db, family_id=child.family_id, child_id=child.id,
        user_id=user.id, permission="read_chat")

    # 退出 = 写 left_at，不删行
    member.left_at = datetime.now(timezone.utc)
    db.commit()

    assert access_service.has_permission(
        db, family_id=child.family_id, child_id=child.id,
        user_id=user.id, permission="read_chat") is False
    # 行还在（退出史保留）
    assert db.scalar(select(FamilyMember.id).where(FamilyMember.id == member.id)) is not None


def test_rejoin_creates_new_member_and_old_grants_stay_dead(client, db):
    token = register(client, email="lifecycle-rejoin@example.com")
    child_id = create_child(client, token, "重入测试").json()["id"]
    user = _user_by_email(db, "lifecycle-rejoin@example.com")
    child = db.get(ChildProfile, uuid.UUID(child_id))
    old_member = _member(db, child.family_id, user.id)

    old_member.left_at = datetime.now(timezone.utc)
    db.commit()

    # 重新加入：新的一行成员关系（新 id）
    fresh = FamilyMember(family_id=child.family_id, user_id=user.id, role="parent")
    db.add(fresh)
    db.commit()

    perms = access_service.permissions_of(
        db, family_id=child.family_id, child_id=child.id, user_id=user.id)
    assert perms == set(), "重新加入后旧授权不应复活"
    # 旧授权行还在（审计），但属于旧成员关系
    assert access_service.has_permission(
        db, family_id=child.family_id, child_id=child.id,
        user_id=user.id, permission="read_chat") is False


def test_last_manage_permissions_cannot_revoke_self(client, db):
    token = register(client, email="lifecycle-admin@example.com")
    # 用裸 API 建孩子：建档人只有 manage_profile + manage_permissions
    resp = client.post("/api/v1/children", headers=auth(token), json={
        "display_name": "管理员测试", "grade": "小学四年级", "preferred_language": "zh-CN"})
    assert resp.status_code == 201
    child_id = resp.json()["id"]
    me = client.get("/api/v1/auth/me", headers=auth(token)).json()

    r = client.post(f"/api/v1/children/{child_id}/permissions", headers=auth(token),
                    json={"user_id": me["id"], "permission": "manage_permissions", "granted": False})
    assert r.status_code == 409, r.text
    assert "最后一个" in r.json()["detail"]
