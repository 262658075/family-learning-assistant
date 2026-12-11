"""W4 独立验收：试卷答案五相位准入 + 输出侧兜底。"""
import uuid

from sqlalchemy import select

from app.ai.base import ChatResult
from app.models.assessment import Assessment
from app.models.child import ChildProfile
from app.models.conversation import Message
from app.models.exam import AssessmentAttempt
from app.models.teaching import ConversationTeachingState
from app.services.assessment_access import asks_about_item, item_no_in
from tests.conftest import auth, create_child, register


class ScriptedProvider:
    def __init__(self, content):
        self.content = content
        self.calls = []

    async def chat(self, messages, **kwargs):
        self.calls.append(messages)
        return ChatResult(content=self.content, model="fake-model")


def _setup(client, db):
    token = register(client, email="w4@example.com", family_name="W4 Family")
    child_resp = create_child(client, token, name="小卷")
    assert child_resp.status_code == 201, child_resp.text
    child_id = uuid.UUID(child_resp.json()["id"])
    child = db.get(ChildProfile, child_id)
    headers = auth(token)
    conv = client.post(f"/api/v1/children/{child_id}/conversations",
                       headers=headers, json={})
    assert conv.status_code == 201, conv.text
    return child, headers, conv.json()["id"]


def _paper(db, child, *, attempt_status=None):
    items = [
        {"no": 1, "level": "基础", "kind": "选择", "type": "选择", "stem": "第一题题干", "options": ["A. 甲", "B. 乙"],
         "key": "A", "answer": "A", "hint": "看第一句"},
        {"no": 5, "level": "基础", "kind": "选择", "type": "选择", "stem": "第五题题干", "options": ["A. 甲", "B. 乙"],
         "key": "B", "answer": "B", "hint": "第五题的提示"},
        {"no": 6, "level": "基础", "kind": "选择", "type": "选择", "stem": "第六题题干", "options": ["A. 甲", "C. 丙"],
         "key": "C", "answer": "C", "hint": "第六题的提示"},
        {"no": 7, "level": "基础", "kind": "填空", "type": "填空", "stem": "第七题题干", "key": "D7", "answer": "D7",
         "hint": "第七题的提示"},
    ]
    paper = Assessment(
        family_id=child.family_id, child_id=child.id,
        subject="语文", title="语文摸底卷", grade_snapshot="小学四年级",
        stage="primary_high", item_count=len(items), items=items,
        content_md="", status="active",
    )
    db.add(paper)
    db.flush()
    if attempt_status is not None:
        db.add(AssessmentAttempt(
            family_id=child.family_id, child_id=child.id,
            assessment_id=paper.id, status=attempt_status,
            item_count=len(items), answered_count=1,
        ))
    db.commit()
    return paper


def _say(client, headers, conv_id, text, monkeypatch, content):
    import app.api.v1.chat as chat
    provider = ScriptedProvider(content)
    monkeypatch.setattr(chat, "get_provider", lambda: provider)
    resp = client.post(f"/api/v1/conversations/{conv_id}/messages",
                       headers=headers, json={"content": text})
    return resp, provider


def test_not_started_has_no_answer_data_and_blocks_output(client, db, monkeypatch):
    child, headers, conv_id = _setup(client, db)
    _paper(db, child, attempt_status=None)
    resp, provider = _say(client, headers, conv_id, "第五题怎么做？", monkeypatch,
                          "第五题答案是 B。")
    assert resp.status_code == 200, resp.text
    assert "<答案数据" not in provider.calls[0][0].content
    assert "第五题答案是 B" not in provider.calls[0][0].content
    assert resp.json()["assistant_message"]["content"] == "先自己走一遍，交完卷我们再一起看。"


def test_answering_phase_has_zero_answers_and_only_encourages(client, db, monkeypatch):
    child, headers, conv_id = _setup(client, db)
    _paper(db, child, attempt_status="in_progress")
    resp, provider = _say(client, headers, conv_id, "第一题选什么？", monkeypatch,
                          "第一题选 A。")
    assert resp.status_code == 200, resp.text
    system = provider.calls[0][0].content
    assert "只许鼓励" in system
    assert "<答案数据" not in system
    assert "A" in resp.json()["assistant_message"]["content"] or \
        resp.json()["assistant_message"]["content"].startswith(("慢慢来", "做到一半", "快写完了", "卡住"))


def test_submitted_without_item_asks_which_question(client, db, monkeypatch):
    child, headers, conv_id = _setup(client, db)
    _paper(db, child, attempt_status="submitted")
    resp, provider = _say(client, headers, conv_id, "这道题为什么错？", monkeypatch,
                          "第六题答案选 C。")
    assert resp.status_code == 200, resp.text
    system = provider.calls[0][0].content
    assert "先问一句「你说的是第几题？」" in system
    assert "<答案数据" not in system
    assert resp.json()["assistant_message"]["content"] == "你说的是第几题呀？我们先只看你问的那一道。"


def test_submitted_current_item_only_injects_that_answer(client, db, monkeypatch):
    child, headers, conv_id = _setup(client, db)
    _paper(db, child, attempt_status="submitted")
    resp, provider = _say(client, headers, conv_id, "第六题为什么错？", monkeypatch,
                          "第六题答案选 C，因为题干说丙。")
    assert resp.status_code == 200, resp.text
    system = provider.calls[0][0].content
    assert "当前只允许第 6 题" in system
    assert "6. C" in system
    assert "5. B" not in system
    assert "7. D7" not in system
    assert "第六题答案选 C" in resp.json()["assistant_message"]["content"]


