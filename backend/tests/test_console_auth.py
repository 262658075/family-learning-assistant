"""家庭后台（路由器式）：全家一个密码，只加前门，不动后门。

覆盖：
- 未设置时 status=false；设置后 status=true；不能重复设置；
- 设置时绑到**现有家庭**（不新建、不孤立已有数据），并给 owner 补齐现有孩子的六项授权；
- 没有任何家庭时，设置会建家庭 + 一个后台管理员账号；
- 凭后台密码登录拿到的令牌能正常用（/auth/me、读待审核记忆）；
- 之后新建的孩子，owner 自动全权（家长不用再点授权页）；
- 同家庭内孩子重名直接 409，不再悄悄变成「小明4」；
- 邮箱登录不受影响（additive）。
"""
import uuid

from sqlalchemy import select

from app.models.child_permission import ChildPermissionGrant
from app.models.family import Family, FamilyMember
from app.models.user import User
from app.services.access_service import PERMISSIONS
from tests.conftest import auth, register

PWD = "LocalOnly-ChangeThis123!"
CONSOLE_PWD = "Family-Console-2026!"


def _mkid(client, token, name="小明"):
    r = client.post("/api/v1/children", headers=auth(token), json={
        "display_name": name, "grade": "小学四年级", "preferred_language": "zh-CN"})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _active_permissions(db, *, family_id, child_id, user_id):
    """这个人在这个孩子身上「未撤销」的权限集合与依据集合。"""
    member = db.scalar(select(FamilyMember).where(
        FamilyMember.family_id == family_id,
        FamilyMember.user_id == user_id,
        FamilyMember.left_at.is_(None)))
    if member is None:
        return set(), set()
    rows = db.scalars(select(ChildPermissionGrant).where(
        ChildPermissionGrant.child_id == child_id,
        ChildPermissionGrant.family_member_id == member.id,
        ChildPermissionGrant.revoked_at.is_(None))).all()
    return {r.permission for r in rows}, {r.authorization_basis for r in rows}


def _me(client, token):
    r = client.get("/api/v1/auth/me", headers=auth(token))
    assert r.status_code == 200, r.text
    return r.json()


def test_status_false_then_true(client):
    assert client.get("/api/v1/auth/console/status").json() == {"configured": False}

    r = client.post("/api/v1/auth/console/setup", json={"password": CONSOLE_PWD})
    assert r.status_code == 200, r.text
    assert client.get("/api/v1/auth/console/status").json() == {"configured": True}


def test_setup_binds_existing_family_and_grants_all(client, db):
    """已有家庭和孩子：后台绑到现有家庭，owner 拿到现有孩子的全部六项。"""
    token = register(client, email="console-bind@example.com")
    child_id = _mkid(client, token)
    parent = _me(client, token)

    r = client.post("/api/v1/auth/console/setup", json={"password": CONSOLE_PWD})
    assert r.status_code == 200, r.text
    console_token = r.json()["access_token"]

    # owner 就是现有家长（不新建账号、不新建家庭）
    assert _me(client, console_token)["id"] == parent["id"]
    assert db.scalar(select(Family).where(Family.console_owner_user_id.is_not(None))) is not None

    perms, bases = _active_permissions(
        db, family_id=db.scalar(select(Family.id)), child_id=uuid.UUID(child_id),
        user_id=uuid.UUID(parent["id"]))
    assert perms == set(PERMISSIONS)
    assert "console" in bases

    # 邮箱登录不受影响
    assert client.post("/api/v1/auth/login", json={
        "email": "console-bind@example.com", "password": PWD}).status_code == 200


def test_setup_creates_family_when_none(client, db):
    r = client.post("/api/v1/auth/console/setup",
                    json={"password": CONSOLE_PWD, "family_name": "测试家"})
    assert r.status_code == 200, r.text
    me = _me(client, r.json()["access_token"])
    assert me["email"].endswith("@console.local")
    assert me["display_name"] == "家庭后台"
    assert db.scalar(select(Family).where(Family.name == "测试家")) is not None


