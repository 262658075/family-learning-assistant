"""清理历史测试家庭：审计行必须原样保留（迁移 0020 + `app.cli.family_cleanup`）。

要点：
- 审计表**不再有外键**：删家庭/删孩子/删账号既不能连带删审计行，也不能把审计字段改成 NULL
  （`row_hash` 覆盖这些字段，改了就是断链）；
- 清理前链必须是好的，删完必须还好，不好就整体回滚；
- 不许删设了后台密码的家庭；保留家庭的记忆不许引用待删记忆（会被 SET NULL 改写）。
"""
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, select, text

from app.cli import family_cleanup
from app.models.access_audit import AccessAuditLog
from app.models.child import ChildProfile
from app.models.child_permission import ChildPermissionEvent
from app.models.conversation import Conversation, Message
from app.models.family import Family, FamilyMember
from app.models.memory import MemoryEvent
from app.models.user import User
from app.services import audit_chain


def _seed_family(db, name: str, *, audit_rows: int = 2):
    user = User(email=f"clean-{uuid.uuid4().hex[:8]}@example.com",
                password_hash="x", display_name=f"{name}家长")
    db.add(user)
    db.flush()
    fam = Family(name=name)
    db.add(fam)
    db.flush()
    db.add(FamilyMember(family_id=fam.id, user_id=user.id, role="parent"))
    db.flush()
    child = ChildProfile(family_id=fam.id, display_name=f"{name}孩子")
    db.add(child)
    db.flush()
    for i in range(audit_rows):
        audit_chain.append_row(
            db, family_id=fam.id, child_id=child.id, actor_user_id=user.id,
            action="read_messages", target_type="conversation",
            client_ip=f"10.0.0.{i + 1}", user_agent="pytest")
    db.commit()
    return fam, child, user


def _audit_count(db) -> int:
    return db.scalar(select(func.count()).select_from(AccessAuditLog)) or 0


def _message(db, fam, child, *, content="我在学分数，通分老是搞错"):
    conv = Conversation(family_id=fam.id, child_id=child.id)
    db.add(conv)
    db.flush()
    msg = Message(conversation_id=conv.id, family_id=fam.id, child_id=child.id,
                  seq=1, role="user", content=content)
    db.add(msg)
    db.flush()
    return msg


def test_audit_table_has_no_foreign_keys(db):
    """审计表不能有外键：有 CASCADE 就会连带删行，有 SET NULL 就会改写行 —— 两者都断链。"""
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        n = db.execute(text(
            "SELECT count(*) FROM pg_constraint"
            " WHERE conrelid = 'access_audit_logs'::regclass AND contype = 'f'"
        )).scalar()
    else:
        ddl = db.execute(text(
            "SELECT sql FROM sqlite_master"
            " WHERE type = 'table' AND name = 'access_audit_logs'"
        )).scalar() or ""
        n = 1 if "REFERENCES" in ddl.upper() else 0
    assert n == 0, "access_audit_logs 上还有外键，删家庭/删账号会连带删或改审计行"


def test_deleting_a_family_keeps_audit_rows_and_chain(db):
    keep_fam, _keep_child, keep_user = _seed_family(db, "保留家")
    junk_fam, junk_child, junk_user = _seed_family(db, "测试家")
    # 先把 id 取出来：删完之后这些 ORM 对象已经过期，再读属性会抛 ObjectDeletedError
    keep_id, junk_fam_id = keep_fam.id, junk_fam.id
    junk_child_id, junk_user_id, keep_user_id = junk_child.id, junk_user.id, keep_user.id
    before = _audit_count(db)

    summary = family_cleanup.run(db, [keep_id])
    db.commit()

    assert summary["counts"]["families"] == 1
    assert db.get(Family, junk_fam_id) is None
    assert db.get(ChildProfile, junk_child_id) is None
    assert db.get(User, junk_user_id) is None          # 孤儿账号被清掉
    assert db.get(User, keep_user_id) is not None      # 保留家庭的账号不动

    # 审计行一行没少、字段一个没改，链照样验得过
    assert _audit_count(db) == before
    assert db.scalar(select(func.count()).select_from(AccessAuditLog)
                     .where(AccessAuditLog.family_id == junk_fam_id)) == 2
    assert db.scalar(select(func.count()).select_from(AccessAuditLog)
                     .where(AccessAuditLog.actor_user_id == junk_user_id)) == 2
    assert audit_chain.verify_chain(db)["ok"] is True


def test_permission_events_survive_cleanup(db):
    """授权事件表是**只追加**的（`trg_permission_events_immutable`，连开关都没有）。

    真删时第一次就栽在这里：CLI 想去删授权事件 → 触发器直接拒 → 整体回滚。
    现在的规矩是历史证据表一行都不碰，清理照样能完成。
    """
    keep_fam, _c, _u = _seed_family(db, "保留家")
    junk_fam, junk_child, junk_user = _seed_family(db, "测试家")
    keep_id, junk_fam_id, junk_child_id, junk_user_id = (
        keep_fam.id, junk_fam.id, junk_child.id, junk_user.id)
    ev = ChildPermissionEvent(family_id=junk_fam_id, child_id=junk_child_id,
                              target_user_id=junk_user_id, permission="read_chat",
                              action="grant", reason="pytest")
    db.add(ev)
    db.commit()
    ev_id = ev.id

    summary = family_cleanup.run(db, [keep_id])
    db.commit()

    assert summary["history_rows_kept"]["child_permission_events"] == 1
    assert db.get(Family, junk_fam_id) is None            # 家庭确实删掉了
    assert db.get(ChildPermissionEvent, ev_id) is not None  # 授权事件原样保留
    assert audit_chain.verify_chain(db)["ok"] is True


