"""摸底 → 记忆候选 → 家长审核 → 下次聊天可用；答题期聊天不漏答案（batch 51）。

这一组守的是顾问草案里最容易被忽略的两条：
1. 摸底结果必须能以**模型候选 + 家长审核**进既有记忆层，而不是另起一套；
2. 孩子正在答题时，聊天只能鼓励，不能从提示词或回复里漏答案。
"""
import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.ai import diagnosis
from app.ai.base import ChatResult
from app.ai.prompts import build_system_prompt
from app.api.v1.attempts import _append_knowledge_changes, _exam_memory_rows
from app.models.assessment import Assessment
from app.models.child import ChildProfile
from app.models.exam import AssessmentAttempt, AttemptAnswer, KnowledgeEvent, KnowledgeState
from app.models.memory import MemoryEvent
from app.services import memory_service
from tests.conftest import auth, register
from tests.test_exam import JUDGE_OK, ITEMS, _answer, _child_token, _paper, _setup, _start


class FakeExamProvider:
    """一次交卷里要被调两次：阅卷 + 记忆提案。按 system 提示区分。"""

    name = "exam-fake"

    def __init__(self, memory_payload=None, judge_payload=None):
        self.memory_payload = memory_payload if memory_payload is not None else [
            {"category": "fact", "content": "除法含义这两轮都答对了", "item_no": 1, "confidence": 0.8},
            {"category": "fact", "content": "两位数乘法进位还不稳", "item_no": 2, "confidence": 0.7},
        ]
        self.judge_payload = judge_payload if judge_payload is not None else JUDGE_OK
        self.calls = []

    async def chat(self, messages, *, temperature=0.6, max_tokens=800):
        self.calls.append(messages)
        if "记忆提案器" in (messages[0].content if messages else ""):
            # 方舟的 reasoning 也吃 max_tokens；600/2000 时 content 会是空串。
            assert max_tokens >= 4000
            return ChatResult(content=json.dumps(self.memory_payload, ensure_ascii=False),
                              model="exam-fake")
        return ChatResult(content=json.dumps(self.judge_payload, ensure_ascii=False),
                          model="exam-fake")


@pytest.fixture()
def exam_ai(monkeypatch):
    provider = FakeExamProvider()
    monkeypatch.setattr("app.api.v1.attempts.get_provider", lambda: provider)
    return provider


class LeakyChatProvider:
    name = "leaky"

    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    async def chat(self, messages, *, temperature=0.6, max_tokens=800):
        self.calls.append(messages)
        return ChatResult(content=self.reply, model="leaky")


def _submit(client, kid, attempt_id):
    return client.post(f"/api/v1/attempts/{attempt_id}/submit", headers=auth(kid))


def _memory_rows(db, attempt_id):
    return db.execute(select(MemoryEvent).where(
        MemoryEvent.source_attempt_id == uuid.UUID(str(attempt_id)))).scalars().all()


def test_exam_proposals_are_pending_and_parent_review_feeds_memory_layer(
        client, db, exam_ai, monkeypatch):
    token, child_id = _setup(client, email="exam-memory@example.com")
    paper = _paper(db, child_id)

    kid = _child_token(client)
    # 第一轮：同一份卷子里的题不算独立证据 → 收紧后不出候选
    first = _start(client, kid, child_id, paper.id).json()["id"]
    _answer(client, kid, first, 1, "B. 4", kind="choice")
    _answer(client, kid, first, 2, "208")   # v6：两个真实轮次都判对才到 stable
    assert _submit(client, kid, first).status_code == 200
    assert _memory_rows(db, first) == []

    # 第二轮：**换一份卷子**才算「另一个情境」，才有第二个独立作答轮次。
    # 注意——这只是测试构造的「看起来独立」的场景；同卷复交仍会被放行，
    # 那条局限由 test_same_paper_repeat_still_counts_as_two_rounds_known_limit 钉住，
    # 本批**不**宣称证据独立性已经解决。
    other_paper = _paper(db, child_id)
    attempt_id = _start(client, kid, child_id, other_paper.id, kind="practice").json()["id"]
    _answer(client, kid, attempt_id, 1, "B. 4", kind="choice")
    _answer(client, kid, attempt_id, 2, "208")
    submitted = _submit(client, kid, attempt_id)
    assert submitted.status_code == 200, submitted.text

    rows = _memory_rows(db, attempt_id)
    assert len(rows) == 2
    assert all(row.status == "pending" and row.provenance_type == "model" for row in rows)
    assert all(row.source_message_id is None for row in rows)
    assert {row.source_item_no for row in rows} == {1, 2}
    # 证据由服务端拼，不能是模型自己写的「引用」
    assert all("孩子作答：" in row.source_quote for row in rows)

    report = client.get(f"/api/v1/attempts/{attempt_id}/report", headers=auth(token)).json()
    # 账目：报告只记落库的 id，展示时按 id 回查库（12-09 主人定）
    ledger_ids = set(report["report"]["memory_proposals"]["proposal_ids"])
    assert len(ledger_ids) == 2
    proposals = report["memory_proposals"]
    assert {row["id"] for row in proposals["items"]} == ledger_ids
    assert proposals["expected"] == 2
    assert proposals["missing"] == [] and proposals["unexpected"] == []
    assert proposals["legacy"] is False and proposals["format"] == "ledger"
    assert all(row["status"] == "pending" for row in proposals["items"])
    # 两个轮次确实来自两份不同卷子（证据形状在数据里可见）
    changes = report["report"]["knowledge_changes"]
    assert changes and all(c["evidence_attempts"] == 2 for c in changes)
    assert all(c["evidence_papers"] == 2 for c in changes)

    # 家长/监护人按角色就能审（不需要额外的 review_memory 授权——那只是聊天记忆的门槛）
    row_a, row_b = rows
    accepted = client.post(
        f"/api/v1/attempts/{attempt_id}/memory-proposals/{row_a.id}/review",
        headers=auth(token), json={"decision": "accept"})
    assert accepted.status_code == 200, accepted.text
    rejected = client.post(
        f"/api/v1/attempts/{attempt_id}/memory-proposals/{row_b.id}/review",
        headers=auth(token), json={"decision": "reject"})
    assert rejected.status_code == 200, rejected.text
    assert client.post(
        f"/api/v1/attempts/{attempt_id}/memory-proposals/{row_a.id}/review",
        headers=auth(token), json={"decision": "accept"}).status_code == 409

    db.expire_all()
    child = db.get(ChildProfile, uuid.UUID(str(child_id)))
    memories = memory_service.accepted_memories(db, child=child)
    assert any(m["content"] == row_a.content and m["source_type"] == "assessment"
               for m in memories)
    prompt = build_system_prompt(child, memories=memories)
    assert "摸底记录" in prompt
    assert "孩子说过" not in prompt.split("摸底记录")[0]  # 不再把摸底证据冒充成孩子原话

    # 孩子不能审自己的记忆候选
    assert client.post(
        f"/api/v1/attempts/{attempt_id}/memory-proposals/{row_a.id}/review",
        headers=auth(kid), json={"decision": "accept"}).status_code == 403


