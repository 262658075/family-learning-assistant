"""两个 P0 的回归测试：

1. review_memory 不能读已确认记忆列表（只能读待审核）。
2. 成员关系失效后，即使授权行还在，也必须拒绝。
"""
import uuid

from sqlalchemy import select

from app.models.child import ChildProfile
from app.models.family import FamilyMember
from app.models.user import User
from app.services import access_service
from tests.conftest import auth, create_child, register


def _uid(db, email):
    return db.scalar(select(User).where(User.email == email))


def test_review_only_cannot_read_accepted_list(client, db):
    """只给 review_memory：能看待审核，不能看已记住。"""
    email = "reviewonly@example.com"
    token = register(client, email=email)
    child_id = create_child(client, token, "审核范围测试").json()["id"]
    user = _uid(db, email)
    child = db.get(ChildProfile, uuid.UUID(child_id))

    # 收掉 read_chat，只留 review_memory
    access_service.revoke(db, family_id=child.family_id, child_id=child.id,
                          user_id=user.id, permission="read_chat", actor_id=user.id)
    db.commit()

    assert client.get(f"/api/v1/children/{child_id}/memories?status=pending",
                      headers=auth(token)).status_code == 200
    assert client.get(f"/api/v1/children/{child_id}/memories?status=accepted",
                      headers=auth(token)).status_code == 403
    assert client.get(f"/api/v1/children/{child_id}/memories",
                      headers=auth(token)).status_code == 403


def test_membership_removal_blocks_even_with_grant(client, db):
    """成员关系没了，授权行还在也不能用（不再依赖外围接口间接挡）。"""
    email = "leftmember@example.com"
    token = register(client, email=email)
    child_id = create_child(client, token, "离组成员测试").json()["id"]
    user = _uid(db, email)
    child = db.get(ChildProfile, uuid.UUID(child_id))

    assert client.get(f"/api/v1/children/{child_id}/conversations",
                      headers=auth(token)).status_code == 200

    # 直接删掉成员关系（模拟被移出家庭），授权行保留
    db.query(FamilyMember).filter(FamilyMember.user_id == user.id).delete()
    db.commit()

    assert access_service.has_permission(
        db, family_id=child.family_id, child_id=child.id,
        user_id=user.id, permission="read_chat") is False
    assert client.get(f"/api/v1/children/{child_id}/conversations",
                      headers=auth(token)).status_code in (403, 404)