def test_dry_run_orphan_count_matches_real_run(db):
    """dry-run 报的孤儿账号数必须等于真删的结果。

    第一版就是这里不一致：dry-run 按「待删家庭的历史行不保护账号」算（63 个），
    真删却把保留下来的授权事件行引用的账号也算成受保护（只删了 1 个）。
    """
    keep_fam, _c, _u = _seed_family(db, "保留家")
    junk_fam, junk_child, junk_user = _seed_family(db, "测试家")
    keep_id = keep_fam.id
    db.add(ChildPermissionEvent(family_id=junk_fam.id, child_id=junk_child.id,
                                target_user_id=junk_user.id, permission="read_chat",
                                action="grant", reason="pytest"))
    db.commit()

    plan = family_cleanup.run(db, [keep_id], dry_run=True)
    db.rollback()
    real = family_cleanup.run(db, [keep_id])
    db.commit()

    assert plan["orphan_users_would_delete"] == real["orphan_users_deleted"]


def test_prune_orphan_users_only(db):
    """家庭已经清过、只剩孤儿账号：`prune_orphan_users` 只清账号，历史证据表不动。"""
    keep_fam, _c, keep_user = _seed_family(db, "保留家")
    stray = User(email=f"stray-{uuid.uuid4().hex[:8]}@example.com",
                 password_hash="x", display_name="孤儿")
    db.add(stray)
    db.commit()
    keep_id, keep_user_id, stray_id = keep_fam.id, keep_user.id, stray.id

    summary = family_cleanup.run(db, [keep_id], prune_orphan_users=True)
    db.commit()

    assert summary["counts"] == {}
    assert summary["orphan_users_deleted"] == 1
    assert db.get(User, stray_id) is None
    assert db.get(User, keep_user_id) is not None
    assert audit_chain.verify_chain(db)["ok"] is True


def test_dry_run_changes_nothing(db):
    keep_fam, _c, _u = _seed_family(db, "保留家")
    junk_fam, junk_child, junk_user = _seed_family(db, "测试家")
    before = _audit_count(db)

    summary = family_cleanup.run(db, [keep_fam.id], dry_run=True)
    db.rollback()

    assert summary["dry_run"] is True
    assert summary["counts"]["families"] == 1
    assert summary["audit_rows_pointing_at_deleted_families"] == 2
    assert db.get(Family, junk_fam.id) is not None
    assert db.get(ChildProfile, junk_child.id) is not None
    assert db.get(User, junk_user.id) is not None
    assert _audit_count(db) == before


def test_refuses_to_delete_the_console_family(db):
    keep_fam, _c, _u = _seed_family(db, "保留家")
    console_fam, _c2, _u2 = _seed_family(db, "后台家")
    console_fam.console_password_hash = "hash"
    db.commit()

    with pytest.raises(family_cleanup.CleanupRefused) as exc:
        family_cleanup.run(db, [keep_fam.id])
    assert "后台密码" in str(exc.value)
    db.rollback()
    assert db.get(Family, console_fam.id) is not None


def test_refuses_when_chain_is_already_broken(db):
    fam, child, user = _seed_family(db, "坏链家")
    db.add(AccessAuditLog(
        id=uuid.uuid4(), seq=99, family_id=fam.id, child_id=child.id,
        actor_user_id=user.id, action="read_messages", target_type="conversation",
        result="success", created_at=datetime.now(timezone.utc),
        chain_version=1, prev_hash="a" * 64, row_hash="b" * 64))
    db.commit()

    with pytest.raises(family_cleanup.ChainBroken) as exc:
        family_cleanup.run(db, [uuid.uuid4()])
    assert exc.value.after_delete is False
    db.rollback()


def test_refuses_when_kept_memory_references_doomed_memory(db):
    """保留家庭的记忆引用了待删记忆：删了会把它 SET NULL 改写，先让人工处理。"""
    keep_fam, keep_child, _u1 = _seed_family(db, "保留家")
    junk_fam, junk_child, _u2 = _seed_family(db, "测试家")

    junk_msg = _message(db, junk_fam, junk_child)
    junk_mem = MemoryEvent(family_id=junk_fam.id, child_id=junk_child.id, category="fact",
                           content="旧说法", source_message_id=junk_msg.id,
                           source_quote="通分", proposed_by="pytest")
    db.add(junk_mem)
    db.flush()

    keep_msg = _message(db, keep_fam, keep_child, content="我在学分数，通分搞错了")
    keep_mem = MemoryEvent(family_id=keep_fam.id, child_id=keep_child.id, category="fact",
                           content="新说法", source_message_id=keep_msg.id,
                           source_quote="通分", proposed_by="pytest",
                           corrected_from=junk_mem.id)
    db.add(keep_mem)
    db.commit()

    with pytest.raises(family_cleanup.CleanupRefused) as exc:
        family_cleanup.run(db, [keep_fam.id])
    assert "引用" in str(exc.value)
    db.rollback()
    assert db.get(MemoryEvent, junk_mem.id) is not None
