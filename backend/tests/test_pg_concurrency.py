"""真 PostgreSQL 上的并发/事务测试（SQLite 下自动跳过）。

跑法：
    $env:TEST_DATABASE_URL = "postgresql+psycopg://companion_app:local_dev_change_me@127.0.0.1:5432/companion_test"
    .venv\\Scripts\\python.exe -m pytest tests/test_pg_concurrency.py -q

为什么 SQLite 不行：SQLite 是单写者，并发请求实际串行，测不出「两个事务同时抢同一行」。

并发正确性说明（回应第十一批审查「线程池 ≠ 并发」）：
- 每个并发用例都用 `threading.Barrier` 让两个请求在发压前对齐，尽量同时进入关键区间；
- 每个请求由 FastAPI 自己拿独立 DB Session（`get_db` override 每次 new Session），
  测试里不再跨线程共用同一个 Session；
- 另外用 `test_row_lock_blocks_concurrent_transaction` 直接证明 `FOR UPDATE`
  真的会让第二个事务阻塞，而不是"看起来跑了两个线程"。
"""
import asyncio
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import func, select

from app.ai.base import ChatResult
from app.models.conversation import Message
from app.models.teaching import ConversationTeachingState
from app.models.family import FamilyInvite, FamilyMember
from app.models.memory import MemoryEvent
from app.models.user import User
from tests.conftest import auth, create_child, register

pytestmark = pytest.mark.skipif(
    not os.environ.get("TEST_DATABASE_URL"),
    reason="需要真 PostgreSQL：设置 TEST_DATABASE_URL 后再跑",
)


class FakeProvider:
    name = "fake"

    async def chat(self, messages, **_):
        return ChatResult(content="好", model="fake")


def _patch(monkeypatch, proposals):
    import app.api.v1.chat as chat_mod
    import app.api.v1.memories as mem_mod

    async def fake_extract(provider, message):
        return proposals, None

    monkeypatch.setattr(chat_mod, "get_provider", lambda: FakeProvider())
    monkeypatch.setattr(mem_mod, "get_provider", lambda: FakeProvider())
    monkeypatch.setattr(mem_mod.memory_service, "extract_proposals_async", fake_extract)


def _race(fns):
    """让所有请求在起跑线对齐后再同时发出（Barrier），降低"线程池串行"的假并发。"""
    barrier = threading.Barrier(len(fns))

    def run(fn):
        barrier.wait(timeout=10)
        return fn()

    with ThreadPoolExecutor(max_workers=len(fns)) as ex:
        return list(ex.map(run, fns))


def _user_message(client, token, child_id, text):
    conv = client.post(f"/api/v1/children/{child_id}/conversations",
                       headers=auth(token), json={}).json()["id"]
    client.post(f"/api/v1/conversations/{conv}/messages",
                headers=auth(token), json={"content": text})
    msgs = client.get(f"/api/v1/conversations/{conv}/messages", headers=auth(token)).json()
    return [m for m in msgs if m["role"] == "user"][-1]["id"], conv


def _make_pending(client, db, monkeypatch, email, quote="我在学分数"):
    _patch(monkeypatch, [{"category": "fact", "content": "孩子在学分数",
                          "quote": quote, "confidence": 0.9}])
    token = register(client, email=email)
    child_id = create_child(client, token, "并发测试").json()["id"]
    msg_id, _ = _user_message(client, token, child_id, quote)
    prop = client.post(f"/api/v1/children/{child_id}/messages/{msg_id}/memory-proposals",
                       headers=auth(token)).json()
    return token, child_id, prop["saved"][0]["id"]


def _register_user(client, email):
    r = client.post("/api/v1/auth/register", json={
        "email": email, "password": "Concurrent-Password-2026!",
        "display_name": email.split("@")[0], "family_name": email})
    assert r.status_code == 201, r.text
    return r.json()["access_token"]