def test_same_paper_repeat_still_counts_as_two_rounds_known_limit(client, db, exam_ai):
    """**这是已知局限，不是已解决**：同一份卷子重复提交也会产生两个 attempt_id，
    本批的最低门槛（≥2 个不同轮次）就会放它过去。

    这条测试故意钉住现状，免得以后有人把「不同 attempt」说成「证据已经独立」：

    - ``evidence_attempts == 2``、``evidence_papers == 1``——形状在数据里露出来；
    - 同卷复交**确实**会提候选，这是本批接受的最低门槛，不是独立性结论；
    - 按「不同试卷 / 跨日期 / 不同题型」真正收紧，留给后续批次（主人明令本批不做）。
    """
    _, child_id = _setup(client, email="same-paper-limit@example.com")
    paper = _paper(db, child_id)
    kid = _child_token(client)

    first_id = _start(client, kid, child_id, paper.id).json()["id"]
    _answer(client, kid, first_id, 1, "B. 4", kind="choice")
    _answer(client, kid, first_id, 2, "208")   # 同卷复交：两轮都对才算 stable
    assert _submit(client, kid, first_id).status_code == 200
    assert _memory_rows(db, first_id) == []

    second_id = _start(client, kid, child_id, paper.id, kind="practice").json()["id"]
    _answer(client, kid, second_id, 1, "B. 4", kind="choice")
    _answer(client, kid, second_id, 2, "208")
    assert _submit(client, kid, second_id).status_code == 200

    rows = _memory_rows(db, second_id)
    assert len(rows) == 2          # ← 同卷也被放行：这就是局限本身
    db.expire_all()
    changes = (db.get(AssessmentAttempt, uuid.UUID(str(second_id))).report or {}).get(
        "knowledge_changes") or []
    assert changes and all(c["evidence_attempts"] == 2 for c in changes)
    assert all(c["evidence_papers"] == 1 for c in changes)    # 只有一份卷子


def test_uncertain_round_does_not_count_as_effective_evidence(client, db, monkeypatch):
    """第一轮「判不准」、第二轮答对/答错：**两次作答记录，只有一次能确定对错**。

    12-09 复核：有效证据只数 correct/incorrect。``uncertain`` 留在轨迹里，但不贡献
    有效轮次 / 试卷，所以**不会因为有两个 attempt_id 就拿到两轮资格**——
    「我有两次作答记录，但只有一次能够确定对错」。
    """
    _, child_id = _setup(client, email="effective-evidence@example.com")
    paper = _paper(db, child_id)
    kid = _child_token(client)

    # 第一轮：第 2 题判不准（系统不知道）——这一轮不许被读成「看准了一次」
    first_provider = FakeJudgeWithUncertainMemory(
        UNCERTAIN_JUDGE,
        memory_payload=[{"category": "fact", "content": "两位数乘法进位还不稳",
                         "item_no": 2, "confidence": 0.7}])
    monkeypatch.setattr("app.api.v1.attempts.get_provider", lambda: first_provider)
    first = _start(client, kid, child_id, paper.id).json()["id"]
    _answer(client, kid, first, 1, "B. 4", kind="choice")
    _answer(client, kid, first, 2, "210")
    assert _submit(client, kid, first).status_code == 200
    assert _memory_rows(db, first) == []          # 只有一轮，本来就不够格

    # 第二轮：换卷子、第 2 题答对（判定明确）——有效轮次仍然只有 1
    provider = FakeExamProvider(memory_payload=[
        {"category": "fact", "content": "两位数乘法进位还不稳", "item_no": 2, "confidence": 0.7}])
    monkeypatch.setattr("app.api.v1.attempts.get_provider", lambda: provider)
    other_paper = _paper(db, child_id)
    second = _start(client, kid, child_id, other_paper.id, kind="practice").json()["id"]
    _answer(client, kid, second, 1, "B. 4", kind="choice")
    _answer(client, kid, second, 2, "208")
    assert _submit(client, kid, second).status_code == 200

    # 两次作答记录都在，但有效证据只有一次 → 不许提候选
    assert _memory_rows(db, second) == []

    db.expire_all()
    changes = (db.get(AssessmentAttempt, uuid.UUID(str(second))).report or {}).get(
        "knowledge_changes") or []
    change = [c for c in changes if c["point"] == "两位数乘法"][-1]
    assert change["verdict"] == "correct"
    assert change["evidence_attempts"] == 1       # 有效轮次：判不准那轮不算
    assert change["evidence_papers"] == 1         # 有效试卷：同一口径
    assert change["evidence_valid"] == 1          # 有效证据次数：准入用这个
    assert change["evidence_observed"] == 2       # 实际作答观察两次（判不准那轮也算看过）
    assert change["evidence_events"] == 2         # 两条轨迹（还没有复核）

    # 判不准那条轨迹**没被删掉**：历史完整，只是不凑准入
    events = db.execute(select(KnowledgeEvent).where(
        KnowledgeEvent.point == "两位数乘法")).scalars().all()
    assert {event.verdict for event in events} == {"uncertain", "correct"}
    assert len({event.attempt_id for event in events}) == 2   # 两轮都存在，只有一轮能定论


