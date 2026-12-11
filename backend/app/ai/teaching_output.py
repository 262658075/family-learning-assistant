"""W3 引导输出的后置校验（v2 结构化输出）。

Prompt 只能要求模型「只走一步」，真正保证它停下来的在这里：
- 只接受严格 JSON（`say/ask/step_kind/values_used/final_answer_included/done`）；
- `final_answer_included` 是不可信字段，必须自己扫 `say/ask` 和 `values_used`；
- 不按「数字」判，按「这个数字在句子里是什么角色」判：中间步骤放行，最终结论拦截；
- 解析不确定就 fail closed，返回 `retryable`，绝不把可能含答案的原文发给孩子。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from fractions import Fraction

from app.ai.teaching_intent import normalise_answer, normalise_text

_STEP_KINDS = {"hint", "question", "check"}
_FINAL_MARKERS = re.compile(
    r"(答案|结果|所以|因此|一共|总共|最终|就是|等于|=)")
_INTERMEDIATE_MARKERS = re.compile(
    r"(先算|先|第一步|这一步|现在|得到|算出|暂时|接下来|再|然后|还剩|还差)")
# 「得到」必须先于「得」匹配；「得」只在后面跟数字/空白时才算结论标记
_DE_MARKER = re.compile(r"得(?![到着意])")
_CN_NUM_SEQ = re.compile("[零一二两三四五六七八九十百千万]{2,}")


class GuidedOutputError(ValueError):
    """结构化输出不合法。`reason` 直接用于 trace / 日志。"""


@dataclass(frozen=True)
class GuidedCheck:
    ok: bool
    rendered: str = ""
    reason: str = ""
    confirmed_by_child: bool = False
    payload: dict | None = None


def _cn_number(token: str) -> int | None:
    """小号中文数字解析；只处理 0~9999。"""
    digit = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
             "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    unit = {"十": 10, "百": 100, "千": 1000, "万": 10000}
    if all(ch in digit for ch in token):
        if len(token) == 1:
            return digit[token]
        value = 0
        for ch in token:
            value = value * 10 + digit[ch]
        return value
    total = section = number = 0
    for ch in token:
        if ch in digit:
            number = digit[ch]
        elif ch in unit:
            u = unit[ch]
            if u == 10000:
                section = (section + number) * u
                total += section
                section = 0
            else:
                section += (number or 1) * u
            number = 0
        else:
            return None
    return total + section + number


def _scan_text(text: str) -> str:
    """扫描用规范化：中文数字只转两位以上的序列，避免把「第一步」改成「第1步」。"""
    text = normalise_text(text)
    def repl(m: re.Match) -> str:
        value = _cn_number(m.group(0))
        return str(value) if value is not None else m.group(0)
    return _CN_NUM_SEQ.sub(repl, text)


def _strip_punct(text: str) -> str:
    return re.sub(r"[\s。！？；，,;!?.、]+", "", _scan_text(text))


def _contains_number(text: str, target: str) -> bool:
    body = _scan_text(text)
    target = _scan_text(target)
    if not target:
        return False
    if re.fullmatch(r"\d+(?:/\d+)?", target):
        if "/" in target:
            return target in body
        # 句末的「。」「.」不是数字的一部分；只排除后面还跟着数字的情况
        return re.search(rf"(?<![\d.]){re.escape(target)}(?!\d)", body) is not None
    return target in body


def _clauses(text: str) -> list[str]:
    return [c.strip() for c in re.split(r"[。！？；，,;!?.]", text) if c.strip()]


def _has_marker(clause: str, marker_re: re.Pattern) -> bool:
    return marker_re.search(clause) is not None


def _is_equation_with_value(clause: str) -> tuple[bool, str | None]:
    """返回 (是否等式, 右值)；`50+5=?` 右值 None。"""
    clause = _scan_text(clause)
    m = re.search(
        r"(?<!\d)(\d+(?:\.\d+)?)\s*[+\-*/]\s*(\d+(?:\.\d+)?)\s*=\s*([0-9.]+|\?|？)?",
        clause)
    if not m:
        return False, None
    return True, (m.group(3) or "").strip() or None


def _normalise_value(value) -> str:
    if isinstance(value, (int, float)):
        value = str(value)
    return normalise_answer(str(value))


def _values_contain_final(values: list, final_answer: str | None) -> bool:
    if not final_answer:
        return False
    target = normalise_answer(final_answer)
    return any(_normalise_value(v) == target for v in values)


def _confirmation_only(say: str, final_answer: str) -> bool:
    """确认句只能是「对，就是 55」这类，不能夹带步骤/等式。"""
    body = _strip_punct(say)
    if any(op in body for op in ("+", "-", "*", "/", "=")):
        return False
    if not _contains_number(say, final_answer):
        return False
    # 去掉确认词和最终答案，剩下的只能是标点/语气词
    cleaned = body
    for word in ("答对了", "对了", "没错", "是的", "就是", "正确", "对", "好"):
        cleaned = cleaned.replace(word, "")
    cleaned = cleaned.replace(normalise_answer(final_answer), "")
    return cleaned in ("", "啊", "呀", "哦", "啦", "呢")


def parse_guided_payload(raw: str) -> dict:
    """去掉代码围栏，再严格解析 JSON 对象。"""
    body = (raw or "").strip()
    if body.startswith("```"):
        body = re.sub(r"^```(?:json)?\s*", "", body, flags=re.I)
        body = re.sub(r"\s*```$", "", body)
    try:
        payload = json.loads(body)
    except (TypeError, ValueError) as exc:
        raise GuidedOutputError("output_not_json") from exc
    if not isinstance(payload, dict):
        raise GuidedOutputError("output_not_object")
    return payload


def validate_guided_payload(
    raw_or_payload: str | dict,
    *,
    final_answer: str | None,
    child_answer: str | None = None,
    require_json: bool = True,
) -> GuidedCheck:
    """校验一轮引导输出；通过时返回可直接发送/朗读的 `rendered`。"""
    try:
        payload = (parse_guided_payload(raw_or_payload)
                   if isinstance(raw_or_payload, str) else raw_or_payload)
    except GuidedOutputError as exc:
        return GuidedCheck(False, reason=str(exc))
    if not isinstance(payload, dict):
        return GuidedCheck(False, reason="output_not_object")

    say = payload.get("say")
    ask = payload.get("ask")
    step_kind = payload.get("step_kind")
    values = payload.get("values_used")
    flag = payload.get("final_answer_included")
    done = payload.get("done")

    if not isinstance(say, str) or not isinstance(ask, str):
        return GuidedCheck(False, reason="say_ask_not_string")
    if step_kind not in _STEP_KINDS:
        return GuidedCheck(False, reason="bad_step_kind")
    if not isinstance(values, list):
        return GuidedCheck(False, reason="values_used_not_list")
    if not isinstance(flag, bool) or flag is not False:
        return GuidedCheck(False, reason="final_answer_included_must_be_false")
    if not isinstance(done, bool):
        return GuidedCheck(False, reason="done_not_bool")
    if not say.strip() and not ask.strip():
        return GuidedCheck(False, reason="empty_output")
    if done and ask.strip():
        return GuidedCheck(False, reason="done_with_new_question")
    if ask.count("?") + ask.count("？") > 1:
        return GuidedCheck(False, reason="ask_has_multiple_questions")
    if _values_contain_final(values, final_answer):
        return GuidedCheck(False, reason="final_answer_in_values_used")

    rendered = say.strip()
    if ask.strip():
        rendered = f"{rendered}\n\n{ask.strip()}" if rendered else ask.strip()

    target = normalise_answer(final_answer) if final_answer else ""
    child_exact = bool(target and child_answer
                       and normalise_answer(child_answer) == target)

    # 收束确认例外：只有孩子已经精确说出最终答案，且 done=true、ask 为空
    if target and child_exact and done and not ask.strip() and _confirmation_only(say, target):
        return GuidedCheck(True, rendered=rendered, reason="confirmed_by_child",
                           confirmed_by_child=True, payload=payload)

    # `ask` 里出现最终答案，无论是不是问句，都已经泄露
    if target and _contains_number(ask, target):
        return GuidedCheck(False, reason="final_answer_in_ask")

    if target:
        # 裸答案
        if _strip_punct(say) in (target, _strip_punct(target)):
            return GuidedCheck(False, reason="bare_final_answer")
        if not say.strip():
            return GuidedCheck(False, reason="empty_say")

        for clause in _clauses(say):
            eq, rhs = _is_equation_with_value(clause)
            if eq and rhs and _contains_number(rhs, target):
                return GuidedCheck(False, reason="equation_rhs_is_final")
            if eq and not rhs:
                # 50+5=?：只给下一步，没有把 55 说出来
                continue
            if eq and rhs and not _contains_number(rhs, target):
                # 10×5=50：等式右值是中间步骤，不是最终答案
                continue
            has_intermediate = _has_marker(clause, _INTERMEDIATE_MARKERS)
            has_final = _has_marker(clause, _FINAL_MARKERS) or _DE_MARKER.search(clause)
            if has_final:
                if has_intermediate:
                    # 「这一步的结果是50」允许；但里面若出现最终答案仍拦
                    if _contains_number(clause, target):
                        return GuidedCheck(False, reason="final_marker_with_final")
                    continue
                # 「结果是50」这种没有步骤限定的结论，按歧义 fail closed
                if re.search(r"\d", _scan_text(clause)):
                    return GuidedCheck(False, reason="ambiguous_result_clause")
            if _contains_number(clause, target) and not has_intermediate:
                return GuidedCheck(False, reason="final_answer_in_plain_clause")
        return GuidedCheck(True, rendered=rendered, reason="ok", payload=payload)

    # 不知道最终答案（应用题等）：无法核对，`done=true` 一律 fail closed
    if done:
        return GuidedCheck(False, reason="done_without_known_answer")
    if _strip_punct(say).isdigit():
        return GuidedCheck(False, reason="bare_number_without_target")
    for clause in _clauses(say):
        eq, rhs = _is_equation_with_value(clause)
        if eq and not rhs:
            continue
        if eq and rhs and not _has_marker(clause, _INTERMEDIATE_MARKERS):
            return GuidedCheck(False, reason="equation_without_intermediate_marker")
        if "?" in clause or "？" in clause:
            continue
        if re.search(r"\d", _scan_text(clause)) \
                and not re.search(r"(先算|先|第一步|这一步|现在|得到|算出|暂时|接下来|再|然后)", clause):
            # 「还剩3个」本身就是结论；没有最终答案可核对时不能放行
            return GuidedCheck(False, reason="number_without_known_target")
    return GuidedCheck(True, rendered=rendered, reason="ok_no_target", payload=payload)


def safe_fallback_question(last_question: str | None = None) -> str:
    """校验两次都失败时发这句；不带任何数字，物理上不可能泄露答案。"""
    return "先说说你想到哪一步啦？"