def test_concurrent_review_only_one_wins(client, db, monkeypatch):
    """两个家长同时审核同一条记忆：一个 200，一个 409。"""
    token, child_id, memory_id = _make_pending(client, db, monkeypatch, "conc-review@example.com")

    codes = _race([
        lambda: client.post(f"/api/v1/memories/{memory_id}/review",
                            headers=auth(token), json={"decision": "accept"}).status_code
        for _ in range(2)
    ])

    assert sorted(codes) == [200, 409], codes
    db.expire_all()
    row = db.get(MemoryEvent, uuid.UUID(memory_id))
    assert row.status == "accepted"


def test_concurrent_correct_only_one_survives(client, db, monkeypatch):
    """两个不同说法同时纠正同一条记忆：一个 200，一个 409，库里只有一条 accepted。"""
    token, child_id, memory_id = _make_pending(client, db, monkeypatch, "conc-correct@example.com")
    assert client.post(f"/api/v1/memories/{memory_id}/review",
                       headers=auth(token), json={"decision": "accept"}).status_code == 200

    codes = _race([
        lambda c=c: client.post(f"/api/v1/memories/{memory_id}/correct",
                                headers=auth(token), json={"content": c}).status_code
        for c in ["孩子最近在补分数", "孩子最近在练分数"]
    ])

    assert sorted(codes) == [200, 409], codes
    db.expire_all()
    accepted = db.scalars(
        select(MemoryEvent).where(
            MemoryEvent.child_id == uuid.UUID(child_id),
            MemoryEvent.status == "accepted",
        )
    ).all()
    assert len(accepted) == 1


def test_concurrent_send_message_no_seq_collision(client, db, monkeypatch):
    """同一会话两个线程同时发消息：都不能 500，seq 不能撞。"""
    _patch(monkeypatch, [])
    token = register(client, email="conc-seq@example.com")
    child_id = create_child(client, token, "并发发送").json()["id"]
    conv = client.post(f"/api/v1/children/{child_id}/conversations",
                       headers=auth(token), json={}).json()["id"]

    codes = _race([
        lambda i=i: client.post(f"/api/v1/conversations/{conv}/messages",
                                headers=auth(token),
                                json={"content": f"并发消息{i}"}).status_code
        for i in range(2)
    ])

    assert all(c == 200 for c in codes), codes
    db.expire_all()
    rows = db.scalars(select(Message).where(Message.conversation_id == uuid.UUID(conv))).all()
    seqs = [m.seq for m in rows]
    assert len(seqs) == len(set(seqs)) == 4


def test_revoke_then_regrant(client, db, monkeypatch):
    """撤销 read_chat 立即 403；重新授予后恢复 200。"""
    _patch(monkeypatch, [])
    token = register(client, email="conc-regrant@example.com")
    child_id = create_child(client, token, "重授测试").json()["id"]
    me = client.get("/api/v1/auth/me", headers=auth(token)).json()["id"]
    conv = client.post(f"/api/v1/children/{child_id}/conversations",
                       headers=auth(token), json={}).json()["id"]

    r = client.post(f"/api/v1/children/{child_id}/permissions", headers=auth(token),
                    json={"user_id": me, "permission": "read_chat", "granted": False})
    assert r.status_code == 200
    assert client.get(f"/api/v1/conversations/{conv}/messages",
                      headers=auth(token)).status_code == 403

    r = client.post(f"/api/v1/children/{child_id}/permissions", headers=auth(token),
                    json={"user_id": me, "permission": "read_chat", "granted": True,
                          "confirm_self_grant": True, "reason": "重新授权测试"})
    assert r.status_code == 200
    assert client.get(f"/api/v1/conversations/{conv}/messages",
                      headers=auth(token)).status_code == 200