def test_memory_ledger_reports_missing_unexpected_and_legacy(client, db):
    """账本与库**双向**对账：``missing``（账本有库没有）、``unexpected``（库有账本没有）、
    ``legacy``（旧格式报告只有库里的行，不能被读成「从没产生过候选」）。"""
    token, child_id = _setup(client, email="memory-ledger-backend@example.com")
    paper = _paper(db, child_id)
    kid = _child_token(client)
    attempt_id = uuid.UUID(_start(client, kid, child_id, paper.id).json()["id"])
    _answer(client, kid, attempt_id, 1, "B. 4", kind="choice")
    assert _submit(client, kid, attempt_id).status_code == 200

    attempt = db.get(AssessmentAttempt, attempt_id)
    child = db.get(ChildProfile, uuid.UUID(str(child_id)))
    ghost_id = uuid.uuid4()                       # 账本里有、库里没有
    attempt.report = {**(attempt.report or {}),
                      "memory_proposals": {"proposal_ids": [str(ghost_id)]}}
    unlinked = MemoryEvent(
        family_id=child.family_id, child_id=child.id, category="fact",
        content="库里有一条账本没记的候选", source_quote="第 1 题：12 ÷ 3 = 4",
        source_attempt_id=attempt_id, source_item_no=1,
        status="pending", provenance_type="model", proposed_by="model:test")
    db.add(unlinked)
    db.flush()

    got = _exam_memory_rows(db, attempt)
    assert got["format"] == "ledger" and got["legacy"] is False
    assert got["expected"] == 1
    assert got["items"] == []                                   # 账本那条库里没有
    assert [row["id"] for row in got["missing"]] == [str(ghost_id)]
    assert got["missing"][0]["ledger"] == "missing"
    assert got["missing"][0]["status"] == "invalid"
    assert [row["id"] for row in got["unexpected"]] == [str(unlinked.id)]
    assert got["unexpected"][0]["ledger"] == "unexpected"
    assert got["unexpected"][0]["status"] == "pending"          # 真状态不能被藏掉

    # 旧格式：报告没有 proposal_ids，只有库里的行
    attempt.report = {**attempt.report, "memory_proposals": {"saved": 1}}
    got = _exam_memory_rows(db, attempt)
    assert got["legacy"] is True and got["format"] == "legacy"
    assert got["expected"] is None and got["items"] == [] and got["missing"] == []
    assert [row["id"] for row in got["unexpected"]] == [str(unlinked.id)]

    # 旧格式 + 库里也没有行（saved=0/空账本）：**仍是旧格式**，不能被读成
    # 新格式的「确实没有候选」——格式看报告有没有 proposal_ids 字段，不看库里有几行。
    db.delete(unlinked)
    db.flush()
    got = _exam_memory_rows(db, attempt)                 # report 仍是 {"saved": 1}
    assert got["legacy"] is True and got["format"] == "legacy"
    assert got["expected"] is None
    assert got["items"] == [] and got["missing"] == [] and got["unexpected"] == []

    # 新格式、确实没有候选：expected=0，legacy=False（这才叫「确实没有」）
    attempt.report = {**attempt.report, "memory_proposals": {"proposal_ids": [], "rejected": 0}}
    got = _exam_memory_rows(db, attempt)
    assert got["legacy"] is False and got["format"] == "ledger"
    assert got["expected"] == 0
    assert got["items"] == [] and got["unexpected"] == []

    # 新格式、账本与库不一致（库里多一条）：账面 expected=0，多出来的不会消失
    stray = MemoryEvent(
        family_id=child.family_id, child_id=child.id, category="fact",
        content="报告没记账但库里有一条", source_quote="第 2 题：13 × 16",
        source_attempt_id=attempt_id, source_item_no=2,
        status="pending", provenance_type="model", proposed_by="model:test")
    db.add(stray)
    db.flush()
    got = _exam_memory_rows(db, attempt)
    assert got["expected"] == 0 and got["legacy"] is False
    assert [row["id"] for row in got["unexpected"]] == [str(stray.id)]


def test_append_knowledge_changes_is_idempotent_and_fails_closed():
    """历史只追加，但同一条轨迹（``event_id``）不许重复记账；没 ``event_id`` 的不记账。"""
    attempt = SimpleNamespace(report={"knowledge_changes": [
        {"item_no": 2, "event_id": "ev-1", "verdict": "uncertain"}]})
    review_change = {"item_no": 2, "event_id": "ev-2", "verdict": "incorrect"}

    assert _append_knowledge_changes(attempt, [review_change]) == 1
    assert len(attempt.report["knowledge_changes"]) == 2
    # 重试 / 重放：同一条轨迹不许再记一次
    assert _append_knowledge_changes(attempt, [review_change]) == 0
    assert len(attempt.report["knowledge_changes"]) == 2
    # 没有 event_id → 核不了来源，不写账
    assert _append_knowledge_changes(attempt, [{"item_no": 2}]) == 0
    # 同一批里出现两个相同 event_id：只追加第一条（v4 主人复核：批内也要去重）
    dup = {"item_no": 2, "event_id": "ev-3", "verdict": "correct"}
    assert _append_knowledge_changes(attempt, [dup, dict(dup)]) == 1
    assert len(attempt.report["knowledge_changes"]) == 3


def test_evidence_counts_dedupe_review_and_same_paper():
    """有效证据按实际作答去重：原始判定 + 人工复核只算一份（v4 主人定的核心判准）。

    ``KnowledgeEvent`` 这么数不数行数：同一道题的原始判定与复核事件同
    ``(attempt_id, point)``，只贡献一份证据；同一次作答里同一知识点的多道题同理
    （粒度比 ``(attempt_id, item_no)`` 粗一档，等批次 2 落 ``item_no`` 再细化）。
    """
    def event(attempt_id, assessment_id="paper-a"):
        return SimpleNamespace(attempt_id=attempt_id, assessment_id=assessment_id,
                               point="两位数乘法")

    original = event("t1")
    reviewed = event("t1")          # 同一道题的复核事件：同 attempt、同知识点
    second_round = event("t2", assessment_id="paper-b")
    counts = diagnosis.count_effective_evidence([original, reviewed, second_round])
    assert counts == {"attempts": 2, "papers": 2, "valid": 2}   # 三条轨迹 → 两份证据


UNCERTAIN_JUDGE = {"items": [{"no": 2, "verdict": "uncertain", "confidence": 0.4,
                              "reason": "步骤看不清，判不了对错"}]}


class FakeJudgeWithUncertainMemory(FakeExamProvider):
    """阅卷返回「判不准」；记忆提案仍用父类的固定 payload。"""

    def __init__(self, judge_payload, memory_payload=None):
        super().__init__(memory_payload)
        self.judge_payload = judge_payload

    async def chat(self, messages, *, temperature=0.6, max_tokens=800):
        if "记忆提案器" in (messages[0].content if messages else ""):
            return await super().chat(messages, temperature=temperature, max_tokens=max_tokens)
        return ChatResult(content=json.dumps(self.judge_payload, ensure_ascii=False),
                          model="exam-fake")


