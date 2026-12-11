"""教学意图门（W1 / P1 / P2 / P4）。

这个模块只做一件事：把孩子这一句话，结合会话里的教学状态，判成
`none / direct / guided` 以及题目身份。它不拼提示词、不调模型、不写库。

冻结口径见 `docs/SPEC-2026-12-10-teaching-gate.md` 第 2 节。几条容易写错的：

- **先判话语角色，再判领域，最后判题目复杂度**。顺序反了，`55` 这种回答会被
  当成一道新题，`不做了` 会被当成一道减法题。
- **明确说「直接告诉我答案」才走直答出口**；普通的「得多少 / 是多少 / 等于多少」
  不算，仍按题目复杂度走。
- **基础口算的边界按进位/退位算，不按数字长度算**：`3+4` direct、`9+8` guided、
  `20+30` direct、`100-40` guided。
- **题目身份保留书写顺序**：`8+97` 和 `97+8` 是两个 problem_id，但同属进位加法。
- 解析不确定时给 `unknown`，绝不默认成 `direct`（W2-4 fail closed）。
"""
from __future__ import annotations

import ast
import hashlib
import re
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import Literal

Mode = Literal["none", "direct", "guided"]
Domain = Literal["math_problem", "math_meta", "non_math", "unknown"]
Role = Literal["answer", "hold", "stop", "switch", "new_problem", "unclassified"]


@dataclass(frozen=True)
class TeachingDecision:
    """一次教学判断的完整结果。字段名按 SPEC 第 2.3 节固定。"""

    mode: Mode
    domain: Domain
    reason: str
    topic: str | None
    problem_id: str | None
    role: Role
    source: str
    is_math: bool = False
    concept: str | None = None
    expression: str | None = None
    final_answer: str | None = None
    explicit_direct: bool = False


# ---------------------------------------------------------------- 基础规范化

_FULLWIDTH = str.maketrans({
    "０": "0", "１": "1", "２": "2", "３": "3", "４": "4",
    "５": "5", "６": "6", "７": "7", "８": "8", "９": "9",
    "＋": "+", "－": "-", "＊": "*", "／": "/", "＝": "=",
    "（": "(", "）": ")", "，": ",", "。": ".", "？": "?",
    "！": "!", "；": ";", "：": ":",
})
_MULTIPLY = str.maketrans({"×": "*", "·": "*", "÷": "/", "　": " "})

_CN_DIGIT = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
             "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNIT = {"十": 10, "百": 100, "千": 1000, "万": 10000}
_CN_NUM_RE = re.compile("[零一二两三四五六七八九十百千万]+")


def normalise_text(text: str) -> str:
    """全角转半角、运算符统一；不改中文数字。"""
    return (text or "").translate(_FULLWIDTH).translate(_MULTIPLY).strip()


def _cn_number(token: str) -> int | None:
    """把 0~9999 的常见中文数字读成 int；读不出就 None。"""
    if not token:
        return None
    if all(ch in _CN_DIGIT for ch in token):
        # 「五五」不是正常写法；只接受单字或「一五」这种逐位读法
        if len(token) == 1:
            return _CN_DIGIT[token]
        value = 0
        for ch in token:
            value = value * 10 + _CN_DIGIT[ch]
        return value

    total = 0
    section = 0
    number = 0
    for ch in token:
        if ch in _CN_DIGIT:
            number = _CN_DIGIT[ch]
        elif ch in _CN_UNIT:
            unit = _CN_UNIT[ch]
            if unit == 10000:
                section = (section + number) * unit
                total += section
                section = 0
            else:
                if number == 0:
                    number = 1
                section += number * unit
            number = 0
        else:
            return None
    return total + section + number


def convert_chinese_numbers(text: str) -> str:
    """把中文数字换成阿拉伯数字；只用于数学语境，避免把「一个人」改成「1个人」。"""
    def repl(match: re.Match) -> str:
        value = _cn_number(match.group(0))
        return str(value) if value is not None else match.group(0)

    return _CN_NUM_RE.sub(repl, text)


def normalise_answer(value: str | None) -> str:
    """答案比较用：全角/中文数字/空格/常见单位都归一到同一串。"""
    text = normalise_text(value or "")
    # 先去掉空白再读中文数字：否则「五十 五」会被读成 50+5=505
    text = re.sub(r"\s+", "", text)
    text = convert_chinese_numbers(text)
    text = text.replace("，", ",").replace("。", ".")
    return text.strip()


