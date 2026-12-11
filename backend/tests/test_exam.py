"""摸底考核（batch 50）：在线作答、自动阅卷、知识诊断、冷却、权限。

守的几条：
1. 孩子看得到题、看不到答案（`key/answer/hint` 在 `GET /attempts` 里被剥掉）；
2. 空白 = skipped，不判错；判不准 = uncertain，不判错，家长可确认；
3. 正式摸底同科目冷却，`practice` 不受限，`force` 必须带理由；
4. 知识点状态按证据推进，家长确认只追加、不改旧轨迹；
5. 孩子端**没有**诊断报告/答案的出口（403）。
"""
import json
import uuid
from datetime import datetime

import pytest
from sqlalchemy import select

from app.ai import grading as grading_mod
from app.ai.base import ChatResult
from app.models.assessment import Assessment
from app.models.child import ChildProfile
from app.models.exam import (
    AssessmentAttempt,
    AttemptAnswer,
    KnowledgeEvent,
    KnowledgeState,
)
from tests.conftest import auth, create_child, register

ITEMS = [
    {"no": 1, "level": "基础", "kind": "选择", "type": "选择", "point": "除法含义",
     "stem": "把 12 个苹果平均分给 3 个人，每人几个？", "options": ["A. 3", "B. 4", "C. 6"],
     "key": "B", "answer": "B。12 ÷ 3 = 4。", "hint": "先想「平均分」是除法。"},
    {"no": 2, "level": "中档", "kind": "填空", "type": "计算", "point": "两位数乘法",
     "stem": "13 × 16 = ____", "options": [], "key": "208",
     "answer": "208。13 × 16 = 13 × (10 + 6) = 130 + 78 = 208。", "hint": "拆成 10 和 6。"},
    {"no": 3, "level": "提高", "kind": "简答", "type": "简答", "point": "应用题列式",
     "stem": "一箱牛奶 24 盒，买 3 箱分给 8 个同学，每人几盒？说说你怎么算的。",
     "options": [], "key": "24 × 3 ÷ 8 = 9", "answer": "24 × 3 = 72，72 ÷ 8 = 9，每人 9 盒。",
     "hint": "先算总盒数。", "rubric": ["先算总数 24×3", "再按 8 人平均分", "答案 9 盒"]},
]


class FakeJudge:
    """模拟阅卷模型：给出预设的 JSON。规则已判对的题不会再调它。"""

    name = "judge"

    def __init__(self, payload: dict):
        self.payload = payload
        self.calls = 0

    async def chat(self, messages, *, temperature=0.6, max_tokens=800):
        self.calls += 1
        return ChatResult(content=json.dumps(self.payload, ensure_ascii=False), model="judge")


JUDGE_OK = {"items": [
    {"no": 2, "verdict": "incorrect", "confidence": 0.9, "error_type": "计算或表达错误",
     "reason": "把 13×16 算成 15×14 的结果 210 附近，进位丢了"},
    {"no": 3, "verdict": "correct", "confidence": 0.86, "error_type": None,
     "reason": "列式与结果都对"},
]}


@pytest.fixture()
def judge(monkeypatch):
    provider = FakeJudge(JUDGE_OK)
    monkeypatch.setattr("app.api.v1.attempts.get_provider", lambda: provider)
    return provider


def _setup(client, *, name="小鲸鱼", email="exam@example.com"):
    token = register(client, email=email)
    resp = create_child(client, token, name)
    assert resp.status_code == 201, resp.text
    return token, resp.json()["id"]