def test_review_keeps_original_verdict_and_appends_trace_once(client, db, monkeypatch):
    """人工复核：原判定不动、复核单独留列、轨迹追加一条；再点一次不重复记账。"""
    token, child_id = _setup(client, email="exam-review-once@example.com")
    paper = _paper(db, child_id)
    kid = _child_token(client)
    provider = FakeJudgeWithUncertainMemory(UNCERTAIN_JUDGE, memory_payload=[])
    monkeypatch.setattr("app.api.v1.attempts.get_provider", lambda: provider)

    attempt_id = _start(client, kid, child_id, paper.id).json()["id"]
    _answer(client, kid, attempt_id, 1, "B. 4", kind="choice")
    _answer(client, kid, attempt_id, 2, "210")
    assert _submit(client, kid, attempt_id).status_code == 200

    aid = uuid.UUID(str(attempt_id))

    def answer_row():
        return db.execute(select(AttemptAnswer).where(
            AttemptAnswer.attempt_id == aid,
            AttemptAnswer.item_no == 2)).scalars().one()

    db.expire_all()
    row = answer_row()
    assert row.verdict == "uncertain" and row.reviewed_verdict is None
    ledger_before = list((db.get(AssessmentAttempt, aid).report or {}).get(
        "knowledge_changes") or [])

    reviewed = client.post(f"/api/v1/attempts/{attempt_id}/answers/2/review",
                           headers=auth(token),
                           json={"verdict": "incorrect", "note": "进位确实漏了"})
    assert reviewed.status_code == 200, reviewed.text

    db.expire_all()
    row = answer_row()
    assert row.verdict == "uncertain"              # 原判定一格没动
    assert row.reviewed_verdict == "incorrect"     # 复核单独留列
    assert row.review_note == "进位确实漏了"

    ledger_after = list((db.get(AssessmentAttempt, aid).report or {}).get(
        "knowledge_changes") or [])
    assert len(ledger_after) == len(ledger_before) + 1
    assert ledger_after[-1]["verdict"] == "incorrect"
    assert ledger_after[-1]["item_no"] == 2 and ledger_after[-1]["event_id"]
    # 同一次作答在轨迹里有两条判定：原始 uncertain + 复核 incorrect（只追加）
    events = db.execute(select(KnowledgeEvent).where(
        KnowledgeEvent.attempt_id == aid,
        KnowledgeEvent.point == "两位数乘法")).scalars().all()
    assert {event.verdict for event in events} == {"uncertain", "incorrect"}

    # 再点一次：409，账本不再增长（不重复记账）
    assert client.post(f"/api/v1/attempts/{attempt_id}/answers/2/review",
                       headers=auth(token), json={"verdict": "incorrect"}).status_code == 409
    db.expire_all()
    ledger_again = list((db.get(AssessmentAttempt, aid).report or {}).get(
        "knowledge_changes") or [])
    assert len(ledger_again) == len(ledger_after)


def test_review_does_not_double_count_same_answer_as_evidence(client, db, monkeypatch):
    """原始判错 + 人工复核改对 + 第二轮明确判定：三条轨迹只算两份有效证据。

    v4 主人复核的核心判准：「系统把同一件事记录了两遍，就误以为自己观察了孩子
    两次。」历史 3 条一条不删，但 ``evidence_valid`` 必须是 2，不能凑出 3 次准入。
    注：复核接口本批只放行 ``uncertain`` 题；这里直接写模型模拟「家长把确定判错
    改判为对」，只为验证计数口径——以后若放开改判，这条口径已经兜得住。
    """
    token, child_id = _setup(client, email="exam-review-dedupe@example.com")
    paper = _paper(db, child_id)
    kid = _child_token(client)
    provider = FakeExamProvider(memory_payload=[])
    monkeypatch.setattr("app.api.v1.attempts.get_provider", lambda: provider)

    first_id = _start(client, kid, child_id, paper.id).json()["id"]
    _answer(client, kid, first_id, 2, "210")
    assert _submit(client, kid, first_id).status_code == 200

    aid = uuid.UUID(str(first_id))
    db.expire_all()
    row = db.execute(select(AttemptAnswer).where(
        AttemptAnswer.attempt_id == aid,
        AttemptAnswer.item_no == 2)).scalars().one()
    assert row.verdict == "incorrect"          # 模型判错、还没复核

    # 模拟家长复核改判：原始判定一格不动，只补 reviewed_verdict（与真实复核同一写路径）
    row.reviewed_verdict = "correct"
    db.flush()
    attempt1 = db.get(AssessmentAttempt, aid)
    answers = db.execute(select(AttemptAnswer).where(
        AttemptAnswer.attempt_id == aid)).scalars().all()
    reviewed_changes = diagnosis.apply_knowledge(
        db, attempt=attempt1, subject=paper.subject, items=ITEMS,
        answers=answers, only_item_no=2, reviewed=True)
    db.commit()
    assert reviewed_changes[0]["evidence_valid"] == 1     # 同一份作答，复核不新增证据
    assert reviewed_changes[0]["evidence_observed"] == 1  # 同一份作答，复核也不新增观察
    assert reviewed_changes[0]["evidence_events"] == 2    # 但轨迹留了两条：原始判定 + 复核
    assert reviewed_changes[0]["evidence_attempts"] == 1

    # 第二轮换一份卷子，明确答对
    second_paper = _paper(db, child_id)
    second_id = _start(client, kid, child_id, second_paper.id, kind="practice").json()["id"]
    _answer(client, kid, second_id, 2, "208")
    assert _submit(client, kid, second_id).status_code == 200

    db.expire_all()
    second_aid = uuid.UUID(str(second_id))
    changes = (db.get(AssessmentAttempt, second_aid).report or {}).get(
        "knowledge_changes") or []
    change = next(c for c in changes if c["point"] == "两位数乘法")
    assert change["evidence_valid"] == 2          # 两轮作答 = 两份证据（不是 3 条轨迹）
    assert change["evidence_attempts"] == 2
    assert change["evidence_papers"] == 2
    assert change["evidence_observed"] == 2       # 实际作答观察 2 次：复核不新增观察
    assert change["evidence_events"] == 3         # 历史轨迹 3 条：原始错 + 复核对 + 第二轮对

    events = db.execute(select(KnowledgeEvent).where(
        KnowledgeEvent.child_id == uuid.UUID(str(child_id)),
        KnowledgeEvent.point == "两位数乘法")).scalars().all()
    assert len(events) == 3                       # 历史一条不删：原始错 + 复核对 + 第二轮对
    assert {event.verdict for event in events} == {"incorrect", "correct"}

    # 准入：只有 2 份有效证据、状态没跨台阶时不许放行（不许拿 3 条轨迹凑够 3 次）
    flat = {**change, "changed": False, "from": "stable", "to": "stable"}
    assert memory_service.eligible_for_long_term([flat]) == []


