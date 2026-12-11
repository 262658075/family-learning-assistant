"""规则 D：孩子能看见「谁有权看我的聊天 / 审我的记忆」；以及跨孩子隔离。"""
import uuid

from sqlalchemy import select

from app.models.family import FamilyMember
from app.models.user import User
from app.services import access_service
from tests.conftest import auth, create_child, register


def _other_family_member(client, db, token, email):
    """造一个加入同一家庭的协作者（邀请 API 还没做，直接写成员关系）。

    返回 (协作者 token, 目标家庭 id)。协作者注册时自建了一个家庭，所以调接口要带 X-Family-Id。
    """
    reg = client.post("/api/v1/auth/register", json={
        "email": email, "password": "Collab-Password-2026!",
        "display_name": "协作者", "family_name": "协作者的家"})
    assert reg.status_code == 201, reg.text
    me = db.scalar(select(User).where(User.id == uuid.UUID(
        client.get("/api/v1/auth/me", headers=auth(token)).json()["id"])))
    my_member = db.scalar(select(FamilyMember).where(FamilyMember.user_id == me.id))
    collab = db.scalar(select(User).where(User.email == email))
    db.add(FamilyMember(family_id=my_member.family_id, user_id=collab.id, role="collaborator"))
    db.commit()
    collab_token = client.post("/api/v1/auth/login", json={
        "email": email, "password": "Collab-Password-2026!"}).json()["access_token"]
    return collab_token, str(my_member.family_id)


def test_child_can_see_who_has_sensitive_access(client, db):
    token = register(client, email="vis-parent@example.com")
    create_child(client, token, "可见性测试")

    kid_email = "vis-kid@example.com"
    # 另建一个带账号的孩子（现有孩子补账号要走密码重置，这里不铺）
    child2 = client.post("/api/v1/children", headers=auth(token), json={
        "display_name": "可见性孩子2", "grade": "小学四年级", "preferred_language": "zh-CN",
        "child_email": kid_email, "child_password": "Kid-Password-2026!"})
    assert child2.status_code == 201
    child2_id = child2.json()["id"]

    # 建档人给自己补 review_memory（规则 C），才能看敏感明细
    me = client.get("/api/v1/auth/me", headers=auth(token)).json()["id"]
    grant = client.post(f"/api/v1/children/{child2_id}/permissions", headers=auth(token),
                        json={"user_id": me, "permission": "review_memory", "granted": True,
                              "confirm_self_grant": True, "reason": "测试：家长要审核记忆"})
    assert grant.status_code == 200, grant.text

    kid_token = client.post("/api/v1/auth/login", json={
        "email": kid_email, "password": "Kid-Password-2026!"}).json()["access_token"]
    kid_headers = {"Authorization": f"Bearer {kid_token}"}

    # 家长（有 review_memory）能看敏感明细
    r = client.get(f"/api/v1/children/{child2_id}/sensitive-permissions", headers=auth(token))
    assert r.status_code == 200, r.text
    perms = {i["permission"] for i in r.json()["items"]}
    assert perms <= {"read_chat", "review_memory"}
    assert "review_memory" in perms
    # 透明度：要知道是谁批准的（这里是家长自己授的）
    assert all(i["granted_by_display_name"] for i in r.json()["items"])
    assert r.json()["scope"] == "current"

    # 孩子本人也能看
    r = client.get(f"/api/v1/children/{child2_id}/sensitive-permissions", headers=kid_headers)
    assert r.status_code == 200, r.text
    assert r.json()["child_name"] == "可见性孩子2"


def test_collaborator_cannot_see_sensitive_list(client, db):
    token = register(client, email="vis-parent2@example.com")
    child_id = create_child(client, token, "协作者测试").json()["id"]
    collab_token, family_id = _other_family_member(client, db, token, "vis-collab@example.com")
    r = client.get(f"/api/v1/children/{child_id}/sensitive-permissions",
                   headers={"Authorization": f"Bearer {collab_token}",
                            "X-Family-Id": family_id})
    assert r.status_code == 403


def test_child_cannot_see_other_child_sensitive_list(client, db):
    token = register(client, email="vis-parent3@example.com")
    child_id = create_child(client, token, "孩子A").json()["id"]
    other = client.post("/api/v1/children", headers=auth(token), json={
        "display_name": "孩子B", "grade": "小学四年级", "preferred_language": "zh-CN",
        "child_email": "vis-kid-b@example.com", "child_password": "Kid-Password-2026!"})
    other_id = other.json()["id"]
    kid_token = client.post("/api/v1/auth/login", json={
        "email": "vis-kid-b@example.com", "password": "Kid-Password-2026!"}).json()["access_token"]
    # 孩子B 想看孩子A 的敏感明细 → 403
    r = client.get(f"/api/v1/children/{child_id}/sensitive-permissions",
                   headers={"Authorization": f"Bearer {kid_token}"})
    assert r.status_code == 403


def test_cross_child_management_is_blocked(client, db):
    """A 孩子的管理员不能拿 B 孩子的授权去给别人发权。"""
    token = register(client, email="cross-@example.com")
    a = create_child(client, token, "甲").json()["id"]
    b = create_child(client, token, "乙").json()["id"]
    collab_token, family_id = _other_family_member(client, db, token, "cross-collab@example.com")
    collab = db.scalar(select(User).where(User.email == "cross-collab@example.com"))

    # 甲：有 manage_permissions → 能授权
    r = client.post(f"/api/v1/children/{a}/permissions", headers=auth(token),
                    json={"user_id": str(collab.id), "permission": "read_chat", "granted": True})
    assert r.status_code == 200
    # 乙：协作者没有乙的 manage_permissions → 403（即使他刚在甲上被授了 read_chat）
    r = client.post(f"/api/v1/children/{b}/permissions",
                    headers={"Authorization": f"Bearer {collab_token}", "X-Family-Id": family_id},
                    json={"user_id": str(collab.id), "permission": "manage_permissions", "granted": True})
    assert r.status_code == 403, r.text


def test_service_layer_rejects_child_manage_grant(client, db):
    """纵深防御：即使绕过 API，Service 层也不许给孩子管理权限。"""
    token = register(client, email="svc-@example.com")
    child_id = create_child(client, token, "服务层").json()["id"]
    kid = client.post("/api/v1/children", headers=auth(token), json={
        "display_name": "服务层孩子", "grade": "小学四年级", "preferred_language": "zh-CN",
        "child_email": "svc-kid@example.com", "child_password": "Kid-Password-2026!"}).json()
    kid_user = db.scalar(select(User).where(User.email == "svc-kid@example.com"))
    from app.models.child import ChildProfile
    child = db.get(ChildProfile, uuid.UUID(child_id))
    for perm in ("manage_profile", "manage_permissions", "review_memory"):
        try:
            access_service.grant(db, family_id=child.family_id, child_id=child.id,
                                 user_id=kid_user.id, permission=perm)
            raise AssertionError(f"应当拒绝给孩子授予 {perm}")
        except ValueError:
            db.rollback()
