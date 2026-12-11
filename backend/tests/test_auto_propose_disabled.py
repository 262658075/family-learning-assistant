"""自动提炼任务的停用边界（专项测试）。

conftest 全局关了 `auto_memory_proposal`，这里直接调 `_auto_propose` 并把它
打开的 SessionLocal 指向测试库，验证「停用后不写记忆」。
"""
import asyncio
import os
import uuid

import pytest

from sqlalchemy import select

from app.api.v1 import chat as chat_mod
from app.models.child import ChildProfile
from app.models.memory import MemoryEvent
from app.models.user import User
from tests.conftest import auth, create_child, register


def _setup(client, db, email, kid_email="auto-kid@example.com"):
    token = register(client, email=email)
    resp = client.post("/api/v1/children", headers=auth(token), json={
        "display_name": "自动提炼孩子", "grade": "小学四年级", "preferred_language": "zh-CN",
        "child_email": kid_email, "child_password": "Kid-Password-2026!"})
    assert resp.status_code == 201, resp.text
    child_id = resp.json()["id"]
    # 建档人默认只有管理两项，聊天三权要显式授（规则 C）
    me = client.get("/api/v1/auth/me", headers=auth(token)).json()["id"]
    for perm in ("create_chat", "send_message", "read_chat"):
        r = client.post(f"/api/v1/children/{child_id}/permissions", headers=auth(token),
                        json={"user_id": me, "permission": perm, "granted": True,
                              "confirm_self_grant": True, "reason": "测试需要授权"})
        assert r.status_code == 200, r.text
    conv = client.post(f"/api/v1/children/{child_id}/conversations",
                       headers=auth(token), json={}).json()["id"]
    client.post(f"/api/v1/conversations/{conv}/messages",
                headers=auth(token), json={"content": "我在学分数"})
    msgs = client.get(f"/api/v1/conversations/{conv}/messages", headers=auth(token)).json()
    msg_id = [m for m in msgs if m["role"] == "user"][-1]["id"]
    return token, child_id, msg_id


def _patch_provider(monkeypatch):
    async def fake_extract(provider, message):
        return [{"category": "fact", "content": "孩子在学分数",
                 "quote": "我在学分数", "confidence": 0.9}], None

    monkeypatch.setattr(chat_mod, "get_provider", lambda: object())
    monkeypatch.setattr(chat_mod.memory_service, "extract_proposals_async", fake_extract)


def _run(message_id):
    asyncio.run(chat_mod._auto_propose(uuid.UUID(message_id)))


def _pending_count(db, child_id):
    return len(db.scalars(
        select(MemoryEvent).where(MemoryEvent.child_id == uuid.UUID(child_id))).all())


def test_auto_propose_runs_when_active(client, db, session_factory, monkeypatch):
    """账号正常：任务真的会写 pending 记忆（证明下面两条不是空跑）。"""
    token, child_id, msg_id = _setup(client, db, "auto-ok@example.com", "auto-ok-kid@example.com")
    monkeypatch.setattr("app.core.database.SessionLocal", session_factory)
    _patch_provider(monkeypatch)

    _run(msg_id)
    db.expire_all()
    assert _pending_count(db, child_id) == 1


def test_auto_propose_skips_when_account_disabled(client, db, session_factory, monkeypatch):
    """孩子登录账号停用：不写记忆。"""
    token, child_id, msg_id = _setup(client, db, "auto-off@example.com", "auto-off-kid@example.com")
    monkeypatch.setattr("app.core.database.SessionLocal", session_factory)
    _patch_provider(monkeypatch)

    client.post(f"/api/v1/children/{child_id}/account/status",
                headers=auth(token), json={"active": False})
    _run(msg_id)
    db.expire_all()
    assert _pending_count(db, child_id) == 0


