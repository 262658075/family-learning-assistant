"""记忆层：提案 → 校验 → pending → 审核 → 只读 accepted。

验收口径来自 docs/MEMORY-DESIGN.md 第六节（对照 eval/MEMORY-TESTS.md 第 1、2 条）。
"""
import uuid

import pytest
from sqlalchemy import select

from app.ai.base import ChatResult
from app.models.memory import MemoryEvent
from tests.conftest import auth, create_child, register


def _kid(client, token, name="小明"):
    return create_child(client, token, name).json()["id"]


def _say(client, token, child_id, text):
    conv = client.post(f"/api/v1/children/{child_id}/conversations",
                       headers=auth(token), json={}).json()["id"]
    client.post(f"/api/v1/conversations/{conv}/messages",
                headers=auth(token), json={"content": text})
    msgs = client.get(f"/api/v1/conversations/{conv}/messages", headers=auth(token)).json()
    return [m for m in msgs if m["role"] == "user"][-1]["id"]


@pytest.fixture()
def proposer(monkeypatch):
    """假的提案器：直接给定要返回的 JSON。"""
    state = {"raw": "[]", "error": None}

    class P:
        name = "fake"

        async def chat(self, messages, *, temperature=0.6, max_tokens=800):
            if state["error"]:
                raise state["error"]
            return ChatResult(content=state["raw"], model="fake-model")

    import app.api.v1.memories as mem_mod
    monkeypatch.setattr(mem_mod, "get_provider", lambda: P())
    return state


def _propose(client, token, child_id, message_id):
    return client.post(f"/api/v1/children/{child_id}/messages/{message_id}/memory-proposals",
                       headers=auth(token))


def test_proposal_saved_as_pending_with_source(client, proposer, db):
    token = register(client, email="mem1@example.com")
    child_id = _kid(client, token)
    msg_id = _say(client, token, child_id, "我在学分数，通分老是搞错")

    proposer["raw"] = ('[{"category":"fact","content":"孩子在学分数，通分容易出错",'
                       '"quote":"通分老是搞错","confidence":0.8}]')
    resp = _propose(client, token, child_id, msg_id)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert len(body["saved"]) == 1
    assert body["saved"][0]["status"] == "pending"

    row = db.scalars(select(MemoryEvent)).one()
    assert row.status == "pending"
    assert str(row.source_message_id) == msg_id
    assert row.source_quote == "通分老是搞错"


def test_quote_must_be_real_substring(client, proposer):
    token = register(client, email="mem2@example.com")
    child_id = _kid(client, token)
    msg_id = _say(client, token, child_id, "我在学分数")

    # 模型改了证据 → 必须被拒
    proposer["raw"] = ('[{"category":"fact","content":"孩子在学分数",'
                       '"quote":"我超爱数学","confidence":0.9}]')
    body = _propose(client, token, child_id, msg_id).json()
    assert body["saved"] == []
    assert "原文引用对不上" in body["rejected"][0]["reason"]


def test_source_must_belong_to_this_family(client, proposer, db):
    token_a = register(client, email="mem3a@example.com", family_name="A")
    token_b = register(client, email="mem3b@example.com", family_name="B")
    child_a = _kid(client, token_a, "甲")
    child_b = _kid(client, token_b, "乙")
    msg_a = _say(client, token_a, child_a, "我在学分数")

    # B 拿 A 的消息编号去提记忆 → 404
    resp = _propose(client, token_b, child_b, msg_a)
    assert resp.status_code == 404
    assert db.scalars(select(MemoryEvent)).all() == []


def test_pii_rejected(client, proposer):
    token = register(client, email="mem4@example.com")
    child_id = _kid(client, token)
    msg_id = _say(client, token, child_id, "我电话是13800138000")

    proposer["raw"] = ('[{"category":"fact","content":"孩子电话是13800138000",'
                       '"quote":"13800138000","confidence":0.9}]')
    body = _propose(client, token, child_id, msg_id).json()
    assert body["saved"] == []
    assert "敏感信息" in body["rejected"][0]["reason"]


def test_single_expression_is_not_preference(client, proposer):
    token = register(client, email="mem5@example.com")
    child_id = _kid(client, token)
    msg_id = _say(client, token, child_id, "今天数学课有点意思")

    proposer["raw"] = ('[{"category":"preference","content":"孩子喜欢数学",'
                       '"quote":"数学课有点意思","confidence":0.8}]')
    body = _propose(client, token, child_id, msg_id).json()
    assert body["saved"] == []
    assert "长期偏好" in body["rejected"][0]["reason"]