def test_member_exit_and_permission_check_are_safe(client, db, session_factory, monkeypatch):
    """协作者退出（真实 API）与权限检查并发：检查不抛异常，退出后一定 False。"""
    _patch(monkeypatch, [])
    token = register(client, email="conc-exit@example.com")
    child_id = create_child(client, token, "退出并发").json()["id"]
    inv = client.post("/api/v1/families/invites", headers=auth(token),
                      json={"role": "guardian", "expires_hours": 1}).json()

    b_token = _register_user(client, "conc-exit-collab@example.com")
    client.post("/api/v1/families/join", headers=auth(b_token), json={"code": inv["code"]})
    b_user = db.scalar(select(User).where(User.email == "conc-exit-collab@example.com"))
    me = client.get("/api/v1/auth/me", headers=auth(token)).json()["id"]
    r = client.post(f"/api/v1/children/{child_id}/permissions", headers=auth(token),
                    json={"user_id": str(b_user.id), "permission": "read_chat",
                          "granted": True})
    assert r.status_code == 200, r.text

    from app.services import access_service

    def do_exit():
        return client.post("/api/v1/families/leave",
                           headers={"Authorization": f"Bearer {b_token}",
                                    "X-Family-Id": inv["family_id"]}).status_code

    def check():
        # 独立 Session，绝不跨线程共用 db fixture
        s = session_factory()
        try:
            return access_service.has_permission(
                s, family_id=uuid.UUID(inv["family_id"]),
                child_id=uuid.UUID(child_id), user_id=b_user.id, permission="read_chat")
        finally:
            s.close()

    codes = _race([do_exit, check])
    assert codes[0] == 200, codes
    assert isinstance(codes[1], bool)

    db.expire_all()
    assert access_service.has_permission(
        db, family_id=uuid.UUID(inv["family_id"]),
        child_id=uuid.UUID(child_id), user_id=b_user.id, permission="read_chat") is False