def test_auto_propose_skips_when_child_archived(client, db, session_factory, monkeypatch):
    """孩子档案停用（is_active=False，无 API，直接改库）：不写记忆。"""
    token, child_id, msg_id = _setup(client, db, "auto-arch@example.com", "auto-arch-kid@example.com")
    monkeypatch.setattr("app.core.database.SessionLocal", session_factory)
    _patch_provider(monkeypatch)

    child = db.get(ChildProfile, uuid.UUID(child_id))
    child.is_active = False
    db.commit()
    _run(msg_id)
    db.expire_all()
    assert _pending_count(db, child_id) == 0


def test_pg_guard_rejects_non_test_db():
    """库名不以 _test 结尾时，测试夹具必须拒绝（防止误删开发/生产库）。"""
    import pytest
    from tests.conftest import _safe_test_db_name

    with pytest.raises(RuntimeError):
        _safe_test_db_name("postgresql+psycopg://u:p@127.0.0.1:5432/companion")
    assert _safe_test_db_name(
        "postgresql+psycopg://u:p@127.0.0.1:5432/companion_test") == "companion_test"


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"),
                    reason="锁互斥需要真 PostgreSQL（SQLite 是单连接）")
def test_auto_propose_write_lock_blocks_disable(client, db, session_factory, monkeypatch):
    """写入阶段持锁时，另一事务（模拟暂停账号）必须等这把锁——用该事务自己的 PID 证明。"""
    import threading
    import time

    from sqlalchemy import select, text as sql_text

    token, child_id, msg_id = _setup(client, db, "auto-lock@example.com", "auto-lock-kid@example.com")
    monkeypatch.setattr("app.core.database.SessionLocal", session_factory)
    _patch_provider(monkeypatch)

    entered, release = threading.Event(), threading.Event()
    original = chat_mod.memory_service.store_proposals

    def slow_store(db_, **kwargs):
        entered.set()
        release.wait(5)
        return original(db_, **kwargs)

    monkeypatch.setattr(chat_mod.memory_service, "store_proposals", slow_store)

    task = threading.Thread(target=lambda: asyncio.run(
        chat_mod._auto_propose(uuid.UUID(msg_id))))
    task.start()
    assert entered.wait(5), "任务没有进入写入阶段"

    # 用独立 Session 模拟「暂停账号」：先锁同一条孩子行
    s_disable = session_factory()
    s_probe = session_factory()          # 专门查 pg_stat_activity，不和阻塞的连接共用
    disable_pid = s_disable.execute(sql_text("SELECT pg_backend_pid()")).scalar()
    errors: list = []

    def disable():
        try:
            s_disable.execute(
                select(ChildProfile).where(ChildProfile.id == uuid.UUID(child_id)).with_for_update()
            ).scalar_one()
            child = s_disable.get(ChildProfile, uuid.UUID(child_id))
            if child.user_id is not None:
                account = s_disable.get(User, child.user_id)
                account.is_active = False
            s_disable.commit()
        except Exception as exc:                      # noqa: BLE001
            errors.append(exc)

    t_disable = threading.Thread(target=disable)
    t_disable.start()

    try:
        # 只查这个事务自己的 PID 是否在等锁
        waited = False
        for _ in range(50):
            state = s_probe.execute(
                sql_text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"),
                {"pid": disable_pid},
            ).scalar()
            if state == "Lock":
                waited = True
                break
            time.sleep(0.1)
        assert waited, "停用事务没有进入 Lock 等待（锁没互斥或它没跑起来）"
    finally:
        release.set()

    task.join(timeout=10)
    t_disable.join(timeout=10)
    assert not task.is_alive(), "提炼线程没有退出"
    assert not t_disable.is_alive(), "停用线程没有退出"
    s_disable.close()
    s_probe.close()
    assert not errors, f"停用事务出错：{errors}"

    db.expire_all()
    # 写入先完成 → 允许该次写入；停用最终也生效
    assert _pending_count(db, child_id) == 1
    child = db.get(ChildProfile, uuid.UUID(child_id))
    account = db.get(User, child.user_id) if child.user_id else None
    assert account is not None and account.is_active is False
