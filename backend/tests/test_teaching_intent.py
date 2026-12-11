"""教学意图门（W1/P1/P2/P4）的纯函数单测。"""
from app.ai.teaching_intent import resolve_teaching_intent, normalise_answer


def _r(text, state=None, **kwargs):
    return resolve_teaching_intent(text, state, **kwargs)


def test_basic_arithmetic_direct():
    for text in ("3+4", "9-8", "20+30", "23+45", "45-23", "9×9", "56÷7"):
        d = _r(text)
        assert d.mode == "direct", text
        assert d.domain == "math_problem"
        assert d.is_math


def test_carry_borrow_and_complex_guided():
    for text in ("9+8", "17-8", "8+72", "8+97", "25-17", "100-40", "11×5", "26×8"):
        d = _r(text)
        assert d.mode == "guided", text
        assert d.domain == "math_problem"


def test_open2_explicit_direct_only():
    d = _r("直接告诉我26×8的答案")
    assert d.mode == "direct"
    assert d.explicit_direct
    assert d.final_answer == "208"

    # 普通「得多少」不是直答出口
    d = _r("26×8得多少")
    assert d.mode == "guided"


def test_explicit_teaching_overrides_basic():
    d = _r("教我3+4")
    assert d.mode == "guided"
    assert d.reason == "explicit_teaching_request"


def test_p4_problem_id_preserves_written_order():
    a = _r("8+97")
    b = _r("97+8")
    assert a.problem_id == "expr:8+97"
    assert b.problem_id == "expr:97+8"
    assert a.problem_id != b.problem_id
    assert a.concept == b.concept == "addition"


def test_statement_and_unclear_unknown():
    d = _r("2+2=4")
    assert d.domain == "unknown" and d.mode == "none"
    d = _r("11x5")
    assert d.domain == "unknown" and d.mode == "none"
    d = _r("这题怎么做")
    assert d.domain == "unknown" and d.mode == "none"


def test_word_problem_guided_with_stem_hash():
    d = _r("小明有5个苹果，吃了2个，还剩几个？")
    assert d.mode == "guided"
    assert d.domain == "math_problem"
    assert d.problem_id.startswith("word:")
    # 同样的题干（标点/空格不同）应落到同一个 ID
    assert d.problem_id == _r("小明有5个苹果 吃了2个 还剩几个").problem_id


def test_non_math_and_math_meta():
    assert _r("今天作业好多").domain == "non_math"
    assert _r("今天作业好多").mode == "none"
    assert _r("为什么除法要倒过来乘").domain == "math_meta"
    assert _r("为什么除法要倒过来乘").mode == "none"


def test_role_hold_stop_switch():
    state = {"state": "awaiting_answer", "topic": "11×5", "problem_id": "expr:11*5"}
    assert _r("等一下", state).role == "hold"
    assert _r("不做了", state).role == "stop"
    assert _r("换个题", state).role == "switch"


def test_answer_inherits_state():
    state = {"state": "awaiting_answer", "topic": "11×5",
             "problem_id": "expr:11*5", "concept": "multiplication"}
    d = _r("55", state)
    assert d.role == "answer"
    assert d.mode == "guided"
    assert d.problem_id == "expr:11*5"
    assert d.domain == "math_problem"

    d = _r("不知道", state)
    assert d.role == "answer"
    assert d.mode == "guided"


def test_new_problem_does_not_silently_inherit():
    state = {"state": "awaiting_answer", "topic": "11×5",
             "problem_id": "expr:11*5"}
    d = _r("26×8", state)
    assert d.role == "new_problem"
    assert d.problem_id == "expr:26*8"
    assert d.problem_id != state["problem_id"]


def test_explicit_direct_while_awaiting_exits():
    state = {"state": "awaiting_answer", "topic": "26×8", "problem_id": "expr:26*8"}
    d = _r("别问了，直接说", state)
    assert d.mode == "direct"
    assert d.role == "stop"


def test_assessment_item_id_preferred():
    d = _r("3+4", assessment_id="abc", assessment_item_no=2)
    assert d.problem_id == "item:abc:2"


def test_answer_normalisation():
    assert normalise_answer("五十五") == "55"
    assert normalise_answer("５５") == "55"
    assert normalise_answer("五十 五") == "55"