def test_cannot_setup_twice(client):
    assert client.post("/api/v1/auth/console/setup",
                       json={"password": CONSOLE_PWD}).status_code == 200
    second = client.post("/api/v1/auth/console/setup", json={"password": "Another-Console-2026!"})
    assert second.status_code == 409, second.text


def test_console_login(client):
    client.post("/api/v1/auth/console/setup", json={"password": CONSOLE_PWD})

    bad = client.post("/api/v1/auth/console/login", json={"password": "wrong-password"})
    assert bad.status_code == 401, bad.text

    good = client.post("/api/v1/auth/console/login", json={"password": CONSOLE_PWD})
    assert good.status_code == 200, good.text
    assert _me(client, good.json()["access_token"])["email"]


def test_console_login_before_setup_is_404(client):
    assert client.post("/api/v1/auth/console/login",
                       json={"password": CONSOLE_PWD}).status_code == 404


def test_console_owner_can_review_memories(client, db, monkeypatch):
    """凭后台密码进来就能审核记忆 —— 不用再给自己授 review_memory。"""
    token = register(client, email="console-review@example.com")
    child_id = _mkid(client, token)
    me = _me(client, token)
    # 家长只补聊天三权（**不**给 review_memory），用来造一条待审核记忆
    for perm in ("create_chat", "send_message", "read_chat"):
        body = {"user_id": me["id"], "permission": perm, "granted": True}
        if perm == "read_chat":
            body["confirm_self_grant"] = True
            body["reason"] = "测试准备：家长要造一条待审核记忆"
        g = client.post(f"/api/v1/children/{child_id}/permissions",
                        headers=auth(token), json=body)
        assert g.status_code == 200, g.text

    conv = client.post(f"/api/v1/children/{child_id}/conversations",
                       headers=auth(token), json={}).json()["id"]
    client.post(f"/api/v1/conversations/{conv}/messages",
                headers=auth(token), json={"content": "我在学分数，通分老是搞错"})
    msg_id = [m for m in client.get(f"/api/v1/conversations/{conv}/messages",
                                    headers=auth(token)).json()
              if m["role"] == "user"][-1]["id"]

    # 假的提案器，直接给 JSON
    import app.api.v1.memories as mem_mod
    from app.ai.base import ChatResult

    class P:
        name = "fake"

        async def chat(self, messages, *, temperature=0.6, max_tokens=800):
            return ChatResult(content=('[{"category":"fact","content":"孩子在学分数",'
                                       '"quote":"通分老是搞错","confidence":0.8}]'),
                              model="fake-model")

    monkeypatch.setattr(mem_mod, "get_provider", lambda: P())
    saved = client.post(f"/api/v1/children/{child_id}/messages/{msg_id}/memory-proposals",
                        headers=auth(token))
    assert saved.status_code == 200, saved.text

    console_token = client.post("/api/v1/auth/console/setup",
                                json={"password": CONSOLE_PWD}).json()["access_token"]
    pending = client.get(f"/api/v1/children/{child_id}/memories?status=pending",
                         headers=auth(console_token))
    assert pending.status_code == 200, pending.text
    mem_id = pending.json()[0]["id"]
    r = client.post(f"/api/v1/memories/{mem_id}/review", headers=auth(console_token),
                    json={"decision": "accept"})
    assert r.status_code == 200, r.text


def test_new_child_auto_grants_console_owner(client, db):
    console_token = client.post("/api/v1/auth/console/setup",
                                json={"password": CONSOLE_PWD}).json()["access_token"]
    owner = _me(client, console_token)
    child_id = _mkid(client, console_token, name="新孩子")

    family = db.scalar(select(Family).where(Family.console_owner_user_id.is_not(None)))
    perms, bases = _active_permissions(db, family_id=family.id, child_id=uuid.UUID(child_id),
                                       user_id=uuid.UUID(owner["id"]))
    assert perms == set(PERMISSIONS)
    assert "console" in bases