def test_review_events_cannot_push_status_or_admit_memory(client, db, monkeypatch):
    """v6（12-09 主人定）：两轮真实作答、两份有效证据；同一轮对同一知识点多道题
    反复复核，只许留痕，不许把学习状态推过台阶，更不许因此进长期记忆。

    旧缺口：``knowledge_states.evidence_count`` 按事件条数上涨，复核追加的事件能
    把状态从 learning 推到 stable；准入又只看到 attempts=2 + changed=True 就放行。
    新口径：状态按**真实作答轮次**聚合；同一轮复核再多也只有一个轮次。
    """
    token, child_id = _setup(client, email="exam-review-status@example.com")
    kid = _child_token(client)

    # 第一轮：明确答对（learning，一份有效证据、一个判对轮次）。
    first_provider = FakeExamProvider(memory_payload=[])
    monkeypatch.setattr("app.api.v1.attempts.get_provider", lambda: first_provider)
    first_paper = _paper(db, child_id)
    first = _start(client, kid, child_id, first_paper.id).json()["id"]
    _answer(client, kid, first, 2, "208")
    assert _submit(client, kid, first).status_code == 200
    assert _memory_rows(db, first) == []

    # 第二轮：同一知识点三道题全判不准（0 份有效证据），家长随后复核两道成对。
    # 复核把它们补成第二份有效证据、第二个「判对轮次」——但这是同一轮，不是新观察，
    # 状态不许因此从 learning 跨到 stable。
    shaky = FakeExamProvider(memory_payload=[], judge_payload={"items": [
        {"no": 1, "verdict": "correct", "confidence": 0.4, "error_type": None,
         "reason": "拿不准"},
        {"no": 2, "verdict": "correct", "confidence": 0.4, "error_type": None,
         "reason": "拿不准"},
        {"no": 3, "verdict": "correct", "confidence": 0.4, "error_type": None,
         "reason": "拿不准"},
    ]})
    monkeypatch.setattr("app.api.v1.attempts.get_provider", lambda: shaky)
    same_point = [{**ITEMS[1], "no": no} for no in (1, 2, 3)]
    second_paper = _paper(db, child_id, items=same_point)
    second = _start(client, kid, child_id, second_paper.id, kind="practice").json()["id"]
    _answer(client, kid, second, 1, "208 吧")
    _answer(client, kid, second, 2, "208 吧")
    _answer(client, kid, second, 3, "208 吧")
    assert _submit(client, kid, second).status_code == 200
    assert _memory_rows(db, second) == []     # 还没形成第二份有效证据，不许提候选

    for no in (2, 3):
        reviewed = client.post(f"/api/v1/attempts/{second}/answers/{no}/review",
                               headers=auth(token), json={"verdict": "correct"})
        assert reviewed.status_code == 200, reviewed.text

    db.expire_all()
    state = db.execute(select(KnowledgeState).where(
        KnowledgeState.child_id == uuid.UUID(str(child_id)),
        KnowledgeState.subject == second_paper.subject,
        KnowledgeState.point == "两位数乘法")).scalars().one()
    assert state.status == "learning"         # 复核没有把这一轮多算一档

    changes = (db.get(AssessmentAttempt, uuid.UUID(str(second))).report or {}).get(
        "knowledge_changes") or []
    final = [c for c in changes if c["point"] == "两位数乘法"][-1]
    assert final["evidence_events"] == 6      # 历史一条不删：1 对 + 3 判不准 + 2 复核
    assert final["evidence_observed"] == 2    # 真实作答只有两轮
    assert final["evidence_valid"] == 2
    assert final["evidence_attempts"] == 2
    # 两个轮次按事件聚合后都判对——但第二轮这个「对」是复核补的，不能推到 stable；
    # v7：要区分出「只按原始作答判定」的判对轮次，现在只有第一轮是真的。
    assert final["evidence_correct_attempts"] == 2
    assert final["evidence_stable_attempts"] == 1
    assert final["to"] == "learning" and final["changed"] is False
    assert memory_service.eligible_for_long_term(changes) == []
    assert _memory_rows(db, second) == []