def test_duplicate_membership_blocked_by_partial_unique(client, db):
    """同一用户在同一家庭重复加入：部分唯一索引必须挡住。"""
    from sqlalchemy.exc import IntegrityError
    token = register(client, email="conc-dup@example.com")
    create_child(client, token, "重复加入")
    user = db.scalar(select(User).where(User.email == "conc-dup@example.com"))
    member = db.scalar(select(FamilyMember).where(FamilyMember.user_id == user.id))

    db.add(FamilyMember(family_id=member.family_id, user_id=user.id, role="parent"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_concurrent_invite_join_single_use(client, db):
    """两个不同账号同时用同一个邀请码：只能成功一个（行锁 + 一次性消费）。"""
    token = register(client, email="conc-invite@example.com")
    create_child(client, token, "邀请并发")
    inv = client.post("/api/v1/families/invites", headers=auth(token),
                      json={"role": "guardian", "expires_hours": 1}).json()
    code, family_id = inv["code"], inv["family_id"]

    t1 = _register_user(client, "conc-invitee1@example.com")
    t2 = _register_user(client, "conc-invitee2@example.com")

    codes = _race([
        lambda t=t: client.post("/api/v1/families/join", headers=auth(t),
                                json={"code": code}).status_code
        for t in (t1, t2)
    ])

    assert sorted(codes) == [200, 404], codes
    db.expire_all()
    count = db.scalar(
        select(func.count()).select_from(FamilyMember).where(
            FamilyMember.family_id == uuid.UUID(family_id)))
    # 家长 + 自动创建的孩子账号 + 成功加入的那个人 = 3
    assert count == 3


def test_concurrent_last_admin_leave_is_blocked(client, db):
    """两个管理员同时退出：只能走一个，另一个必须被 409 挡住。"""
    token = register(client, email="conc-leave@example.com")
    child_id = create_child(client, token, "并发退出").json()["id"]
    inv = client.post("/api/v1/families/invites", headers=auth(token),
                      json={"role": "guardian", "expires_hours": 1}).json()
    family_id = inv["family_id"]

    other_token = _register_user(client, "conc-leaver@example.com")
    client.post("/api/v1/families/join", headers=auth(other_token),
                json={"code": inv["code"]})
    other = db.scalar(select(User).where(User.email == "conc-leaver@example.com"))

    r = client.post(f"/api/v1/children/{child_id}/permissions", headers=auth(token),
                    json={"user_id": str(other.id), "permission": "manage_permissions",
                          "granted": True})
    assert r.status_code == 200, r.text

    def leave(t):
        return client.post("/api/v1/families/leave",
                           headers={"Authorization": f"Bearer {t}",
                                    "X-Family-Id": family_id}).status_code

    codes = _race([lambda: leave(token), lambda: leave(other_token)])

    assert sorted(codes) == [200, 409], codes

    from app.services import access_service
    db.expire_all()
    holders = access_service.active_permission_holders(
        db, family_id=uuid.UUID(family_id), child_id=uuid.UUID(child_id),
        permission="manage_permissions")
    assert len(holders) >= 1


def test_concurrent_revoke_and_join_only_one_wins(client, db):
    """撤销邀请码与消费邀请码同时发生：谁先拿到行锁谁赢。"""
    token = register(client, email="conc-revoke@example.com")
    create_child(client, token, "撤销并发")
    inv = client.post("/api/v1/families/invites", headers=auth(token),
                      json={"role": "guardian", "expires_hours": 1}).json()
    other = _register_user(client, "conc-revoke-joiner@example.com")

    def do_join():
        return client.post("/api/v1/families/join", headers=auth(other),
                           json={"code": inv["code"]}).status_code

    def do_revoke():
        return client.post(f"/api/v1/families/invites/{inv['id']}/revoke",
                           headers=auth(token)).status_code

    codes = _race([do_join, do_revoke])

    assert 200 in codes, codes
    assert sorted(codes) in ([200, 404], [200, 409]), codes

    # 最终状态断言：不能同时「已消费」和「已撤销」
    db.expire_all()
    row = db.get(FamilyInvite, uuid.UUID(inv["id"]))
    consumed, revoked = row.used_at is not None, row.revoked_at is not None
    assert consumed != revoked, f"邀请码状态矛盾：used={consumed} revoked={revoked}"
    # 消费成功 → 家庭多一个成员；撤销成功 → 没有新成员
    member_count = db.scalar(
        select(func.count()).select_from(FamilyMember).where(
            FamilyMember.family_id == uuid.UUID(inv["family_id"])))
    # 家长 + 自动创建的孩子账号 = 2；邀请被用掉再多 1 个加入者
    assert member_count == (3 if consumed else 2)


def test_concurrent_double_revoke_is_safe(client, db):
    token = register(client, email="conc-revoke2@example.com")
    create_child(client, token, "双撤销")
    inv = client.post("/api/v1/families/invites", headers=auth(token),
                      json={"role": "guardian", "expires_hours": 1}).json()

    def revoke():
        return client.post(f"/api/v1/families/invites/{inv['id']}/revoke",
                           headers=auth(token)).status_code

    codes = _race([revoke, revoke])

    assert sorted(codes) == [200, 200], codes  # 幂等：第二次直接成功返回
    db.expire_all()
    row = db.get(FamilyInvite, uuid.UUID(inv["id"]))
    assert row.revoked_at is not None


def test_concurrent_password_reset_increments_version_twice(client, db):
    """并发两次重置密码，token_version 必须 +2（原子自增，不丢更新）。"""
    token = register(client, email="conc-version@example.com")
    resp = client.post("/api/v1/children", headers=auth(token), json={
        "display_name": "版本测试", "grade": "小学四年级", "preferred_language": "zh-CN",
        "child_email": "conc-version-kid@example.com",
        "child_password": "Kid-Password-2026!"})
    child_id = resp.json()["id"]

    kid = db.scalar(select(User).where(User.email == "conc-version-kid@example.com"))
    before = kid.token_version

    def reset(pwd):
        return client.post(f"/api/v1/children/{child_id}/account/password",
                           headers=auth(token),
                           json={"password": pwd}).status_code

    codes = _race([
        lambda: reset("First-New-Password-2026!"),
        lambda: reset("Second-New-Password-2026!"),
    ])

    assert all(c == 200 for c in codes), codes
    db.expire_all()
    after = db.scalar(select(User.token_version).where(User.id == kid.id))
    assert after == before + 2


def test_row_lock_blocks_concurrent_transaction(client, session_factory):
    """用 pg_stat_activity 证明第二个事务真的在等锁（不是"没跑起来"）。"""
    import datetime as dt

    from sqlalchemy import text

    token = register(client, email="lock-proof@example.com")
    create_child(client, token, "锁证明")
    inv = client.post("/api/v1/families/invites", headers=auth(token),
                      json={"role": "guardian", "expires_hours": 1}).json()
    invite_id = uuid.UUID(inv["id"])

    s1, s2 = session_factory(), session_factory()
    pid2: list[int] = []
    acquired: list[bool] = []
    started = threading.Event()
    try:
        row = s1.execute(
            select(FamilyInvite).where(FamilyInvite.id == invite_id).with_for_update()
        ).scalar_one()

        def other_txn():
            started.set()
            pid2.append(s2.execute(text("SELECT pg_backend_pid()")).scalar())
            s2.execute(
                select(FamilyInvite).where(FamilyInvite.id == invite_id).with_for_update()
            ).scalar_one()
            acquired.append(True)

        t = threading.Thread(target=other_txn)
        t.start()
        assert started.wait(5)

        waiting = False
        for _ in range(50):
            if pid2 and s1.execute(
                text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"),
                {"pid": pid2[0]},
            ).scalar() == "Lock":
                waiting = True
                break
            time.sleep(0.1)
        assert waiting, "第二个事务没有进入 Lock 等待（不是锁的问题就是它没跑起来）"

        row.revoked_at = dt.datetime.now(dt.timezone.utc)
        s1.commit()
        t.join(timeout=5)
        assert acquired, "A 提交后第二个事务应立刻拿到锁"
    finally:
        # 先释放 s1 持有的行锁，否则线程永远等不到、清理时还在用 s2
        s1.rollback()
        if 't' in locals() and t.is_alive():
            t.join(timeout=5)
        if 't' in locals() and t.is_alive():
            raise RuntimeError("锁等待测试的工作线程 5 秒内没有退出，清理不完整")
        s2.close()
        s1.close()


def test_concurrent_two_invites_same_user(client, db):
    """同一用户拿两张不同邀请码并发加入：一个 200，一个 409，不能出现 500。"""
    token = register(client, email="conc-twoinv@example.com")
    create_child(client, token, "双邀请")
    inv1 = client.post("/api/v1/families/invites", headers=auth(token),
                       json={"role": "guardian", "expires_hours": 1}).json()
    inv2 = client.post("/api/v1/families/invites", headers=auth(token),
                       json={"role": "guardian", "expires_hours": 1}).json()
    joiner = _register_user(client, "conc-twoinv-joiner@example.com")

    codes = _race([
        lambda: client.post("/api/v1/families/join", headers=auth(joiner),
                            json={"code": inv1["code"]}).status_code,
        lambda: client.post("/api/v1/families/join", headers=auth(joiner),
                            json={"code": inv2["code"]}).status_code,
    ])

    assert sorted(codes) == [200, 409], codes
    db.expire_all()
    count = db.scalar(
        select(func.count()).select_from(FamilyMember).where(
            FamilyMember.family_id == uuid.UUID(inv1["family_id"])))
    # 家长 + 自动创建的孩子账号 + 成功加入的那个人 = 3
    assert count == 3


_GUIDED = (
    '{"say": "先看个位相加。", "ask": "个位满十以后要怎么处理？", '
    '"step_kind": "question", "values_used": [], '
    '"final_answer_included": false, "done": false}'
)


class SlowGuidedProvider:
    """延迟返回的合规 W3 v2 输出，给第二个请求留出抢锁/排队窗口。"""

    name = "fake-guided"

    def __init__(self, release=None):
        self.calls = 0
        self._lock = threading.Lock()
        self.entered = threading.Event()
        self.release = release

    async def chat(self, messages, **_):
        with self._lock:
            self.calls += 1
        self.entered.set()
        if self.release is None:
            await asyncio.sleep(0.25)
        else:
            # 让测试在 provider 还没返回时发 stop，避免靠 sleep 猜时序。
            for _ in range(400):
                if self.release.is_set():
                    break
                await asyncio.sleep(0.01)
        return ChatResult(content=_GUIDED, model="fake-guided")


def test_concurrent_guided_first_turn_only_one_provider(client, db, monkeypatch):
    """同一会话两个并发首轮：只能一个拿到 processing，另一个排队；不许双调 provider。"""
    import app.api.v1.chat as chat_mod

    provider = SlowGuidedProvider()
    monkeypatch.setattr(chat_mod, "get_provider", lambda: provider)
    token = register(client, email="conc-guided@example.com")
    child_id = create_child(client, token, "并发引导").json()["id"]
    conv = client.post(f"/api/v1/children/{child_id}/conversations",
                       headers=auth(token), json={}).json()["id"]

    codes = _race([
        lambda: client.post(f"/api/v1/conversations/{conv}/messages",
                            headers=auth(token),
                            json={"content": "9+8得多少？"}).status_code
        for _ in range(2)
    ])

    assert all(c == 200 for c in codes), codes
    assert provider.calls == 1, f"provider 被调了 {provider.calls} 次"
    db.expire_all()
    row = db.get(ConversationTeachingState, uuid.UUID(conv))
    assert row is not None
    assert row.state == "awaiting_answer", row.state
    # 后到的请求没有丢，也没有插队改状态，进了 queue 等下一轮消费。
    assert len(row.queue or []) == 1, row.queue


def test_stop_while_processing_clears_state(client, db, monkeypatch):
    """模型调用中收到 stop：当前调用结束后收成 none，不能卡在 processing。"""
    import app.api.v1.chat as chat_mod

    release = threading.Event()
    provider = SlowGuidedProvider(release=release)
    monkeypatch.setattr(chat_mod, "get_provider", lambda: provider)
    token = register(client, email="conc-guided-stop@example.com")
    child_id = create_child(client, token, "引导中停止").json()["id"]
    conv = client.post(f"/api/v1/children/{child_id}/conversations",
                       headers=auth(token), json={}).json()["id"]

    with ThreadPoolExecutor(max_workers=1) as ex:
        first = ex.submit(
            client.post, f"/api/v1/conversations/{conv}/messages",
            headers=auth(token), json={"content": "9+8得多少？"})
        assert provider.entered.wait(timeout=5), "首轮没有进入 provider"
        stop = client.post(f"/api/v1/conversations/{conv}/messages",
                           headers=auth(token), json={"content": "算了，不做了"})
        assert stop.status_code == 200, stop.text
        release.set()
        assert first.result(timeout=10).status_code == 200

    assert provider.calls == 1, f"provider 被调了 {provider.calls} 次"
    db.expire_all()
    row = db.get(ConversationTeachingState, uuid.UUID(conv))
    assert row is not None
    assert row.state == "none", row.state


def test_concurrent_mutual_revoke_keeps_one_admin(client, db):
    """两个管理员同时撤销对方：至少有一个被 409 挡住，最终仍有管理员。"""
    token = register(client, email="conc-mutual@example.com")
    child_id = create_child(client, token, "互撤测试").json()["id"]
    inv = client.post("/api/v1/families/invites", headers=auth(token),
                      json={"role": "guardian", "expires_hours": 1}).json()
    family_id = inv["family_id"]

    b_token = _register_user(client, "conc-mutual-b@example.com")
    client.post("/api/v1/families/join", headers=auth(b_token), json={"code": inv["code"]})
    b = db.scalar(select(User).where(User.email == "conc-mutual-b@example.com"))
    me = client.get("/api/v1/auth/me", headers=auth(token)).json()["id"]

    r = client.post(f"/api/v1/children/{child_id}/permissions", headers=auth(token),
                    json={"user_id": str(b.id), "permission": "manage_permissions",
                          "granted": True})
    assert r.status_code == 200, r.text

    def revoke_by(headers, target_user_id):
        return client.post(f"/api/v1/children/{child_id}/permissions", headers=headers,
                           json={"user_id": target_user_id,
                                 "permission": "manage_permissions",
                                 "granted": False}).status_code

    codes = _race([
        lambda: revoke_by(auth(token), str(b.id)),
        lambda: revoke_by({**auth(b_token), "X-Family-Id": family_id}, me),
    ])

    # 两个都成功 = 死锁，必须避免。
    # 串行后：先撤的 200，后撤的要么 409（触发最后管理员保护），要么 403（已失去权限）
    assert 200 in codes, codes
    assert 403 in codes or 409 in codes, codes
    from app.services import access_service
    db.expire_all()
    holders = access_service.active_permission_holders(
        db, family_id=uuid.UUID(family_id), child_id=uuid.UUID(child_id),
        permission="manage_permissions")
    assert len(holders) >= 1