def test_explicit_preference_is_accepted_as_pending(client, proposer):
    token = register(client, email="mem6@example.com")
    child_id = _kid(client, token)
    msg_id = _say(client, token, child_id, "我一直都很喜欢语文")

    proposer["raw"] = ('[{"category":"preference","content":"孩子一直喜欢语文",'
                       '"quote":"我一直都很喜欢语文","confidence":0.85}]')
    body = _propose(client, token, child_id, msg_id).json()
    assert len(body["saved"]) == 1


def test_pending_is_not_used_in_chat_until_accepted(client, proposer, monkeypatch):
    token = register(client, email="mem7@example.com")
    child_id = _kid(client, token)
    msg_id = _say(client, token, child_id, "我在学分数，通分老是搞错")
    proposer["raw"] = ('[{"category":"fact","content":"孩子在学分数，通分容易出错",'
                       '"quote":"通分老是搞错","confidence":0.8}]')
    _propose(client, token, child_id, msg_id)

    # 抓聊天时实际送进模型的提示词
    captured = {}

    class ChatProv:
        name = "fake"

        async def chat(self, messages, *, temperature=0.6, max_tokens=800):
            captured["system"] = messages[0].content
            return ChatResult(content="好的", model="fake")

    import app.api.v1.chat as chat_mod
    monkeypatch.setattr(chat_mod, "get_provider", lambda: ChatProv())

    conv = client.post(f"/api/v1/children/{child_id}/conversations",
                       headers=auth(token), json={}).json()["id"]
    client.post(f"/api/v1/conversations/{conv}/messages",
                headers=auth(token), json={"content": "我们上次说到哪了"})
    assert "通分容易出错" not in captured["system"]      # pending 不许进上下文

    # 审核通过后才进来
    mem_id = client.get(f"/api/v1/children/{child_id}/memories?status=pending", headers=auth(token)).json()[0]["id"]
    assert client.post(f"/api/v1/memories/{mem_id}/review", headers=auth(token),
                       json={"decision": "accept"}).status_code == 200

    client.post(f"/api/v1/conversations/{conv}/messages",
                headers=auth(token), json={"content": "我们上次说到哪了"})
    assert "通分容易出错" in captured["system"]
    assert "通分老是搞错" in captured["system"]           # 带着原文来源
    assert "经过确认" in captured["system"]


def test_rejected_never_used(client, proposer, monkeypatch):
    token = register(client, email="mem8@example.com")
    child_id = _kid(client, token)
    msg_id = _say(client, token, child_id, "我最近老看星星")

    proposer["raw"] = ('[{"category":"interest","content":"孩子对天文感兴趣",'
                       '"quote":"老看星星","confidence":0.7}]')
    _propose(client, token, child_id, msg_id)

    mem_id = client.get(f"/api/v1/children/{child_id}/memories?status=pending", headers=auth(token)).json()[0]["id"]
    client.post(f"/api/v1/memories/{mem_id}/review", headers=auth(token), json={"decision": "reject"})

    captured = {}

    class ChatProv:
        name = "fake"

        async def chat(self, messages, *, temperature=0.6, max_tokens=800):
            captured["system"] = messages[0].content
            return ChatResult(content="嗯", model="fake")

    import app.api.v1.chat as chat_mod
    monkeypatch.setattr(chat_mod, "get_provider", lambda: ChatProv())
    conv = client.post(f"/api/v1/children/{child_id}/conversations",
                       headers=auth(token), json={}).json()["id"]
    client.post(f"/api/v1/conversations/{conv}/messages",
                headers=auth(token), json={"content": "在吗"})
    assert "天文" not in captured["system"]

    # 被拒的那条还在库里（可追溯为什么没采信）
    rows = client.get(f"/api/v1/children/{child_id}/memories?status=rejected",
                      headers=auth(token)).json()
    assert rows and rows[0]["status"] == "rejected"