# ---------------------------------------------------------------- 表达式解析

_MATH_CHARS = set("0123456789.+-*/()")
_OP_CHARS = set("+-*/")


def _looks_math(text: str) -> bool:
    """有没有「像数学」的迹象；只用于区分 unknown 与 non_math。"""
    if any(op in text for op in ("+", "-", "*", "/", "=")):
        return True
    return bool(re.search(r"(算|题|数学|加|减|乘|除|等于|得多少|是多少|多少|几)", text))


def _to_math_text(text: str) -> str:
    """数学语境下才做中文数字和「加/减/乘/除以」的替换。"""
    text = normalise_text(text)
    if _looks_math(text):
        text = convert_chinese_numbers(text)
        text = re.sub(r"(?<=[\d)])\s*加\s*(?=[\d(])", "+", text)
        text = re.sub(r"(?<=[\d)])\s*减\s*(?=[\d(])", "-", text)
        text = re.sub(r"(?<=[\d)])\s*乘(?:以)?\s*(?=[\d(])", "*", text)
        text = re.sub(r"(?<=[\d)])\s*除以\s*(?=[\d(])", "/", text)
    return text


def _segments(text: str) -> list[str]:
    """从一句话里捞出只含数字/运算符/括号的片段。"""
    out: list[str] = []
    current: list[str] = []
    for ch in text:
        if ch in _MATH_CHARS:
            current.append(ch)
        else:
            if current:
                out.append("".join(current))
                current = []
    if current:
        out.append("".join(current))
    return out


def _valid_expression(expr: str) -> bool:
    if not expr or not any(op in expr for op in _OP_CHARS):
        return False
    if not re.search(r"\d", expr):
        return False
    # 至少两个操作数，避免把「-5」当成一道减法
    if len(re.findall(r"\d+(?:\.\d+)?", expr)) < 2:
        return False
    # 运算符不能出现在开头/结尾（负号除外，但小学题不按一元负号走）
    if expr[0] in "+*/" or expr[-1] in "+-*/":
        return False
    if re.search(r"[+\-*/]{2,}", expr):
        return False
    return True


def _extract_expression(text: str) -> str | None:
    """返回第一个像算式的片段；`11x5` 里的 x 不算乘号，所以返回 None。"""
    for segment in _segments(_to_math_text(text)):
        segment = segment.strip()
        if _valid_expression(segment):
            return segment
    return None


