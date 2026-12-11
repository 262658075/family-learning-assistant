"""Service 层不变量测试（不经过 API，SQLite 也能跑）。

重点：`access_service.revoke()` 自己必须守住「最后一个管理员不能被撤」，
不能依赖 API 层那层检查——上一版这里用了未定义变量，API 层挡住所以一直没暴露。
"""
import uuid

import pytest
from sqlalchemy import select

from app.models.child import ChildProfile
from app.models.family import FamilyMember
from app.models.user import User
from app.services import access_service
from tests.conftest import create_child, register


def _child(db, child_id):
    return db.get(ChildProfile, uuid.UUID(child_id))


def test_revoke_last_manage_permissions_raises(client, db):
    """唯一管理员直接调 Service 层撤销 → 必须抛 ValueError。"""
    token = register(client, email="svc-last@example.com")
    child_id = create_child(client, token, "唯一管理员").json()["id"]
    child = _child(db, child_id)
    me = db.scalar(select(User).where(User.email == "svc-last@example.com"))

    with pytest.raises(ValueError) as exc:
        access_service.revoke(db, family_id=child.family_id, child_id=child.id,
                              user_id=me.id, permission="manage_permissions")
    assert "唯一" in str(exc.value) or "管理员" in str(exc.value)
    db.rollback()

    # 授权仍然有效
    assert access_service.has_permission(
        db, family_id=child.family_id, child_id=child.id,
        user_id=me.id, permission="manage_permissions") is True


def test_revoke_one_of_two_admins_succeeds(client, db):
    """两个管理员时，撤销其中一个必须成功。"""
    token = register(client, email="svc-two@example.com")
    child_id = create_child(client, token, "两个管理员").json()["id"]
    child = _child(db, child_id)
    me = db.scalar(select(User).where(User.email == "svc-two@example.com"))
    member = db.scalar(select(FamilyMember).where(FamilyMember.user_id == me.id))

    # 造第二个管理员：注册 B 后直接加入同一家庭
    client.post("/api/v1/auth/register", json={
        "email": "svc-two-b@example.com", "password": "LocalOnly-ChangeThis123!",
        "display_name": "B", "family_name": "B家"})
    b = db.scalar(select(User).where(User.email == "svc-two-b@example.com"))
    db.add(FamilyMember(family_id=member.family_id, user_id=b.id, role="guardian"))
    db.commit()
    access_service.grant(db, family_id=member.family_id, child_id=child.id,
                         user_id=b.id, permission="manage_permissions", basis="manual")
    db.commit()

    assert access_service.revoke(db, family_id=member.family_id, child_id=child.id,
                                 user_id=b.id, permission="manage_permissions") is True
    db.commit()
    assert access_service.has_permission(
        db, family_id=member.family_id, child_id=child.id,
        user_id=b.id, permission="manage_permissions") is False
    # 原来的管理员还在
    assert access_service.has_permission(
        db, family_id=member.family_id, child_id=child.id,
        user_id=me.id, permission="manage_permissions") is True


def test_grant_unknown_permission_raises(client, db):
    token = register(client, email="svc-unknown@example.com")
    child_id = create_child(client, token, "未知权限").json()["id"]
    child = _child(db, child_id)
    me = db.scalar(select(User).where(User.email == "svc-unknown@example.com"))

    with pytest.raises(ValueError):
        access_service.grant(db, family_id=child.family_id, child_id=child.id,
                             user_id=me.id, permission="delete_everything")
    db.rollback()


def test_revoke_unknown_permission_raises(client, db):
    """revoke 也要拒绝未知权限（与 grant 对称）。"""
    token = register(client, email="svc-unknown2@example.com")
    child_id = create_child(client, token, "未知权限2").json()["id"]
    child = _child(db, child_id)
    me = db.scalar(select(User).where(User.email == "svc-unknown2@example.com"))

    with pytest.raises(ValueError):
        access_service.revoke(db, family_id=child.family_id, child_id=child.id,
                              user_id=me.id, permission="delete_everything")
    db.rollback()