def test_third_real_correct_round_stable_excludes_reviewed_round(
        client, db, monkeypatch):
    """v7（12-09 主人定）：第三轮真实判对可以到 stable，但复核补出的第二轮不能被算进
    ``evidence_stable_attempts``。

    场景：R1 真实判对 → learning；R2 判不准后家长复核成对 → 仍是 learning；R3 真实
    判对 → 真实判对轮次是 R1+R3=2，R2 的复核不增加它，所以 stable 是两轮真实表现
    的结果，不是复核间接凑出来的。若 v6 的 ``evidence_correct_attempts`` 口径被拿来
    当 stable 依据，这里会看到 3 个判对轮次，分不清哪一轮是复核补的。
    """
    token, child_id = _setup(client, email="exam-third-round@example.com")
    kid = _child_token(client)

    first_provider = FakeExamProvider(memory_payload=[])
    monkeypatch.setattr("app.api.v1.attempts.get_provider", lambda: first_provider)
    first_paper = _paper(db, child_id)
    first = _start(client, kid, child_id, first_paper.id).json()["id"]
    _answer(client, kid, first, 2, "208")
    assert _submit(client, kid, first).status_code == 200

    shaky = FakeExamProvider(memory_payload=[], judge_payload={"items": [
        {"no": 1, "verdict": "correct", "confidence": 0.4, "error_type": None,
         "reason": "拿不准"},
        {"no": 2, "verdict": "correct", "confidence": 0.4, "error_type": None,
         "reason": "拿不准"},
        {"no": 3, "verdict": "correct", "confidence": 0.4, "error_type": None,
         "reason": "拿不准"},
    ]})
    monkeypatch.setattr("app.api.v1.attempts.get_provider", lambda: shaky)
    same_point = [{**ITEMS[1], "no": no} for no in (1, 2, 3)]
    second_paper = _paper(db, child_id, items=same_point)
    second = _start(client, kid, child_id, second_paper.id, kind="practice").json()["id"]
    _answer(client, kid, second, 1, "208 吧")
    _answer(client, kid, second, 2, "208 吧")
    _answer(client, kid, second, 3, "208 吧")
    assert _submit(client, kid, second).status_code == 200
    for no in (2, 3):
        reviewed = client.post(f"/api/v1/attempts/{second}/answers/{no}/review",
                               headers=auth(token), json={"verdict": "correct"})
        assert reviewed.status_code == 200, reviewed.text

    db.expire_all()
    state = db.execute(select(KnowledgeState).where(
        KnowledgeState.child_id == uuid.UUID(str(child_id)),
        KnowledgeState.subject == second_paper.subject,
        KnowledgeState.point == "两位数乘法")).scalars().one()
    assert state.status == "learning"

    # R3：换一份卷子，真实判对。R1+R3 是两个真实判对轮次，可以到 stable。
    third_provider = FakeExamProvider(memory_payload=[])
    monkeypatch.setattr("app.api.v1.attempts.get_provider", lambda: third_provider)
    third_paper = _paper(db, child_id)
    third = _start(client, kid, child_id, third_paper.id, kind="practice").json()["id"]
    _answer(client, kid, third, 2, "208")
    assert _submit(client, kid, third).status_code == 200

    db.expire_all()
    state = db.execute(select(KnowledgeState).where(
        KnowledgeState.child_id == uuid.UUID(str(child_id)),
        KnowledgeState.subject == third_paper.subject,
        KnowledgeState.point == "两位数乘法")).scalars().one()
    assert state.status == "stable"

    changes = (db.get(AssessmentAttempt, uuid.UUID(str(third))).report or {}).get(
        "knowledge_changes") or []
    final = [c for c in changes if c["point"] == "两位数乘法"][-1]
    assert final["from"] == "learning" and final["to"] == "stable"
    assert final["changed"] is True
    # 3 个事件聚合判对轮次；但只有 R1、R3 是真实作答时的明确判对，R2 复核不算。
    assert final["evidence_correct_attempts"] == 3
    assert final["evidence_stable_attempts"] == 2
    assert _memory_rows(db, third) == []      # provider 没给候选，不是因为准入被误拦


def test_later_non_review_call_cannot_reuse_reviewed_round_for_stable(
        client, db, monkeypatch):
    """v7（12-09 主人定）：复核改判出来的「判对轮次」不能在后续非复核调用里被拿去凑
    stable。

    这是 v6 的延迟缺口：第二轮两题原本判不准，家长复核成对；当场 `reviewed=True`
    挡住了 stable。但如果之后又跑一次**非复核**的 ``apply_knowledge``（重试、补算、
    重新结算等），v6 会从历史事件里把第二轮也算成判对，凑够两个轮次后推成 stable。
    v7 的 ``evidence_stable_attempts`` 只读 ``AttemptAnswer.verdict``（作答当时的
    原始判定），复核写的 ``reviewed_verdict`` 不增加它，所以这里必须停在 learning。
    """
    token, child_id = _setup(client, email="exam-review-delayed@example.com")
    kid = _child_token(client)

    first_provider = FakeExamProvider(memory_payload=[])
    monkeypatch.setattr("app.api.v1.attempts.get_provider", lambda: first_provider)
    first_paper = _paper(db, child_id)
    first = _start(client, kid, child_id, first_paper.id).json()["id"]
    _answer(client, kid, first, 2, "208")
    assert _submit(client, kid, first).status_code == 200

    shaky = FakeExamProvider(memory_payload=[], judge_payload={"items": [
        {"no": 1, "verdict": "correct", "confidence": 0.4, "error_type": None,
         "reason": "拿不准"},
        {"no": 2, "verdict": "correct", "confidence": 0.4, "error_type": None,
         "reason": "拿不准"},
        {"no": 3, "verdict": "correct", "confidence": 0.4, "error_type": None,
         "reason": "拿不准"},
    ]})
    monkeypatch.setattr("app.api.v1.attempts.get_provider", lambda: shaky)
    same_point = [{**ITEMS[1], "no": no} for no in (1, 2, 3)]
    second_paper = _paper(db, child_id, items=same_point)
    second = _start(client, kid, child_id, second_paper.id, kind="practice").json()["id"]
    _answer(client, kid, second, 1, "208 吧")
    _answer(client, kid, second, 2, "208 吧")
    _answer(client, kid, second, 3, "208 吧")
    assert _submit(client, kid, second).status_code == 200
    for no in (2, 3):
        reviewed = client.post(f"/api/v1/attempts/{second}/answers/{no}/review",
                               headers=auth(token), json={"verdict": "correct"})
        assert reviewed.status_code == 200, reviewed.text

    db.expire_all()
    state = db.execute(select(KnowledgeState).where(
        KnowledgeState.child_id == uuid.UUID(str(child_id)),
        KnowledgeState.subject == second_paper.subject,
        KnowledgeState.point == "两位数乘法")).scalars().one()
    assert state.status == "learning"

    # 模拟后续的非复核重算：不传 reviewed=True，也不是一次新的真实作答。
    second_attempt = db.get(AssessmentAttempt, uuid.UUID(str(second)))
    second_assessment = db.get(Assessment, second_attempt.assessment_id)
    second_answers = db.execute(select(AttemptAnswer).where(
        AttemptAnswer.attempt_id == uuid.UUID(str(second)))).scalars().all()
    changes = diagnosis.apply_knowledge(
        db, attempt=second_attempt, subject=second_assessment.subject,
        items=list(second_assessment.items or []), answers=second_answers,
        reviewed=False)
    db.commit()
    db.expire_all()

    state = db.execute(select(KnowledgeState).where(
        KnowledgeState.child_id == uuid.UUID(str(child_id)),
        KnowledgeState.subject == second_paper.subject,
        KnowledgeState.point == "两位数乘法")).scalars().one()
    assert state.status == "learning"        # 复核补的轮次没有被算成真实判对
    final = [c for c in changes if c["point"] == "两位数乘法"][-1]
    assert final["evidence_correct_attempts"] == 2   # 事件聚合仍能看到复核
    assert final["evidence_stable_attempts"] == 1    # 真实判对只有第一轮
    assert final["to"] == "learning" and final["changed"] is False
    assert memory_service.eligible_for_long_term(changes) == []
    assert _memory_rows(db, second) == []