def _safe_eval(expr: str) -> Fraction | None:
    """只用 ast 的四则运算求值，绝不 eval。"""
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        return None

    def walk(node: ast.AST) -> Fraction:
        if isinstance(node, ast.Expression):
            return walk(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return Fraction(str(node.value))
        if isinstance(node, ast.BinOp):
            left = walk(node.left)
            right = walk(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                return left / right
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -walk(node.operand)
        raise ValueError("不是四则运算")

    try:
        return walk(tree)
    except (ValueError, ZeroDivisionError, TypeError):
        return None


def _fraction_text(value: Fraction | None) -> str | None:
    if value is None:
        return None
    if value.denominator == 1:
        return str(value.numerator)
    # 小学题一般不会出现循环小数；保留精确分数，后置校验再按小数/分数两种形态比
    return f"{value.numerator}/{value.denominator}"


def _int_operands(expr: str) -> tuple[int, ...] | None:
    """只有「整数 + 单个运算符、无括号」才返回操作数。"""
    if "(" in expr or ")" in expr:
        return None
    if any(ch == "." for ch in expr):
        return None
    parts = re.split(r"([+\-*/])", expr)
    if len(parts) != 3 or parts[1] not in _OP_CHARS:
        return None
    try:
        return int(parts[0]), int(parts[2])
    except ValueError:
        return None


def _digit_sum_carry(a: int, b: int) -> bool:
    """竖式加法：任意一位相加 >=10 就是进位。"""
    while a > 0 or b > 0:
        if a % 10 + b % 10 >= 10:
            return True
        a //= 10
        b //= 10
    return False


def _digit_borrow(a: int, b: int) -> bool:
    """竖式减法（要求 a>=b）：任意一位不够减就是退位。"""
    while a > 0 or b > 0:
        if a % 10 < b % 10:
            return True
        a //= 10
        b //= 10
    return False


def _is_basic_arithmetic(expr: str, operands: tuple[int, ...] | None) -> bool:
    """SPEC 2.2 的 direct 边界。"""
    if operands is None:
        return False
    a, b = operands
    if a < 0 or b < 0:
        return False
    if "*" in expr:
        # 乘法口诀表内：1~9 × 1~9
        return 1 <= a <= 9 and 1 <= b <= 9
    if "/" in expr:
        if b == 0:
            return False
        # 表内除法：被除数 <= 81，除数 1~9，且能整除
        return a <= 81 and 1 <= b <= 9 and a % b == 0
    if "+" in expr:
        # 只允许 1~2 位数；一位数/两位数都按进位判
        if len(str(a)) > 2 or len(str(b)) > 2:
            return False
        return not _digit_sum_carry(a, b)
    if "-" in expr:
        if a < b:
            return False
        if len(str(a)) > 2 or len(str(b)) > 2:
            return False
        return not _digit_borrow(a, b)
    return False


def _concept_of(expr: str | None) -> str | None:
    if not expr:
        return None
    ops = [op for op in "+-*/" if op in expr]
    if len(ops) > 1:
        return "mixed_operations"
    return {
        "+": "addition",
        "-": "subtraction",
        "*": "multiplication",
        "/": "division",
    }.get(ops[0]) if ops else None


# ---------------------------------------------------------------- 话语角色

_HOLD_RE = re.compile(r"^(等一下|等等|我想想|让我想想|先别|别催|慢点|稍等|等我一下)")
_STOP_RE = re.compile(r"(不做了|不想做|不学了|不想学|结束|退出|算了|不练了|停止)")
_SWITCH_RE = re.compile(r"(换个题|换一题|换一道|换学科|换到|改做|来做|学语文|学英语|做语文|做英语)")
_DIRECT_RE = re.compile(
    r"(直接告诉(我)?(答案|结果)?|直接说(答案|结果)?|别问了.*直接|只要答案|"
    r"不用引导|不要引导|直接给(我)?答案|告诉我答案|给我答案)")
_TEACH_RE = re.compile(
    r"(教我|给我讲|讲讲|讲解|解释一下|怎么算|怎么做|为什么|我不会|不懂|"
    r"不会做|没思路|说说思路|解题方法|教我方法)")
_ANSWERISH_RE = re.compile(
    r"^(不知道|不会|不懂|没思路|想不出|想不出来|嗯|对|不对|是|不是|应该|可能|"
    r"我算算|我想想|等我|稍等)")
_WORD_PROBLEM_RE = re.compile(
    r"(有.*(个|只|本|块|元|米|千克|克|人)|买了|卖了|吃了|用了|剩下|还剩|"
    r"一共|总共|平均|每人|多少|几个|几元|几天|几小时)")
_MATH_META_RE = re.compile(
    r"(数学|方法|概念|定义|原理|公式|为什么|怎么理解|什么意思|区别|规律|"
    r"加法|减法|乘法|除法|运算|进位|退位)")


def _role_for(text: str, state: dict, expression: str | None, domain: Domain,
              explicit_direct: bool) -> Role:
    state_name = state.get("state") or "none"
    if explicit_direct and state_name == "awaiting_answer":
        # OPEN-2：在等待回答时明确要答案，视为放弃引导（不是 stop）
        return "stop"
    if _HOLD_RE.search(text):
        return "hold"
    if _STOP_RE.search(text):
        return "stop"
    if _SWITCH_RE.search(text):
        return "switch"

    if state_name in ("awaiting_answer", "retryable", "processing"):
        if expression and expression != (state.get("problem_id") or "").removeprefix("expr:"):
            # 新算式不是上一问的回答；但如果上一问本身就是算式，孩子重写同一题算回答
            return "new_problem"
        if expression or domain == "math_problem" or _ANSWERISH_RE.search(text) or len(text) <= 30:
            return "answer"
        return "unclassified"

    if expression or domain == "math_problem":
        return "new_problem"
    return "unclassified"


# ---------------------------------------------------------------- 题目身份

def _word_problem_id(text: str) -> str:
    stem = re.sub(r"\s+", "", normalise_text(text))
    stem = re.sub(r"[，。！？；：,.!?;:]", "", stem)
    digest = hashlib.sha256(stem.encode("utf-8")).hexdigest()[:16]
    return f"word:{digest}"


def _topic_for(domain: Domain, expression: str | None, text: str) -> str | None:
    if expression:
        return expression
    if domain == "math_problem":
        return "应用题"
    if domain == "math_meta":
        return "数学方法"
    return None


# ---------------------------------------------------------------- 对外入口

def resolve_teaching_intent(
    text: str,
    conversation_state: dict | None = None,
    source: str = "text",
    *,
    assessment_id: str | None = None,
    assessment_item_no: int | None = None,
) -> TeachingDecision:
    """把一句话判成 `TeachingDecision`。

    `conversation_state` 可以是 dict，也可以是带同名属性的 ORM 行；缺字段按 none。
    这个函数**不抛异常**：内部出问题时返回 `domain=unknown, mode=none`，由调用方追问。
    """
    try:
        return _resolve(text, conversation_state or {}, source,
                        assessment_id=assessment_id, assessment_item_no=assessment_item_no)
    except Exception:                                   # noqa: BLE001 兜底 fail closed
        return TeachingDecision(
            mode="none", domain="unknown", reason="resolver_error",
            topic=None, problem_id=None, role="unclassified", source=source,
        )


def _resolve(text: str, state: dict, source: str, *, assessment_id: str | None,
             assessment_item_no: int | None) -> TeachingDecision:
    raw = (text or "").strip()
    normalised = normalise_text(raw)
    if not normalised:
        return TeachingDecision(
            mode="none", domain="unknown", reason="empty",
            topic=None, problem_id=None, role="unclassified", source=source,
        )

    expression = _extract_expression(normalised)
    # 「2+2=4」这类把答案说出来的陈述，v1 不当成新题（P4-2）
    statement = re.search(r"\d+\s*[+\-*/]\s*\d+\s*=\s*[\d.]+", normalised)
    explicit_direct = bool(_DIRECT_RE.search(normalised))
    explicit_teach = bool(_TEACH_RE.search(normalised))

    if statement:
        return TeachingDecision(
            mode="none", domain="unknown", reason="answer_statement",
            topic=None, problem_id=None, role="unclassified", source=source,
        )

    # 数学领域：算式 > 数学方法/概念 > 应用题 > 非数学
    if expression:
        domain: Domain = "math_problem"
        problem_id = f"expr:{expression}"
        if assessment_id and assessment_item_no:
            problem_id = f"item:{assessment_id}:{assessment_item_no}"
        concept = _concept_of(expression)
        role = _role_for(normalised, state, expression, domain, explicit_direct)
        if explicit_direct:
            return TeachingDecision(
                mode="direct", domain=domain, reason="explicit_direct_request",
                topic=expression, problem_id=problem_id, role="stop",
                source=source, is_math=True, concept=concept, expression=expression,
                final_answer=_fraction_text(_safe_eval(expression)),
                explicit_direct=True,
            )
        if state.get("state") == "awaiting_answer" and role == "answer":
            return TeachingDecision(
                mode="guided", domain=domain, reason="answer_to_pending_question",
                topic=state.get("topic") or expression,
                problem_id=state.get("problem_id") or problem_id,
                role="answer", source=source, is_math=True,
                concept=state.get("concept") or concept, expression=expression,
                final_answer=_final_from_state(state) or _fraction_text(_safe_eval(expression)),
            )
        if explicit_teach:
            mode: Mode = "guided"
            reason = "explicit_teaching_request"
        elif _is_basic_arithmetic(expression, _int_operands(expression)):
            mode = "direct"
            reason = "basic_arithmetic"
        else:
            mode = "guided"
            reason = "complex_arithmetic"
        return TeachingDecision(
            mode=mode, domain=domain, reason=reason, topic=expression,
            problem_id=problem_id, role=role, source=source, is_math=True,
            concept=concept, expression=expression,
            final_answer=_fraction_text(_safe_eval(expression)),
        )

    # 有数学语境但没有明确算式：可能是应用题，也可能是「11x5」这种识别不了
    word_like = bool(_WORD_PROBLEM_RE.search(normalised)) and bool(re.search(r"\d", normalised))
    if word_like and (explicit_teach or re.search(r"(多少|几|还剩|一共|平均)", normalised)):
        domain = "math_problem"
        problem_id = _word_problem_id(normalised)
        if assessment_id and assessment_item_no:
            problem_id = f"item:{assessment_id}:{assessment_item_no}"
        role = _role_for(normalised, state, None, domain, explicit_direct)
        return TeachingDecision(
            mode="guided", domain=domain, reason="word_problem",
            topic="应用题", problem_id=problem_id, role=role, source=source,
            is_math=True, concept="word_problem",
        )

    if _MATH_META_RE.search(normalised):
        return TeachingDecision(
            mode="none", domain="math_meta", reason="math_meta",
            topic="数学方法", problem_id=None,
            role="unclassified", source=source,
        )

    # 「11x5」「这题怎么做」这类：有数学味但识别不出题目 → unknown，不猜
    if (re.search(r"\d+\s*x\s*\d+", normalised)
            or re.search(r"(这题|那道题|题目)", normalised)
            or (any(op in normalised for op in ("+", "-", "*", "/", "=")) and re.search(r"\d", normalised))):
        return TeachingDecision(
            mode="none", domain="unknown", reason="unclear_math_context",
            topic=None, problem_id=None, role="unclassified", source=source,
        )

    if state.get("state") in ("awaiting_answer", "retryable", "processing"):
        role = _role_for(normalised, state, None, "unknown", explicit_direct)
        if role == "hold":
            return TeachingDecision(
                mode="guided", domain="math_problem", reason="hold",
                topic=state.get("topic"), problem_id=state.get("problem_id"),
                role="hold", source=source, is_math=False,
                concept=state.get("concept"),
            )
        if role == "switch":
            return TeachingDecision(
                mode="none", domain="non_math", reason="switch",
                topic=None, problem_id=None, role="switch", source=source,
            )
        if role == "stop":
            if explicit_direct:
                return _direct_from_state(state, source, reason="explicit_direct_request")
            return TeachingDecision(
                mode="none", domain="non_math", reason="stop",
                topic=None, problem_id=None, role="stop", source=source,
            )
        # 等待回答时孩子说了一句普通短话：仍按回答推进，不丢语境
        if _ANSWERISH_RE.search(normalised) or len(normalised) <= 30:
            return TeachingDecision(
                mode="guided", domain="math_problem", reason="answer_to_pending_question",
                topic=state.get("topic"), problem_id=state.get("problem_id"),
                role="answer", source=source, is_math=False,
                concept=state.get("concept"), final_answer=_final_from_state(state),
            )
        return TeachingDecision(
            mode="none", domain="unknown", reason="unclassified_while_awaiting",
            topic=None, problem_id=None, role="unclassified", source=source,
        )

    return TeachingDecision(
        mode="none", domain="non_math", reason="non_math",
        topic=None, problem_id=None, role="unclassified", source=source,
    )


def _final_from_state(state: dict) -> str | None:
    """从 `expr:<expression>` 题目身份重算最终答案；应用题/题号返回 None。"""
    problem_id = state.get("problem_id")
    if isinstance(problem_id, str) and problem_id.startswith("expr:"):
        return _fraction_text(_safe_eval(problem_id.removeprefix("expr:")))
    return None


def _direct_from_state(state: dict, source: str, *, reason: str) -> TeachingDecision:
    """OPEN-2 在等待态里说「直接告诉我答案」：沿用上一题的题目身份。"""
    problem_id = state.get("problem_id")
    expression = None
    if isinstance(problem_id, str) and problem_id.startswith("expr:"):
        expression = problem_id.removeprefix("expr:")
    final = _fraction_text(_safe_eval(expression)) if expression else None
    return TeachingDecision(
        mode="direct", domain="math_problem", reason=reason,
        topic=state.get("topic") or expression, problem_id=problem_id,
        role="stop", source=source, is_math=True,
        concept=state.get("concept") or _concept_of(expression),
        expression=expression, final_answer=final, explicit_direct=True,
    )


def state_dict(state) -> dict:
    """把 ORM 教学状态行转成 resolver 用的 dict；没有状态时返回 none。"""
    if state is None:
        return {"state": "none"}
    if isinstance(state, dict):
        return state
    return {
        "state": getattr(state, "state", "none") or "none",
        "topic": getattr(state, "topic", None),
        "problem_id": getattr(state, "problem_id", None),
        "concept": getattr(state, "concept", None),
        "last_question": getattr(state, "last_question", None),
        "last_question_seq": getattr(state, "last_question_seq", None),
        "pending_answer_seq": getattr(state, "pending_answer_seq", None),
        "failure_count": getattr(state, "failure_count", 0) or 0,
        "version": getattr(state, "version", 0) or 0,
    }


def with_topic(decision: TeachingDecision, *, topic: str | None, problem_id: str | None,
               concept: str | None) -> TeachingDecision:
    """调用方补题目上下文时用（例如家长讲评的当前题）。"""
    return replace(decision, topic=topic, problem_id=problem_id, concept=concept)
