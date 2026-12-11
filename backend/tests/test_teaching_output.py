"""W3 v2 后置校验矩阵（SPEC 4.1.4）。"""
import json

from app.ai.teaching_output import validate_guided_payload


def payload(say, ask="", step_kind="hint", values=None, flag=False, done=False):
    return json.dumps({
        "say": say, "ask": ask, "step_kind": step_kind,
        "values_used": values or [], "final_answer_included": flag, "done": done,
    }, ensure_ascii=False)


def check(say, final="55", **kwargs):
    return validate_guided_payload(payload(say, **kwargs), final_answer=final)


def test_intermediate_step_allowed():
    r = check("先算10个5，得到50，再想想还剩几个5。")
    assert r.ok, r.reason
    assert "50" in r.rendered


def test_final_answer_in_final_clause_blocked():
    r = check("先算10个5，得到50，再加5，所以答案是55。")
    assert not r.ok


def test_equation_with_final_blocked():
    r = check("50+5=55")
    assert not r.ok


def test_equation_with_question_allowed():
    r = check("50+5=?")
    assert r.ok, r.reason


def test_intermediate_equation_allowed():
    r = check("10×5=50")
    assert r.ok, r.reason


def test_chinese_numerals_blocked():
    assert not check("五十五").ok
    assert not check("答案是五十五").ok


def test_bare_final_blocked():
    assert not check("55").ok


def test_final_answer_in_sentence_blocked():
    assert not check("55 是 50 加 5").ok


def test_step_qualified_result_allowed():
    assert check("这一步的结果是50").ok


def test_unqualified_result_is_ambiguous_and_blocked():
    assert not check("结果是50").ok


def test_same_value_midstep_fail_closed():
    # 2×2 的最终答案就是 4，模型给 2+2=4 不能按数字放过
    assert not check("2+2=4", final="4").ok


def test_invalid_json_rejected():
    r = validate_guided_payload("not json", final_answer="55")
    assert not r.ok and r.reason == "output_not_json"


def test_untrusted_flag_not_enough():
    assert not check("答案是55", flag=False).ok


def test_two_questions_rejected():
    r = check("先想想。", ask="还剩几个5？要不要再算一次？")
    assert not r.ok and r.reason == "ask_has_multiple_questions"


def test_done_with_question_rejected():
    r = check("先算10个5。", ask="还剩几个5？", done=True)
    assert not r.ok and r.reason == "done_with_new_question"


def test_final_answer_in_values_rejected():
    r = check("先算10个5，得到50。", values=[50, 55])
    assert not r.ok and r.reason == "final_answer_in_values_used"


def test_final_answer_in_ask_rejected():
    r = check("先算10个5。", ask="你觉得是55吗？")
    assert not r.ok


def test_confirmation_exception_allowed():
    r = validate_guided_payload(
        payload("对，就是 55", done=True), final_answer="55",
        child_answer="五十五")
    assert r.ok, r.reason
    assert r.confirmed_by_child


def test_confirmation_must_not_add_steps():
    r = validate_guided_payload(
        payload("对，55=50+5。", done=True), final_answer="55",
        child_answer="55")
    assert not r.ok


def test_confirmation_requires_exact_child_answer():
    r = validate_guided_payload(
        payload("对，就是 55", done=True), final_answer="55",
        child_answer="50")
    assert not r.ok


def test_empty_output_rejected():
    assert not check("").ok


def test_unknown_final_answer_fails_closed_on_conclusion():
    r = payload("小明还剩3个苹果。", done=True)
    assert not validate_guided_payload(r, final_answer=None).ok