def test_validate_exam_proposal_rejects_evaluation_unknown_item_and_uncertain():
    """规则闸门单测：收紧后不再靠「交卷时恰好够格」，把每条规则单独钉死。"""
    items = {1: {"no": 1, "point": "除法含义", "stem": "12 ÷ 3 = ?"},
             2: {"no": 2, "point": "两位数乘法", "stem": "13 × 16 = ?"}}
    unsure = {2: SimpleNamespace(item_no=2, verdict="uncertain", reviewed_verdict=None)}
    eligible = {"除法含义", "两位数乘法"}

    def check(proposal, **kw):
        kw.setdefault("eligible_points", eligible)   # 必填参数：v4 起不允许省略
        return memory_service.validate_exam_proposal(
            proposal=proposal, items_by_no=items, **kw)

    ok, reason = check({"category": "fact", "content": "孩子比较粗心", "item_no": 2})
    assert not ok and "评价" in reason
    ok, _ = check({"category": "goal", "content": "下次要考一百分", "item_no": 1})
    assert not ok
    ok, _ = check({"category": "fact", "content": "除法含义已经稳了", "item_no": 99})
    assert not ok
    # 知识点还没攒够独立证据
    ok, reason = check({"category": "fact", "content": "除法含义这两轮都答对了", "item_no": 2},
                       eligible_points={"除法含义"})
    assert not ok and "独立证据" in reason
    # 调用方传 None：不许当成「不检查知识点」，直接拒（v4 主人定的失败关闭）
    ok, reason = check({"category": "fact", "content": "除法含义这两轮都答对了", "item_no": 1},
                       answers_by_no={1: SimpleNamespace(item_no=1, verdict="correct",
                                                        reviewed_verdict=None)},
                       eligible_points=None)
    assert not ok and "准入" in reason
    # 判不准的题不许变成对孩子的判断（12-09 硬拦）
    ok, reason = check({"category": "fact", "content": "除法含义这两轮都答对了", "item_no": 2},
                       answers_by_no=unsure)
    assert not ok and "判不准" in reason
    answered = {1: SimpleNamespace(item_no=1, verdict="correct", reviewed_verdict=None)}
    ok, _ = check({"category": "fact", "content": "除法含义这两轮都答对了", "item_no": 1},
                  answers_by_no=answered, eligible_points=eligible)
    assert ok
    # 空白题（没有 AttemptAnswer 行）不许形成能力评价
    ok, reason = check({"category": "fact", "content": "除法含义这两轮都答对了", "item_no": 1},
                       answers_by_no={}, eligible_points=eligible)
    assert not ok and "空白" in reason
    # 调用方没给作答记录 → 核不了，失败关闭
    ok, reason = check({"category": "fact", "content": "除法含义这两轮都答对了", "item_no": 1},
                       eligible_points=eligible)
    assert not ok and "作答记录" in reason
    # 判定不是明确的对/错（例如 skipped）也不许提
    skipped = {1: SimpleNamespace(item_no=1, verdict="skipped", reviewed_verdict=None)}
    ok, reason = check({"category": "fact", "content": "除法含义这两轮都答对了", "item_no": 1},
                       answers_by_no=skipped, eligible_points=eligible)
    assert not ok


def test_eligible_requires_independent_attempts_and_blocks_uncertain():
    """证据要算独立：一份卷子 3 道题 ≠ 3 次学习表现；uncertain 不提；首次作答不算跨台阶。

    12-09 复核补：准入的「够 3 次」只数**有效证据**（``evidence_valid``）；
    轨迹条数（``evidence_events``）或实际观察次数（``evidence_observed``，含判不准）
    再大也不许凑这个门槛。

    v6 再补：``changed`` 不再等于够格——只有状态确实到 ``stable``，且这个台阶由
    ``evidence_stable_attempts``（**只按原始作答判定**聚合后判对的轮次数）证明时才算。
    v7 再补：``evidence_correct_attempts`` 可以含复核改判，只给报告看；准入只认
    ``evidence_stable_attempts``，复核补出来的「对」不能在后续调用里凑第二个轮次。
    旧口径里 ``weak→learning`` 的台阶会把「第二次答对」直接放进来，现在不放了。
    """
    base = {"point": "两位数乘法", "from": "learning", "to": "stable", "changed": True,
            "evidence_events": 5, "evidence_observed": 2,
            "evidence_valid": 2, "evidence_attempts": 2,
            "evidence_correct_attempts": 2, "evidence_stable_attempts": 2,
            "verdict": "correct"}
    assert memory_service.eligible_for_long_term([base]) == [base]
    # 状态只到 learning：即使 changed=True、两个轮次也够，也不再放行
    learning_step = {**base, "from": "weak", "to": "learning",
                     "evidence_events": 3, "evidence_valid": 1,
                     "evidence_correct_attempts": 1, "evidence_stable_attempts": 1}
    assert memory_service.eligible_for_long_term([learning_step]) == []
    # 到了 stable 但只有 1 个真实轮次判对：复核堆出来的台阶不算数
    unproven = {**base, "evidence_correct_attempts": 2,
                "evidence_stable_attempts": 1}
    assert memory_service.eligible_for_long_term([unproven]) == []
    # 旧报告没有 evidence_stable_attempts → 失败关闭，不退回用含复核的 correct 计数
    legacy_stable = {**base, "evidence_correct_attempts": 2}
    legacy_stable.pop("evidence_stable_attempts")
    assert memory_service.eligible_for_long_term([legacy_stable]) == []
    crowded = {**base, "evidence_events": 3, "evidence_observed": 2,
               "evidence_valid": 3, "evidence_attempts": 1}
    assert memory_service.eligible_for_long_term([crowded]) == []
    unsure = {**base, "verdict": "uncertain"}
    assert memory_service.eligible_for_long_term([unsure]) == []
    first_time = {**base, "from": None}
    assert memory_service.eligible_for_long_term([first_time]) == []
    enough = {**base, "changed": False, "from": "stable", "to": "stable",
              "evidence_events": 4, "evidence_observed": 3, "evidence_valid": 3}
    assert memory_service.eligible_for_long_term([enough]) == [enough]
    # 实际观察次数够、有效次数不够 → 不放行：三次观察里只有一次能定论，不算「了解了孩子」
    noisy = {**enough, "evidence_observed": 3, "evidence_valid": 1}
    assert memory_service.eligible_for_long_term([noisy]) == []
    # 缺 evidence_valid（旧的调用方/旧报告）→ 失败关闭，不许退回用旧字段 evidence_count
    legacy_change = {**enough, "evidence_count": 5}
    legacy_change.pop("evidence_valid")
    assert memory_service.eligible_for_long_term([legacy_change]) == []
    # 失败关闭（12-09 主人定）：只要判定不是明确的对/错，一律不放行
    for bad_verdict in ("", "skipped", "partial", None):
        assert memory_service.eligible_for_long_term(
            [{**base, "verdict": bad_verdict}]) == []
    assert memory_service.eligible_for_long_term(
        [{k: v for k, v in base.items() if k != "verdict"}]) == []   # 缺 verdict