def test_duplicate_child_name_in_family_is_409(client):
    """同家庭内重名：直接 409 让家长换名字，不再悄悄变成「小明4」。"""
    token = register(client, email="console-dup@example.com")
    _mkid(client, token, name="小明")
    again = client.post("/api/v1/children", headers=auth(token), json={
        "display_name": "小明", "grade": "小学四年级", "preferred_language": "zh-CN"})
    assert again.status_code == 409, again.text
    assert "换" in again.json()["detail"]


def test_console_change_password(client):
    console_token = client.post("/api/v1/auth/console/setup",
                                json={"password": CONSOLE_PWD}).json()["access_token"]

    wrong_old = client.post("/api/v1/auth/console/change-password", headers=auth(console_token),
                            json={"old_password": "nope", "new_password": "New-Console-2026!"})
    assert wrong_old.status_code == 400, wrong_old.text

    ok = client.post("/api/v1/auth/console/change-password", headers=auth(console_token),
                     json={"old_password": CONSOLE_PWD, "new_password": "New-Console-2026!"})
    assert ok.status_code == 200, ok.text

    # 旧密码失效、新密码可用
    assert client.post("/api/v1/auth/console/login",
                       json={"password": CONSOLE_PWD}).status_code == 401
    assert client.post("/api/v1/auth/console/login",
                       json={"password": "New-Console-2026!"}).status_code == 200


# ---------- 多个家庭时：装机的人自己选，不猜（12-07）----------

def test_setup_needs_explicit_family_when_multiple(client):
    """装机时库里常留着联调/评测数据：多个家庭不能再「自动判断绑哪个」。"""
    register(client, email="multi-a@example.com", family_name="A家")
    register(client, email="multi-b@example.com", family_name="B家")

    r = client.post("/api/v1/auth/console/setup", json={"password": CONSOLE_PWD})
    assert r.status_code == 409, r.text
    assert "个家庭" in r.json()["detail"] and "family_id" in r.json()["detail"]

    listing = client.get("/api/v1/auth/console/families")
    assert listing.status_code == 200, listing.text
    fams = listing.json()["families"]
    assert {f["name"] for f in fams} == {"A家", "B家"}
    assert all(f["members"] >= 1 and f["children"] >= 0 for f in fams)


def test_setup_binds_the_chosen_family_and_renames_it(client, db):
    register(client, email="pick-a@example.com", family_name="A家")
    token_b = register(client, email="pick-b@example.com", family_name="B家")
    child_b = _mkid(client, token_b, name="小明")
    parent_b = _me(client, token_b)

    fam_b = db.scalar(select(Family).where(Family.name == "B家"))
    r = client.post("/api/v1/auth/console/setup", json={
        "password": CONSOLE_PWD, "family_id": str(fam_b.id), "family_name": "家长的家"})
    assert r.status_code == 200, r.text

    # owner 是 B 家的家长，A 家没被绑上
    assert _me(client, r.json()["access_token"])["id"] == parent_b["id"]
    fam_a = db.scalar(select(Family).where(Family.name == "A家"))
    assert fam_a.console_password_hash is None

    # 填了家庭名字 = 把选中的那个家庭改名（装机时顺手把「我家吗」改成「家长的家」）
    db.refresh(fam_b)
    assert fam_b.name == "家长的家"

    perms, bases = _active_permissions(db, family_id=fam_b.id, child_id=uuid.UUID(child_b),
                                       user_id=uuid.UUID(parent_b["id"]))
    assert perms == set(PERMISSIONS)
    assert "console" in bases


def test_setup_unknown_family_id_is_404(client):
    register(client, email="unknown@example.com", family_name="某家")
    r = client.post("/api/v1/auth/console/setup", json={
        "password": CONSOLE_PWD, "family_id": str(uuid.uuid4())})
    assert r.status_code == 404, r.text


def test_console_families_hidden_after_setup(client):
    """设置完之后候选名单就关掉：不让家庭名单长期挂在局域网上。"""
    register(client, email="hidden@example.com", family_name="某家")
    assert client.get("/api/v1/auth/console/families").status_code == 200

    client.post("/api/v1/auth/console/setup", json={"password": CONSOLE_PWD})
    assert client.get("/api/v1/auth/console/families").status_code == 409