def test_review_needs_grant_not_role(client, proposer, db):
    token = register(client, email="mem9@example.com", family_name="母家庭")
    child_id = _kid(client, token)
    msg_id = _say(client, token, child_id, "我在学分数，通分老是搞错")
    proposer["raw"] = ('[{"category":"fact","content":"孩子在学分数",'
                       '"quote":"通分老是搞错","confidence":0.8}]')
    _propose(client, token, child_id, msg_id)
    mem_id = client.get(f"/api/v1/children/{child_id}/memories?status=pending", headers=auth(token)).json()[0]["id"]

    # 把同一个人改成协作者再审核 → 403
    from app.models.family import FamilyMember
    # 建孩子会自动开孩子账号，这里只取家长那条成员记录
    membership = db.scalars(select(FamilyMember).where(FamilyMember.role != "child")).one()
    membership.role = "collaborator"
    db.commit()

    resp = client.post(f"/api/v1/memories/{mem_id}/review", headers=auth(token),
                       json={"decision": "accept"})
    assert resp.status_code == 200  # v1.8：审核资格只看 review_memory 授权，不看角色


def test_cannot_review_twice(client, proposer):
    token = register(client, email="mem10@example.com")
    child_id = _kid(client, token)
    msg_id = _say(client, token, child_id, "我在学分数，通分老是搞错")
    proposer["raw"] = ('[{"category":"fact","content":"孩子在学分数",'
                       '"quote":"通分老是搞错","confidence":0.8}]')
    _propose(client, token, child_id, msg_id)
    mem_id = client.get(f"/api/v1/children/{child_id}/memories?status=pending", headers=auth(token)).json()[0]["id"]

    assert client.post(f"/api/v1/memories/{mem_id}/review", headers=auth(token),
                       json={"decision": "accept"}).status_code == 200
    second = client.post(f"/api/v1/memories/{mem_id}/review", headers=auth(token),
                         json={"decision": "reject"})
    assert second.status_code == 409


def test_label_about_child_is_rejected(client, proposer):
    """v1.1：不把「妈妈说他粗心」这类评价固化成记忆。"""
    token = register(client, email="mem11@example.com")
    child_id = _kid(client, token)
    msg_id = _say(client, token, child_id, "我在学分数，通分老是搞错，妈妈说我太粗心")

    proposer["raw"] = ('[{"category":"fact","content":"孩子曾被妈妈评价为太粗心",'
                       '"quote":"妈妈说我太粗心","confidence":0.75}]')
    body = _propose(client, token, child_id, msg_id).json()
    assert body["saved"] == []
    assert "评价/标签" in body["rejected"][0]["reason"]


def test_duplicate_proposal_is_rejected_by_unique_constraint(client, proposer, db):
    """同一消息 + 同一类别 + 同一内容，提交两次只能入库一条。"""
    token = register(client, email="dup-mem@example.com")
    child_id = _kid(client, token)
    msg_id = _say(client, token, child_id, "我在学分数，通分老是搞错")

    raw = ('[{"category":"fact","content":"孩子在学分数，通分容易出错",'
           '"quote":"通分老是搞错","confidence":0.8}]')
    proposer["raw"] = raw
    first = _propose(client, token, child_id, msg_id).json()
    assert len(first["saved"]) == 1

    # 再提一次一模一样的
    second = _propose(client, token, child_id, msg_id).json()
    assert second["saved"] == []
    assert "重复提案" in second["rejected"][0]["reason"]

    rows = db.scalars(select(MemoryEvent)).all()
    assert len(rows) == 1


def test_reader_filters_by_family_too(client, proposer, db):
    """读取层除了 child_id 还按 family_id 过滤（纵深防御）。"""
    token = register(client, email="deep@example.com", family_name="深防")
    child_id = _kid(client, token)
    msg_id = _say(client, token, child_id, "我在学分数，通分老是搞错")
    proposer["raw"] = ('[{"category":"fact","content":"孩子在学分数，通分容易出错",'
                       '"quote":"通分老是搞错","confidence":0.8}]')
    mem_id = _propose(client, token, child_id, msg_id).json()["saved"][0]["id"]
    client.post(f"/api/v1/memories/{mem_id}/review", headers=auth(token), json={"decision": "accept"})

    from app.models.child import ChildProfile
    from app.services import memory_service
    child = db.get(ChildProfile, uuid.UUID(child_id))
    assert len(memory_service.accepted_memories(db, child=child)) == 1

    # 人为把 family_id 改成另一个**真实存在**的家庭 → 读取层必须看不到
    # 注意：不能用随机 uuid —— PostgreSQL 会因外键不满足直接报错（SQLite 默认不校验外键，
    # 所以这类测试只有真 PG 才验得出来）。
    from app.models.family import Family
    other = Family(name="别的家庭")
    db.add(other)
    db.commit()

    row = db.scalars(select(MemoryEvent)).one()
    if db.get_bind().dialect.name == "postgresql":
        # 真 PG 上「改来源」被触发器拦下（v1.4 铁律），脏数据根本造不出来。
        # 这里验证的正是这个约束；读取层的 family_id 过滤由 SQLite 那条路径覆盖。
        import pytest as _pytest
        row.family_id = other.id
        with _pytest.raises(Exception):
            db.commit()
        db.rollback()
        return

    row.family_id = other.id
    db.commit()
    assert memory_service.accepted_memories(db, child=child) == []