def test_chat_during_answering_hides_answers_and_replaces_leaks(client, db, exam_ai, monkeypatch):
    token, child_id = _setup(client, email="answer-guard@example.com")
    paper = _paper(db, child_id)
    kid = _child_token(client)
    attempt_id = _start(client, kid, child_id, paper.id).json()["id"]
    _answer(client, kid, attempt_id, 1, "B. 4", kind="choice")
    _answer(client, kid, attempt_id, 2, "210")

    conv = client.post(f"/api/v1/children/{child_id}/conversations",
                       headers=auth(token), json={})
    assert conv.status_code == 201, conv.text
    conv_id = conv.json()["id"]

    provider = LeakyChatProvider("第二题算 208，你写 210 是进位丢了；第一题选 B。")
    monkeypatch.setattr("app.api.v1.chat.get_provider", lambda: provider)
    sent = client.post(f"/api/v1/conversations/{conv_id}/messages",
                       headers=auth(kid), json={"content": "第二题答案是多少？"})
    assert sent.status_code == 200, sent.text
    body = sent.json()
    assert "208" not in body["assistant_message"]["content"]
    assert "选 B" not in body["assistant_message"]["content"]
    assert body["assistant_message"]["content"]

    # 提示词里没有标准答案/提示，只有「答题期只许鼓励」的硬规矩
    system = provider.calls[0][0].content
    assert "208" not in system
    assert "先想「平均分」是除法" not in system
    assert "只许鼓励" in system
    assert "不许给提示" in system


class EmptyReasoningThenJson:
    """模拟方舟：第一次把 max_tokens 全花在 reasoning 上，content 是空串。"""

    name = "empty-then-json"

    def __init__(self):
        self.max_tokens = []

    async def chat(self, messages, *, temperature=0.6, max_tokens=800):
        self.max_tokens.append(max_tokens)
        if len(self.max_tokens) == 1:
            return ChatResult(content="", model="empty-then-json")
        return ChatResult(
            content=json.dumps([{"category": "fact", "content": "除法含义还不稳",
                                 "item_no": 1, "confidence": 0.8}], ensure_ascii=False),
            model="empty-then-json")


def test_empty_reasoning_response_retries_with_larger_budget():
    provider = EmptyReasoningThenJson()
    proposals, error = asyncio.run(memory_service.propose_exam_memories_async(
        provider,
        subject="数学", grade="小学四年级",
        stable_points=[{"point": "除法含义", "label": "还要练", "to": "weak",
                        "evidence_events": 3, "evidence_observed": 2,
                        "changed": True, "error_type": "概念不清"}],
        items=[{"no": 1, "kind": "选择", "stem": "12÷3=？", "point": "除法含义"}],
        answers=[SimpleNamespace(item_no=1, verdict="incorrect", answer_text="4")],
    ))
    assert error is None
    assert len(proposals) == 1
    assert provider.max_tokens == [4000, 8000]


def test_exam_memory_prompt_counts_actual_answers_not_trace_rows():
    """v5（主人定）：喂给模型的「已作答 N 次」必须是实际作答次数。

    原始错 + 复核对 + 第二轮对 = 3 条轨迹、2 次实际作答——提示词只能说 2 次。
    """
    messages = memory_service.build_exam_memory_messages(
        subject="数学", grade="小学四年级",
        stable_points=[{"point": "两位数乘法", "label": "会了", "to": "stable",
                        "changed": True,
                        "evidence_events": 3, "evidence_observed": 2}],
        items=[], answers=[])
    text = "\n".join(message.content for message in messages)
    assert "已作答 2 次" in text
    assert "3 次" not in text


def test_memory_event_without_any_source_is_rejected_by_db(client, db):
    """v1.6 的「至少一个来源」兜底：既没有聊天消息、也没有摸底轮次就插不进去。"""
    _, child_id = _setup(client, email="memory-source-check@example.com")
    child = db.get(ChildProfile, uuid.UUID(str(child_id)))
    event = MemoryEvent(
        family_id=child.family_id, child_id=child.id, category="fact",
        content="没有来源的记忆不该存在", source_quote="（无来源）",
        status="pending", provenance_type="model", proposed_by="model:test")
    db.add(event)
    with pytest.raises(IntegrityError, match="ck_memory_has_source|CHECK constraint failed"):
        db.flush()
    db.rollback()


def test_same_exam_attempt_cannot_store_duplicate_category_and_content(client, db):
    """同一轮摸底、同一类别、同一句发现只能有一条，避免交卷重跑时重复记。"""
    _, child_id = _setup(client, email="memory-dedup@example.com")
    paper = _paper(db, child_id)
    kid = _child_token(client)
    attempt_id = uuid.UUID(_start(client, kid, child_id, paper.id).json()["id"])
    child = db.get(ChildProfile, uuid.UUID(str(child_id)))

    def make_event():
        return MemoryEvent(
            family_id=child.family_id, child_id=child.id, category="fact",
            content="试商还不稳", source_quote="第 2 题：试商",
            source_attempt_id=attempt_id, source_item_no=2,
            status="pending", provenance_type="model", proposed_by="model:test")

    db.add(make_event())
    db.flush()
    db.add(make_event())
    with pytest.raises(
            IntegrityError,
            match="uq_memory_attempt_category_content|UNIQUE constraint failed"):
        db.flush()
    db.rollback()
