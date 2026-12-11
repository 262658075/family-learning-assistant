"""审计补记设备信息（迁移 0017）。

单家庭部署下全家共用一个后台密码，审计的 `actor_user_id` 永远是同一个家庭管理员。
补救是记设备：client_ip + user_agent，做到「不分人、但分设备」。

覆盖：
- 读聊天成功 / 被拒都要带设备信息；
- `X-Forwarded-For` 第一跳优先，没有就退回直连地址；
- 超长 User-Agent 截断到列宽；
- 后台任务 / 脚本直调没有请求上下文时，两列是 NULL（事实，不是缺陷）；
- 审计查询接口把设备信息返回出来。
"""
import uuid

from sqlalchemy import select

from app.models.access_audit import AccessAuditLog
from app.services import audit_service
from tests.conftest import auth, create_child, register

PHONE_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148"


def _conv(client, token, child_id):
    return client.post(f"/api/v1/children/{child_id}/conversations",
                       headers=auth(token), json={}).json()["id"]


def _rows(db, child_id):
    db.expire_all()
    return db.scalars(select(AccessAuditLog).where(
        AccessAuditLog.child_id == uuid.UUID(child_id))).all()


def test_success_read_records_device(client, db):
    token = register(client, email="device-read@example.com")
    child_id = create_child(client, token, "设备读取").json()["id"]
    conv = _conv(client, token, child_id)

    r = client.get(f"/api/v1/conversations/{conv}/messages",
                   headers={**auth(token),
                            "X-Forwarded-For": "192.168.1.77, 10.0.0.1",
                            "User-Agent": PHONE_UA})
    assert r.status_code == 200

    rows = [a for a in _rows(db, child_id) if a.action == "read_messages"]
    assert rows, "读消息应该留审计"
    assert rows[-1].client_ip == "192.168.1.77"      # 只取第一跳
    assert rows[-1].user_agent == PHONE_UA


def test_denied_read_records_device(client, db):
    """被拒也要能看出是哪台设备来试的。"""
    token = register(client, email="device-parent@example.com")
    child_id = create_child(client, token, "设备拒绝").json()["id"]
    conv = _conv(client, token, child_id)

    client.post("/api/v1/auth/register", json={
        "email": "device-collab@example.com", "password": "LocalOnly-ChangeThis123!",
        "display_name": "协作者", "family_name": "协作者家"})
    from app.models.family import FamilyMember
    from app.models.user import User
    parent = db.scalar(select(User).where(User.email == "device-parent@example.com"))
    member = db.scalar(select(FamilyMember).where(FamilyMember.user_id == parent.id))
    collab = db.scalar(select(User).where(User.email == "device-collab@example.com"))
    db.add(FamilyMember(family_id=member.family_id, user_id=collab.id, role="collaborator"))
    db.commit()
    collab_token = client.post("/api/v1/auth/login", json={
        "email": "device-collab@example.com",
        "password": "LocalOnly-ChangeThis123!"}).json()["access_token"]

    r = client.get(f"/api/v1/conversations/{conv}/messages",
                   headers={"Authorization": f"Bearer {collab_token}",
                            "X-Family-Id": str(member.family_id),
                            "X-Forwarded-For": "192.168.1.90",
                            "User-Agent": "curl/8.5.0"})
    assert r.status_code == 403

    denied = [a for a in _rows(db, child_id)
              if a.action == "read_messages" and a.result == "denied"]
    assert denied, "被拒也要留痕"
    assert denied[-1].client_ip == "192.168.1.90"
    assert denied[-1].user_agent == "curl/8.5.0"


def test_falls_back_to_direct_peer_without_forwarded_header(client, db):
    token = register(client, email="device-direct@example.com")
    child_id = create_child(client, token, "设备直连").json()["id"]
    conv = _conv(client, token, child_id)

    r = client.get(f"/api/v1/conversations/{conv}/messages", headers=auth(token))
    assert r.status_code == 200

    rows = [a for a in _rows(db, child_id) if a.action == "read_messages"]
    assert rows[-1].client_ip            # 没有 XFF 时用直连地址，不能是空
    assert rows[-1].user_agent


def test_long_user_agent_is_truncated(client, db):
    token = register(client, email="device-long@example.com")
    child_id = create_child(client, token, "设备超长").json()["id"]
    conv = _conv(client, token, child_id)

    long_ua = "X" * 900
    r = client.get(f"/api/v1/conversations/{conv}/messages",
                   headers={**auth(token), "User-Agent": long_ua})
    assert r.status_code == 200

    rows = [a for a in _rows(db, child_id) if a.action == "read_messages"]
    assert len(rows[-1].user_agent) == 500


def test_service_call_without_request_context_leaves_null(db):
    """后台任务、脚本直调没有请求上下文：两列是 NULL，而不是编一个值。"""
    from app.models.family import Family
    from app.models.user import User

    user = User(email="device-nocontext@example.com", password_hash="x", display_name="无上下文")
    db.add(user)
    db.flush()
    family = Family(name="无上下文家")
    db.add(family)
    db.flush()
    from app.models.child import ChildProfile
    child = ChildProfile(family_id=family.id, display_name="无上下文孩子")
    db.add(child)
    db.flush()

    audit_service.log_access(db, family_id=family.id, child_id=child.id,
                             actor_user_id=user.id, action="read_messages",
                             target_type="conversation")
    db.commit()

    row = db.scalars(select(AccessAuditLog).where(
        AccessAuditLog.child_id == child.id)).one()
    assert row.client_ip is None
    assert row.user_agent is None


def test_explicit_device_args_win_over_context(client, db):
    """显式传参优先于上下文（给后台任务补记来源用）。"""
    token = register(client, email="device-explicit@example.com")
    child_id = create_child(client, token, "设备显式").json()["id"]
    conv = _conv(client, token, child_id)
    client.get(f"/api/v1/conversations/{conv}/messages", headers=auth(token))

    from app.models.family import Family
    family = db.scalar(select(Family))
    audit_service.log_access(db, family_id=family.id, child_id=uuid.UUID(child_id),
                             actor_user_id=None, action="read_messages",
                             target_type="conversation",
                             client_ip="127.0.0.1", user_agent="backup-job")
    db.commit()

    rows = [a for a in _rows(db, child_id) if a.user_agent == "backup-job"]
    assert rows and rows[-1].client_ip == "127.0.0.1"


def test_audit_api_returns_device_fields(client, db):
    token = register(client, email="device-api@example.com")
    child_id = create_child(client, token, "设备接口").json()["id"]
    conv = _conv(client, token, child_id)
    client.get(f"/api/v1/conversations/{conv}/messages",
               headers={**auth(token), "X-Forwarded-For": "192.168.1.55",
                        "User-Agent": PHONE_UA})

    r = client.get(f"/api/v1/children/{child_id}/access-audit", headers=auth(token))
    assert r.status_code == 200, r.text
    items = r.json()["items"]
    assert items, "审计接口应该返回记录"
    hit = [i for i in items if i["action"] == "read_messages"]
    assert hit[0]["client_ip"] == "192.168.1.55"
    assert hit[0]["user_agent"] == PHONE_UA