def _paper(db, child_id, *, subject="数学", target="formal", active=True, items=None):
    cid = uuid.UUID(str(child_id))
    # 一个孩子同时只能有一份 active 卷（部分唯一索引）；测试里换卷前先收起来
    for old in db.execute(select(Assessment).where(
            Assessment.child_id == cid, Assessment.status == "active")).scalars().all():
        old.status = "draft"
    db.flush()
    child = db.get(ChildProfile, cid)
    row = Assessment(
        family_id=child.family_id, child_id=child.id, subject=subject,
        title=f"{subject}摸底", grade_snapshot=child.grade, stage="primary_high",
        item_count=len(items or ITEMS), items=items or ITEMS,
        content_md="（测试卷）", status="active" if active else "draft",
        target=target, textbook="人教版", scope="两位数乘除",
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _child_token(client, name="小鲸鱼"):
    resp = client.post("/api/v1/auth/login", json={"email": f"{name}@kid.local", "password": "123456"})
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


def _start(client, token, child_id, assessment_id, **body):
    return client.post(f"/api/v1/children/{child_id}/assessments/{assessment_id}/attempts",
                       headers=auth(token), json=body)


def _answer(client, token, attempt_id, no, text, kind="text"):
    return client.put(f"/api/v1/attempts/{attempt_id}/answers/{no}", headers=auth(token),
                      json={"answer_kind": kind, "answer_text": text})


# ---------------------------------------------------------------- 规则判卷（单元）
@pytest.mark.parametrize("item,text,want", [
    ({"kind": "选择", "key": "B"}, "B. 4", "correct"),
    ({"kind": "选择", "key": "B"}, "b", "correct"),
    ({"kind": "选择", "key": "B"}, "A. 3", None),          # 明确对不上 → 交模型（可能是有理据的错）
    ({"kind": "判断", "key": "√"}, "对", "correct"),
    ({"kind": "判断", "key": "√"}, "×", "incorrect"),
    ({"kind": "填空", "key": "208"}, "２０８", "correct"),
    ({"kind": "填空", "key": "208"}, "208。", "correct"),
    ({"kind": "填空", "key": "208"}, "210", None),
    ({"kind": "填空", "key": "208"}, "", "skipped"),
    ({"kind": "简答", "key": "9"}, "每人 9 盒", None),      # 简答不做严格等值比较
])
def test_rule_verdict(item, text, want):
    assert grading_mod.rule_verdict(item, text) == want


def test_encouragement_never_leaks_answer():
    pool = grading_mod.ENCOURAGEMENTS
    for text in pool:
        assert "13 × 16" not in text and "208" not in text
    assert grading_mod.leaks_answer("答案是 208", ITEMS)
    assert not grading_mod.leaks_answer("先数一数有几个十", ITEMS)


# ---------------------------------------------------------------- 做题流程
def test_child_can_answer_and_resume(client, db, judge):
    token, child_id = _setup(client)
    paper = _paper(db, child_id)
    kid = _child_token(client)

    # 孩子那边先看得见「有卷子要做」
    brief = client.get(f"/api/v1/children/{child_id}/assessment", headers=auth(kid))
    assert brief.status_code == 200, brief.text
    assert brief.json()["available"] is True
    assert brief.json()["attempt_id"] is None

    started = _start(client, kid, child_id, paper.id)
    assert started.status_code == 201, started.text
    state = started.json()
    assert state["item_count"] == 3
    assert state["answered_count"] == 0
    assert state["encouragement"]
    # 答案不在孩子手里
    for q in state["questions"]:
        assert "key" not in q and "answer" not in q and "hint" not in q
        assert q["stem"]
    attempt_id = state["id"]

    saved = _answer(client, kid, attempt_id, 2, "210")
    assert saved.status_code == 200, saved.text
    assert saved.json()["answered_count"] == 1
    _answer(client, kid, attempt_id, 1, "B. 4", kind="choice")

    resumed = client.get(f"/api/v1/attempts/{attempt_id}", headers=auth(kid))
    assert resumed.json()["answers"] == {"1": "B. 4", "2": "210"}

    # 再点一次「开始」= 续答，不新建一轮
    again = _start(client, kid, child_id, paper.id)
    assert again.status_code == 201, again.text
    assert again.json()["id"] == attempt_id
    assert again.json()["answered_count"] == 2


def test_child_sees_result_without_scores(client, db, judge):
    token, child_id = _setup(client)
    paper = _paper(db, child_id)
    kid = _child_token(client)
    attempt_id = _start(client, kid, child_id, paper.id).json()["id"]
    _answer(client, kid, attempt_id, 1, "B. 4", kind="choice")
    _answer(client, kid, attempt_id, 2, "210")
    _answer(client, kid, attempt_id, 3, "24×3=72，72÷8=9，每人 9 盒。")

    submitted = client.post(f"/api/v1/attempts/{attempt_id}/submit", headers=auth(kid))
    assert submitted.status_code == 200, submitted.text
    body = submitted.json()
    assert body["graded"] is True
    assert "report" not in body and "answer" not in json.dumps(body)
    assert body["counts"]["correct"] >= 1
    assert isinstance(body["next_steps"], list)
    # 孩子拿不到家长那份报告
    assert client.get(f"/api/v1/attempts/{attempt_id}/report",
                      headers=auth(kid)).status_code == 403


def test_blank_answer_is_skipped_not_wrong(client, db, judge):
    token, child_id = _setup(client)
    paper = _paper(db, child_id)
    kid = _child_token(client)
    attempt_id = _start(client, kid, child_id, paper.id).json()["id"]
    _answer(client, kid, attempt_id, 1, "B. 4", kind="choice")
    client.post(f"/api/v1/attempts/{attempt_id}/submit", headers=auth(kid))

    answers = db.execute(select(AttemptAnswer).where(AttemptAnswer.attempt_id == uuid.UUID(attempt_id))).scalars().all()
    by_no = {a.item_no: a for a in answers}
    assert by_no[1].verdict == "correct"
    # 没写过的题不会凭空冒出「错」
    assert set(by_no) == {1}
    graded = db.get(AssessmentAttempt, uuid.UUID(attempt_id))
    assert (graded.report or {}).get("counts", {}).get("skipped") == 2
    report = client.get(f"/api/v1/attempts/{attempt_id}/report",
                        headers=auth(token)).json()
    rows = {r["no"]: r for r in report["items"]}
    assert rows[2]["verdict"] == "skipped"
    assert rows[3]["verdict"] == "skipped"
    assert rows[2]["child_answer"] == ""
    assert rows[2]["explanation"]
    assert {u["no"] for u in report["report"]["unanswered"]} == {2, 3}
    assert any("空着" in s for s in report["report"]["next_steps"])


def test_low_confidence_becomes_uncertain(client, db, monkeypatch):
    token, child_id = _setup(client)
    paper = _paper(db, child_id)
    kid = _child_token(client)
    attempt_id = _start(client, kid, child_id, paper.id).json()["id"]
    _answer(client, kid, attempt_id, 1, "B. 4", kind="choice")
    _answer(client, kid, attempt_id, 2, "208 吧")
    _answer(client, kid, attempt_id, 3, "我算不出来")

    shaky = FakeJudge({"items": [
        {"no": 2, "verdict": "correct", "confidence": 0.4, "error_type": None, "reason": "拿不准"},
        {"no": 3, "verdict": "incorrect", "confidence": 0.5, "error_type": "知识未接触",
         "reason": "拿不准"},
    ]})
    monkeypatch.setattr("app.api.v1.attempts.get_provider", lambda: shaky)
    client.post(f"/api/v1/attempts/{attempt_id}/submit", headers=auth(kid))

    answers = db.execute(select(AttemptAnswer).where(AttemptAnswer.attempt_id == uuid.UUID(attempt_id))).scalars().all()
    for row in answers:
        if row.item_no in (2, 3):
            assert row.verdict == "uncertain"
    report = client.get(f"/api/v1/attempts/{attempt_id}/report", headers=auth(token)).json()
    assert len(report["report"]["pending_confirm"]) == 2
    rows = {r["no"]: r for r in report["items"]}
    assert rows[2]["needs_review"] is True
    assert rows[2]["key"]


def test_parent_review_updates_knowledge_once(client, db, monkeypatch):
    token, child_id = _setup(client)
    paper = _paper(db, child_id)
    kid = _child_token(client)
    attempt_id = _start(client, kid, child_id, paper.id).json()["id"]
    _answer(client, kid, attempt_id, 1, "B. 4", kind="choice")
    _answer(client, kid, attempt_id, 2, "210")

    # 2 号题模型也拿不准 → 进「待确认」，等家长看一眼
    shaky = FakeJudge({"items": [
        {"no": 2, "verdict": "incorrect", "confidence": 0.5, "error_type": "偶然失误",
         "reason": "看不出是进位丢了还是概念不清"},
    ]})
    monkeypatch.setattr("app.api.v1.attempts.get_provider", lambda: shaky)
    client.post(f"/api/v1/attempts/{attempt_id}/submit", headers=auth(kid))

    grade = client.post(f"/api/v1/attempts/{attempt_id}/answers/2/review",
                        headers=auth(token), json={"verdict": "correct", "note": "其实算对了"})
    assert grade.status_code == 200, grade.text
    assert grade.json()["verdict"] == "correct"

    state = db.execute(select(KnowledgeState).where(
        KnowledgeState.child_id == uuid.UUID(child_id),
        KnowledgeState.point == "两位数乘法")).scalars().first()
    assert state is not None and state.status == "learning"
    events = db.execute(select(KnowledgeEvent).where(
        KnowledgeEvent.child_id == uuid.UUID(child_id),
        KnowledgeEvent.point == "两位数乘法")).scalars().all()
    # 判不准那次只记证据、不动状态；家长确认后再推一格：轨迹两条都在，不覆盖
    assert len(events) >= 2
    assert events[-1].verdict == "correct"

    # 只有「判不准」才需要人工核对：同一题再点就报冲突
    assert client.post(f"/api/v1/attempts/{attempt_id}/answers/2/review",
                       headers=auth(token), json={"verdict": "correct"}).status_code == 409


# ---------------------------------------------------------------- 冷却
def test_formal_cooldown_and_force(client, db, judge):
    token, child_id = _setup(client)
    paper = _paper(db, child_id)
    kid = _child_token(client)
    attempt_id = _start(client, kid, child_id, paper.id).json()["id"]
    _answer(client, kid, attempt_id, 1, "B. 4", kind="choice")
    client.post(f"/api/v1/attempts/{attempt_id}/submit", headers=auth(kid))

    second = _start(client, kid, child_id, paper.id)
    assert second.status_code == 409
    assert "30 天" in second.json()["detail"]

    forced = _start(client, token, child_id, paper.id, force=True)
    assert forced.status_code == 400                     # 提前开必须写理由

    forced = _start(client, token, child_id, paper.id, force=True, force_reason="老师说要重测一次")
    assert forced.status_code == 201, forced.text
    row = db.get(AssessmentAttempt, uuid.UUID(forced.json()["id"]))
    assert row.force_reason == "老师说要重测一次"

    # 随堂练习不受冷却
    practice = _paper(db, child_id, subject="语文", target="practice")
    practice_attempt = _start(client, kid, child_id, practice.id)
    assert practice_attempt.status_code == 201, practice_attempt.text
    assert practice_attempt.json()["kind"] == "practice"

    # 冷却天数家长可改，改成 0 立刻生效
    put = client.put(f"/api/v1/children/{child_id}/assessment-settings",
                    headers=auth(token), json={"cooldown_days": 0})
    assert put.status_code == 200, put.text
    assert put.json()["cooldown_days"] == 0
    fresh = _paper(db, child_id, subject="数学")       # 换卷会把上一份收起来，重给一份 active
    third = _start(client, kid, child_id, fresh.id)
    assert third.status_code == 201, third.text


def test_cooldown_is_per_subject(client, db, judge):
    token, child_id = _setup(client)
    math = _paper(db, child_id, subject="数学")
    kid = _child_token(client)
    attempt_id = _start(client, kid, child_id, math.id).json()["id"]
    _answer(client, kid, attempt_id, 1, "B. 4", kind="choice")
    client.post(f"/api/v1/attempts/{attempt_id}/submit", headers=auth(kid))

    chinese = _paper(db, child_id, subject="语文")      # 别的科目不算冷却
    assert _start(client, kid, child_id, chinese.id).status_code == 201


def test_in_progress_does_not_block_new_round(client, db, judge):
    """做到一半退出（abandoned）不该算「已经摸过底」。"""
    token, child_id = _setup(client)
    paper = _paper(db, child_id)
    kid = _child_token(client)
    attempt_id = _start(client, kid, child_id, paper.id).json()["id"]
    _answer(client, kid, attempt_id, 1, "B. 4", kind="choice")
    assert client.post(f"/api/v1/attempts/{attempt_id}/abandon",
                       headers=auth(kid)).status_code == 204

    again = _start(client, kid, child_id, paper.id)
    assert again.status_code == 201, again.text
    assert again.json()["id"] != attempt_id
    # 旧的那一轮已经答过的题还留着（异常中断也存着）
    assert len(db.execute(select(AttemptAnswer)).scalars().all()) == 1


def test_submit_without_model_key_does_not_500(client, db, monkeypatch):
    """没配模型密钥时：客观题照样按规则判完；简答题留给家长核对，不能 500。

    真实场景：家长还没在后台填密钥，孩子做完一份纯选择/填空卷；
    以前 `get_provider()` 在规则判卷之前就抛 AIError，整份交卷直接 500。
    """
    from app.ai.base import AIError

    def _no_key():
        raise AIError("还没配置模型密钥")

    monkeypatch.setattr("app.api.v1.attempts.get_provider", _no_key)
    token, child_id = _setup(client)
    items = [{**ITEMS[0], "kind": "判断", "options": [], "key": "√", "point": "判断"},
             {**ITEMS[2], "no": 2}]
    paper = _paper(db, child_id, items=items)
    kid = _child_token(client)
    attempt_id = _start(client, kid, child_id, paper.id).json()["id"]
    _answer(client, kid, attempt_id, 1, "×", kind="choice")       # 判断规则判错
    _answer(client, kid, attempt_id, 2, "先算 24×3=72，再分给 8 人", kind="text")  # 要模型

    resp = client.post(f"/api/v1/attempts/{attempt_id}/submit", headers=auth(kid))
    assert resp.status_code == 200, resp.text
    report = client.get(f"/api/v1/attempts/{attempt_id}/report", headers=auth(token)).json()
    counts = report["report"]["counts"]
    assert counts["correct"] == 0
    assert counts["incorrect"] == 1
    assert counts["uncertain"] == 1
    assert len(report["report"]["pending_confirm"]) == 1


def test_submit_without_model_key_all_rules_still_graded(client, db, monkeypatch):
    """整卷都能被规则判掉时，压根不该因为缺密钥而留下一道待确认。"""
    from app.ai.base import AIError

    monkeypatch.setattr("app.api.v1.attempts.get_provider",
                        lambda: (_ for _ in ()).throw(AIError("还没配置模型密钥")))
    token, child_id = _setup(client)
    paper = _paper(db, child_id)
    kid = _child_token(client)
    attempt_id = _start(client, kid, child_id, paper.id).json()["id"]
    _answer(client, kid, attempt_id, 1, "B. 4", kind="choice")
    _answer(client, kid, attempt_id, 2, "208", kind="text")

    resp = client.post(f"/api/v1/attempts/{attempt_id}/submit", headers=auth(kid))
    assert resp.status_code == 200, resp.text
    report = client.get(f"/api/v1/attempts/{attempt_id}/report", headers=auth(token)).json()
    assert report["report"]["counts"]["uncertain"] == 0
    assert report["report"]["counts"]["correct"] == 2


# ---------------------------------------------------------------- 权限与边界
def test_child_cannot_touch_other_child(client, db, judge):
    token, child_a = _setup(client, name="小明")
    child_b = create_child(client, token, "小猫").json()["id"]
    paper_a = _paper(db, child_a)
    kid = _child_token(client, "小明")
    assert _start(client, kid, child_a, paper_a.id).status_code == 201
    # 小明想去拿小猫的卷子 / 报告
    assert client.get(f"/api/v1/children/{child_b}/assessment",
                      headers=auth(kid)).status_code == 403
    assert _start(client, kid, child_b, paper_a.id).status_code == 403


def test_inactive_paper_cannot_be_started(client, db):
    token, child_id = _setup(client)
    paper = _paper(db, child_id, active=False)
    kid = _child_token(client)
    resp = _start(client, kid, child_id, paper.id)
    assert resp.status_code == 409
    assert "还没让你做" in resp.json()["detail"]


def test_submit_empty_attempt_rejected(client, db):
    token, child_id = _setup(client)
    paper = _paper(db, child_id)
    kid = _child_token(client)
    attempt_id = _start(client, kid, child_id, paper.id).json()["id"]
    resp = client.post(f"/api/v1/attempts/{attempt_id}/submit", headers=auth(kid))
    assert resp.status_code == 400


def test_answer_after_submit_rejected(client, db, judge):
    token, child_id = _setup(client)
    paper = _paper(db, child_id)
    kid = _child_token(client)
    attempt_id = _start(client, kid, child_id, paper.id).json()["id"]
    _answer(client, kid, attempt_id, 1, "B. 4", kind="choice")
    client.post(f"/api/v1/attempts/{attempt_id}/submit", headers=auth(kid))
    assert _answer(client, kid, attempt_id, 1, "C. 6", kind="choice").status_code == 409


def test_parent_can_open_round_for_child(client, db):
    """孩子不愿意点，家长代开一轮也行（比如当面一起做）。"""
    token, child_id = _setup(client)
    paper = _paper(db, child_id)
    resp = _start(client, token, child_id, paper.id)
    assert resp.status_code == 201, resp.text
    kid = _child_token(client)
    resumed = client.get(f"/api/v1/attempts/{resp.json()['id']}", headers=auth(kid))
    assert resumed.status_code == 200