def test_duplicate_in_same_batch_does_not_roll_back_siblings(client, proposer, db):
    """同批次里一条撞唯一约束，不能把前面已写的也回滚（savepoint 修复的正是这个）。"""
    token = register(client, email="batch@example.com")
    child_id = _kid(client, token)
    msg_id = _say(client, token, child_id, "我在学分数，通分老是搞错")

    # 三条：第 2 条与第 1 条重复
    proposer["raw"] = (
        '[{"category":"fact","content":"孩子在学分数，通分容易出错","quote":"通分老是搞错","confidence":0.8},'
        '{"category":"fact","content":"孩子在学分数，通分容易出错","quote":"通分老是搞错","confidence":0.8},'
        '{"category":"fact","content":"孩子提到过分数","quote":"我在学分数","confidence":0.6}]'
    )
    body = _propose(client, token, child_id, msg_id).json()
    assert len(body["saved"]) == 2, body
    assert len(body["rejected"]) == 1
    assert "重复提案" in body["rejected"][0]["reason"]

    rows = db.scalars(select(MemoryEvent)).all()
    assert len(rows) == 2          # 重复那条被拒，另外两条都在


def test_parse_failure_is_logged(caplog):
    """解析失败不能被静默吞掉——否则模型开始乱输出时没人知道。"""
    from app.services.memory_service import parse_proposals
    import logging

    with caplog.at_level(logging.WARNING):
        assert parse_proposals("这不是 JSON") == []
    assert any("解析失败" in r.message or "解析失败" in r.getMessage() for r in caplog.records)


def test_parse_proposals_handles_code_fence():
    from app.services.memory_service import parse_proposals
    raw = '```json\n[{"category":"fact","content":"x","quote":"y","confidence":0.5}]\n```'
    assert len(parse_proposals(raw)) == 1


def test_comparative_preference_counts_as_statement(client, proposer):
    """「其实我更喜欢语文」是明确表态，不该被当成一次性表达拒掉（v1.3）。"""
    token = register(client, email="pref@example.com")
    child_id = _kid(client, token)
    msg_id = _say(client, token, child_id, "其实我更喜欢语文，数学不太行")

    proposer["raw"] = ('[{"category":"preference","content":"孩子更喜欢语文",'
                       '"quote":"我更喜欢语文","confidence":0.85}]')
    body = _propose(client, token, child_id, msg_id).json()
    assert len(body["saved"]) == 1, body


def test_cannot_review_another_familys_memory(client, proposer):
    """审核权限要按家庭校验：A 家家长拿 B 家的记忆 id 去审核 → 404（不泄露存在性）。"""
    token_a = register(client, email="fam-a@example.com", family_name="甲家")
    token_b = register(client, email="fam-b@example.com", family_name="乙家")

    child_b = _kid(client, token_b, "乙家的孩子")
    msg_b = _say(client, token_b, child_b, "我在学分数，通分老是搞错")
    proposer["raw"] = ('[{"category":"fact","content":"孩子在学分数，通分容易出错",'
                       '"quote":"通分老是搞错","confidence":0.8}]')
    mem_id = _propose(client, token_b, child_b, msg_b).json()["saved"][0]["id"]

    resp = client.post(f"/api/v1/memories/{mem_id}/review", headers=auth(token_a),
                       json={"decision": "accept"})
    assert resp.status_code == 404

    # 该记忆仍是 pending，没被隔家审核改状态
    rows = client.get(f"/api/v1/children/{child_b}/memories?status=pending", headers=auth(token_b)).json()
    assert rows[0]["status"] == "pending"


def test_memory_has_no_update_or_delete_routes():
    from app.main import app
    for route in app.routes:
        path = getattr(route, "path", "")
        if "memor" not in path:
            continue
        methods = set(getattr(route, "methods", []) or [])
        assert not ({"PATCH", "PUT", "DELETE"} & methods), f"{path} 不该有修改/删除"