def test_submitted_output_side_blocks_other_item_answer(client, db, monkeypatch):
    child, headers, conv_id = _setup(client, db)
    _paper(db, child, attempt_status="submitted")
    resp, provider = _say(client, headers, conv_id, "第六题为什么错？", monkeypatch,
                          "第六题选 C。顺便说下第五题选 B。")
    assert resp.status_code == 200, resp.text
    assert resp.json()["assistant_message"]["content"] == "我们只看你说的第 6 题；其他题先留着慢慢复盘。"


def test_abandoned_phase_has_no_answers(client, db, monkeypatch):
    child, headers, conv_id = _setup(client, db)
    _paper(db, child, attempt_status="abandoned")
    resp, provider = _say(client, headers, conv_id, "第一题选什么？", monkeypatch,
                          "第一题选 A。")
    assert resp.status_code == 200, resp.text
    system = provider.calls[0][0].content
    assert "别再让他做" in system
    assert "<答案数据" not in system
    assert resp.json()["assistant_message"]["content"] == "先自己走一遍，交完卷我们再一起看。"


def test_review_history_filters_other_item_answers(client, db, monkeypatch):
    child, headers, conv_id = _setup(client, db)
    _paper(db, child, attempt_status="submitted")
    db.add(Message(
        conversation_id=uuid.UUID(conv_id), family_id=child.family_id,
        child_id=child.id, seq=1, role="assistant", content="第五题选 B。"))
    db.commit()

    resp, provider = _say(client, headers, conv_id, "第六题为什么错？", monkeypatch,
                          "第六题答案选 C，因为题干说丙。")
    assert resp.status_code == 200, resp.text
    sent = "\n".join(m.content for m in provider.calls[0])
    assert "第五题选 B" not in sent
    assert "第六题为什么错" in sent


def test_bare_question_number_is_understood_after_prompt(client, db, monkeypatch):
    """孩子被追问后只回「第十」/「10」也要认；不能再重复问同一句。"""
    child, headers, conv_id = _setup(client, db)
    _paper(db, child, attempt_status="submitted")

    first, _ = _say(client, headers, conv_id, "这道题为什么错？", monkeypatch,
                    "第六题答案选 C。")
    assert first.json()["assistant_message"]["content"].startswith("你说的是第几题")

    second, provider = _say(client, headers, conv_id, "6", monkeypatch,
                            "第六题答案选 C，因为题干说丙。")
    assert second.status_code == 200, second.text
    system = provider.calls[0][0].content
    assert "当前只允许第 6 题" in system
    assert "6. C" in system
    assert "5. B" not in system
    assert "第七题" not in second.json()["assistant_message"]["content"]


def test_question_number_parser_accepts_only_standalone_numbers():
    assert item_no_in("第十") == 10
    assert item_no_in("10") == 10
    assert item_no_in("第10题") == 10
    assert item_no_in("9") == 9
    assert asks_about_item("第十")
    assert asks_about_item("10")
    # 非题号语境不能误判：孩子说答案/分数时不能当题号
    assert item_no_in("我选10") is None
    assert item_no_in("10分") is None
    assert not asks_about_item("我选10")
    assert not asks_about_item("10分")


def test_review_number_advances_prompt_without_mutating_teaching_state(client, db, monkeypatch):
    """题号解析只推进本轮复习上下文；不把教学状态机顺手改成别的迁移。"""
    child, headers, conv_id = _setup(client, db)
    _paper(db, child, attempt_status="submitted")
    _say(client, headers, conv_id, "这道题为什么错？", monkeypatch, "第六题答案选 C。")
    row = db.execute(
        select(ConversationTeachingState).where(
            ConversationTeachingState.conversation_id == uuid.UUID(conv_id))
    ).scalars().first()
    assert row is not None
    before_state, before_version = row.state, row.version

    _say(client, headers, conv_id, "6", monkeypatch, "第六题答案选 C，因为题干说丙。")
    db.expire_all()
    after = db.execute(
        select(ConversationTeachingState).where(
            ConversationTeachingState.conversation_id == uuid.UUID(conv_id))
    ).scalars().first()
    assert after.state == before_state
    assert after.version == before_version


def test_parent_review_entry_is_parent_only(client, db):
    token = register(client, email="w4p@example.com", family_name="W4 Parent")
    child_resp = create_child(client, token, name="小权")
    assert child_resp.status_code == 201, child_resp.text
    child = db.get(ChildProfile, uuid.UUID(child_resp.json()["id"]))
    paper = _paper(db, child, attempt_status="graded")
    kid = client.post("/api/v1/auth/login",
                      json={"email": "小权@kid.local", "password": "123456"})
    assert kid.status_code == 200, kid.text
    kid_headers = auth(kid.json()["access_token"])
    assert client.get(f"/api/v1/assessments/{paper.id}", headers=kid_headers).status_code == 403
    assert client.get(f"/api/v1/assessments/{paper.id}", headers=auth(token)).status_code == 200
