"""审计防篡改：哈希链 + 只追加 + 保留策略（迁移 0018）。

覆盖：
- 写进去的审计行自动成链（seq 单调、prev_hash 指向前一条）；
- 伪造一行（prev_hash 或 row_hash 不对）能被 `verify_chain` 定位出来；
- 删掉中间一行能被发现（链断）；
- 改字段：SQLite 上能改（没有触发器）→ 靠哈希发现；PostgreSQL 上触发器直接拦下；
- 保留策略只删最老的前缀并留锚点，删完链仍然可验；
- 保留策略之后继续写，链继续可验；
- 自检接口只给家庭后台管理员。
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text

from app.models.access_audit import AccessAuditLog, AuditRetentionAnchor
from app.models.child import ChildProfile
from app.models.family import Family, FamilyMember
from app.models.user import User
from app.services import audit_chain, audit_service
from tests.conftest import auth, create_child, register


def _is_pg(db) -> bool:
    return db.get_bind().dialect.name == "postgresql"


def _maintenance_on(db):
    """PG 上删审计行必须先开这个开关（只有保留策略清理能开）。"""
    if _is_pg(db):
        db.execute(text("SET LOCAL companion.audit_maintenance = 'on'"))


def _seed(db, n=3, *, created_at=None):
    user = User(email=f"chain-{uuid.uuid4().hex[:8]}@example.com",
                password_hash="x", display_name="链")
    db.add(user)
    db.flush()
    family = Family(name="链家")
    db.add(family)
    db.flush()
    child = ChildProfile(family_id=family.id, display_name="链孩子")
    db.add(child)
    db.flush()
    rows = []
    for i in range(n):
        rows.append(audit_chain.append_row(
            db, family_id=family.id, child_id=child.id, actor_user_id=user.id,
            action="read_messages", target_type="conversation",
            client_ip=f"192.168.1.{i + 1}", user_agent="pytest",
            created_at=created_at,
        ))
    db.commit()
    return family, child, user, rows


def test_rows_are_linked_in_order(db):
    _family, _child, _user, rows = _seed(db, 3)
    assert [r.seq for r in rows] == [1, 2, 3]
    assert rows[0].prev_hash == audit_chain.GENESIS_HASH
    assert rows[1].prev_hash == rows[0].row_hash
    assert rows[2].prev_hash == rows[1].row_hash
    assert all(r.row_hash and len(r.row_hash) == 64 for r in rows)
    assert all(r.chain_version == audit_chain.CHAIN_VERSION for r in rows)


def test_verify_ok_on_fresh_chain(db):
    _seed(db, 4)
    report = audit_chain.verify_chain(db)
    assert report["ok"] is True
    assert report["checked"] == 4
    assert report["anchored"] is False


def test_verify_detects_wrong_row_hash(db):
    """伪造一行：prev_hash 接得上，但 row_hash 和内容对不上（INSERT 不被触发器拦）。"""
    family, child, user, rows = _seed(db, 2)
    head_hash = rows[-1].row_hash
    db.add(AccessAuditLog(
        id=uuid.uuid4(), seq=99, family_id=family.id, child_id=child.id,
        actor_user_id=user.id, action="read_messages", target_type="conversation",
        result="success", created_at=datetime.now(timezone.utc),
        chain_version=1, prev_hash=head_hash, row_hash="f" * 64,
    ))
    db.commit()

    report = audit_chain.verify_chain(db)
    assert report["ok"] is False
    assert report["broken_at_seq"] == 99
    assert "row_hash" in report["reason"]


def test_verify_detects_broken_link(db):
    """伪造一行：prev_hash 接不上（像是中间被插了假记录）。"""
    family, child, user, _rows = _seed(db, 2)
    db.add(AccessAuditLog(
        id=uuid.uuid4(), seq=50, family_id=family.id, child_id=child.id,
        actor_user_id=user.id, action="read_messages", target_type="conversation",
        result="success", created_at=datetime.now(timezone.utc),
        chain_version=1, prev_hash="a" * 64, row_hash="b" * 64,
    ))
    db.commit()

    report = audit_chain.verify_chain(db)
    assert report["ok"] is False
    assert report["broken_at_seq"] == 50
    assert "prev_hash" in report["reason"]


def test_verify_detects_deleted_middle_row(db):
    """删掉中间一行：后面那行的 prev_hash 就对不上了。"""
    _family, _child, _user, rows = _seed(db, 3)
    _maintenance_on(db)
    db.execute(text("DELETE FROM access_audit_logs WHERE seq = 2"))
    db.commit()

    report = audit_chain.verify_chain(db)
    assert report["ok"] is False
    assert report["broken_at_seq"] == 3
    assert "prev_hash" in report["reason"]


def test_field_tamper_is_caught_or_blocked(db):
    """改字段：SQLite 没有触发器 → 靠哈希抓出来；PG 上触发器直接拦下。"""
    _family, _child, _user, rows = _seed(db, 3)
    target = rows[1]
    try:
        db.execute(text("UPDATE access_audit_logs SET action = 'read_conversations'"
                        " WHERE seq = :seq"), {"seq": target.seq})
        db.commit()
    except Exception as exc:                      # PG：只追加触发器
        db.rollback()
        assert "只追加" in str(exc)
        return

    report = audit_chain.verify_chain(db)
    assert report["ok"] is False
    assert report["broken_at_seq"] == target.seq
    assert "row_hash" in report["reason"]


def test_trigger_blocks_update_and_delete_on_pg(db):
    if not _is_pg(db):
        pytest.skip("只追加触发器只在 PostgreSQL 上（SQLite 测试库走 create_all）")
    _family, _child, _user, rows = _seed(db, 2)

    with pytest.raises(Exception) as upd:
        db.execute(text("UPDATE access_audit_logs SET result = 'denied' WHERE seq = 1"))
        db.commit()
    db.rollback()
    assert "只追加" in str(upd.value)

    with pytest.raises(Exception) as dele:
        db.execute(text("DELETE FROM access_audit_logs WHERE seq = 1"))
        db.commit()
    db.rollback()
    assert "只追加" in str(dele.value)

    # 开关打开之后才允许删（保留策略走的就是这条路）
    _maintenance_on(db)
    db.execute(text("DELETE FROM access_audit_logs WHERE seq = 1"))
    db.commit()
    assert db.scalar(select(AccessAuditLog).where(AccessAuditLog.seq == 1)) is None


def test_purge_keeps_chain_verifiable(db):
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=100)
    _family, _child, _user, rows = _seed(db, 3, created_at=old)
    audit_chain.append_row(db, family_id=rows[0].family_id, child_id=rows[0].child_id,
                           actor_user_id=rows[0].actor_user_id, action="read_messages",
                           target_type="conversation", client_ip="192.168.1.9",
                           user_agent="pytest")
    audit_chain.append_row(db, family_id=rows[0].family_id, child_id=rows[0].child_id,
                           actor_user_id=rows[0].actor_user_id, action="read_messages",
                           target_type="conversation", client_ip="192.168.1.10",
                           user_agent="pytest")
    db.commit()

    result = audit_chain.purge_older_than(db, days=30)
    db.commit()
    assert result["deleted"] == 3
    assert result["purged_through_seq"] == 3

    report = audit_chain.verify_chain(db)
    assert report["ok"] is True, report
    assert report["checked"] == 2
    assert report["anchored"] is True
    assert report["anchor_seq"] == 3

    anchors = db.scalars(select(AuditRetentionAnchor)).all()
    assert len(anchors) == 1
    assert anchors[0].rows_deleted == 3
    assert anchors[0].retention_days == 30


def test_purge_only_deletes_a_prefix(db):
    """时钟回拨导致「老 seq 却是新时间」时，宁可多删也不从链中间挖洞。"""
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=100)
    family, child, user, _ = _seed(db, 1, created_at=old)
    audit_chain.append_row(db, family_id=family.id, child_id=child.id, actor_user_id=user.id,
                           action="read_messages", target_type="conversation",
                           client_ip="192.168.1.50", user_agent="pytest")   # seq2：时间是现在
    audit_chain.append_row(db, family_id=family.id, child_id=child.id, actor_user_id=user.id,
                           action="read_messages", target_type="conversation",
                           client_ip="192.168.1.51", user_agent="pytest",
                           created_at=old)                                    # seq3：又是老时间
    db.commit()

    result = audit_chain.purge_older_than(db, days=30)
    db.commit()
    # 删到 seq3 为止，seq2 虽然时间是现在也一起删了 —— 换来的是链不断
    assert result["deleted"] == 3
    assert result["purged_through_seq"] == 3
    assert db.scalar(select(AccessAuditLog).where(AccessAuditLog.seq == 2)) is None

    report = audit_chain.verify_chain(db)
    assert report["ok"] is True, report
    assert report["checked"] == 0


def test_purge_rejects_zero_days(db):
    _seed(db, 1)
    with pytest.raises(ValueError):
        audit_chain.purge_older_than(db, days=0)


def test_chain_continues_after_purge(db):
    old = datetime.now(timezone.utc) - timedelta(days=100)
    family, child, user, _ = _seed(db, 2, created_at=old)
    audit_chain.purge_older_than(db, days=30)
    db.commit()

    audit_chain.append_row(db, family_id=family.id, child_id=child.id, actor_user_id=user.id,
                           action="read_messages", target_type="conversation",
                           client_ip="192.168.1.77", user_agent="pytest")
    db.commit()

    report = audit_chain.verify_chain(db)
    assert report["ok"] is True, report
    assert report["checked"] == 1


def test_audit_service_writes_chained_rows(db):
    """业务侧的入口 log_access 也必须走链（不能有人绕过链直接写表）。"""
    family, child, user, _ = _seed(db, 0)
    audit_service.log_access(db, family_id=family.id, child_id=child.id,
                             actor_user_id=user.id, action="read_messages",
                             target_type="conversation",
                             client_ip="127.0.0.1", user_agent="svc")
    db.commit()

    row = db.scalars(select(AccessAuditLog)).one()
    assert row.seq == 1
    assert row.prev_hash == audit_chain.GENESIS_HASH
    assert row.row_hash
    assert audit_chain.verify_chain(db)["ok"] is True


def test_verify_endpoint_owner_only(client, db):
    token = register(client, email="chain-owner@example.com")
    child_id = create_child(client, token, "链孩子").json()["id"]
    conv = client.post(f"/api/v1/children/{child_id}/conversations",
                       headers=auth(token), json={}).json()["id"]
    client.get(f"/api/v1/conversations/{conv}/messages", headers=auth(token))

    # 还没设后台管理员：任何人都不能自检
    r = client.get("/api/v1/audit/chain/verify", headers=auth(token))
    assert r.status_code == 403, r.text

    owner = db.scalar(select(User).where(User.email == "chain-owner@example.com"))
    family = db.scalar(select(Family))
    family.console_owner_user_id = owner.id
    db.commit()

    r = client.get("/api/v1/audit/chain/verify", headers=auth(token))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["checked"] >= 1

    # 另一个人（协作者）不能自检
    client.post("/api/v1/auth/register", json={
        "email": "chain-collab@example.com", "password": "LocalOnly-ChangeThis123!",
        "display_name": "协作者", "family_name": "别人家"})
    collab = db.scalar(select(User).where(User.email == "chain-collab@example.com"))
    db.add(FamilyMember(family_id=family.id, user_id=collab.id, role="collaborator"))
    db.commit()
    collab_token = client.post("/api/v1/auth/login", json={
        "email": "chain-collab@example.com",
        "password": "LocalOnly-ChangeThis123!"}).json()["access_token"]
    r = client.get("/api/v1/audit/chain/verify",
                   headers={"Authorization": f"Bearer {collab_token}",
                            "X-Family-Id": str(family.id)})
    assert r.status_code == 403, r.text
