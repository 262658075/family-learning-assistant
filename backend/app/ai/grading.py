"""AI 阅卷（调研草案 §5）。

三层，从便宜到贵：
1. **规则先判**：选择/判断/填空这些答案唯一的题，先做归一化比对（数字、全半角、大小写、
   空格标点都不算差别），能判就不调模型——又快又不会抽风。
2. **模型判剩下的**：计算过程、简答、以及规则判不出来的题，带评分点（rubric）去判。
3. **判不准就标 `uncertain`**：模型只能说「对/不对/拿不准」，**拿不准绝不记成错**，
   留给家长在报告里确认（草案 §5「不确定性处理」）。

孩子空白没作答 = `skipped`（材料缺失 ≠ 不会），单独一类，不进错误率。
"""
from __future__ import annotations

import json
import re
import unicodedata

from app.ai.base import AIError, AIProvider, ChatMessage

ERROR_TYPES = ("知识未接触", "概念不理解", "前置知识缺失", "方法不会使用", "计算或表达错误", "偶然失误")
VERDICTS = ("correct", "incorrect", "uncertain", "skipped")

# 只保留字母数字和常见数学符号；中文标点、空格、大小写差异一律不算错
_KEEP = re.compile(r"[0-9a-z\u4e00-\u9fff√×°%+\-*/=<>.,:()（）]")
_TAIL_PUNCT = "。．.！!？?；;：:，,、 \t\n"
_JUDGE_TRUE = {"√", "对", "正确", "是", "true", "t", "yes", "right", "✓"}
_JUDGE_FALSE = {"×", "错", "错误", "否", "false", "f", "no", "wrong", "✗"}
_CHOICE_LETTER = re.compile(r"[a-dA-D]")


def normalise_answer(text: str | None) -> str:
    """归一化：全角转半角、去首尾标点空白、小写、去掉多余空格。"""
    value = unicodedata.normalize("NFKC", str(text or "")).strip()
    value = value.strip(_TAIL_PUNCT).lower()
    return "".join(_KEEP.findall(value))


def _choice_mark(text: str | None) -> str:
    """从「B」「B. 1/3」「选 B」里取选项字母；判断题取 √/×。"""
    raw = unicodedata.normalize("NFKC", str(text or "")).strip()
    if not raw:
        return ""
    if raw[0] in "√×":
        return raw[0]
    word = normalise_answer(raw)
    if word in _JUDGE_TRUE:
        return "√"
    if word in _JUDGE_FALSE:
        return "×"
    match = _CHOICE_LETTER.match(raw)
    return match.group(0).upper() if match else normalise_answer(raw)


def _judge_mark(text: str | None) -> str:
    word = normalise_answer(text)
    if word in _JUDGE_TRUE:
        return "√"
    if word in _JUDGE_FALSE:
        return "×"
    return word


def rule_verdict(item: dict, answer_text: str | None) -> str | None:
    """能确定的先确定；返回 None 表示「规则判不了，交给模型」。

    - 空白 → skipped（没作答，不算不会）
    - 选择/判断 → 字母或√×比对
    - 填空/计算 → 归一化后与 `key` 严格相等（多解留给模型）
    """
    given = (answer_text or "").strip()
    if not given:
        return "skipped"
    key = str(item.get("key") or "").strip()
    kind = str(item.get("kind") or "")
    if not key:
        return None
    if kind == "选择":
        return "correct" if _choice_mark(given) == _choice_mark(key) and _choice_mark(key) else None
    if kind == "判断":
        return "correct" if _judge_mark(given) == _judge_mark(key) else "incorrect"
    if kind in ("填空", "计算") and not item.get("open_ended"):
        return "correct" if normalise_answer(given) == normalise_answer(key) else None
    return None


GRADING_SYSTEM_PROMPT = """你是一位认真但**谨慎**的阅卷老师，正在批一份摸底卷。你不是在考试评分，你是在帮家长看清孩子卡在哪。

## 判定口径（必须守）
- `verdict` 只能是：`correct`（对）、`incorrect`（错）、`uncertain`（**拿不准**）。
- **拿不准就用 `uncertain`**，不要为了给结论硬判。以下一律 `uncertain`：孩子的写法看不懂、
  单位/格式差异无法确定、数学表达有多种合理写法但含义不清、评分点覆盖不到孩子的答案。
- 数学/计算题：**先看等价性**，不要只比对字面。`0.5` 和 `1/2` 都对；过程对但最后抄错数，
  按评分点判（有过程分就给 correct，理由里写清）；只写答案没过程，答案对也算对，
  但要写「没有过程」。
- 填空题：同义词、合理变体（如「长方形」与「矩形」在合适语境）算对。
- 简答题：按 `rubric` 的评分点逐条对照，答到主要点算对；只答一半 → incorrect，
  并在 `reason` 里写「只答到 X，缺 Y」。
- 作文/开放题（`open_ended` 为真）：只要方向对、没有明显知识错误就算 correct；说不清 → uncertain。

## 错误原因（只在不正确时给）
从这六类里选**一个**：知识未接触 / 概念不理解 / 前置知识缺失 / 方法不会使用 /
计算或表达错误 / 偶然失误。只能根据这道题看出什么就写什么，看不出就写「偶然失误」并说明「信息不足」。

## 可信度
`confidence` 给你自己的判断把握：0~1。低于 0.7 的判定，一律改用 `uncertain`。

## 输出格式（硬要求）
只输出一个 JSON 对象，每题一条，**不许漏题、不许加题**：

```
{"items": [{"no": 3, "verdict": "incorrect", "confidence": 0.88,
  "error_type": "方法不会使用", "reason": "只算了加法，没有按顺序先乘后加"}]}
```

- `reason` 一句中文，≤40 字，给孩子家长看得懂，**不许出现「大概」「也许」这种糊话**。
- 判定为 correct 时 `error_type` 写空字符串。
"""


def build_grading_messages(items: list[dict], answers: dict[int, str], *, grade: str | None,
                           subject: str, scope: str | None = None) -> list[ChatMessage]:
    payload = {
        "年级": grade or "没填",
        "科目": subject,
        "知识范围": scope or "该年级主干",
        "待判题目": [
            {
                "no": item.get("no"),
                "kind": item.get("kind") or "填空",
                "point": item.get("point") or "",
                "stem": item.get("stem") or "",
                "options": item.get("options") or [],
                "key": item.get("key") or "",
                "rubric": item.get("rubric") or [],
                "open_ended": bool(item.get("open_ended")),
                "孩子的作答": answers.get(item.get("no"), ""),
            }
            for item in items
        ],
    }
    return [ChatMessage(role="system", content=GRADING_SYSTEM_PROMPT),
            ChatMessage(role="user", content=json.dumps(payload, ensure_ascii=False))]


_OBJECT = re.compile(r"\{[^{}]*?\}", re.S)


def _salvage_grades(text: str, wanted: int) -> list[dict]:
    found: list[dict] = []
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            data = json.loads(text[start:end + 1], strict=False)
            if isinstance(data, dict) and isinstance(data.get("items"), list):
                return [x for x in data["items"] if isinstance(x, dict)]
        except json.JSONDecodeError:
            pass
    for match in _OBJECT.finditer(text):
        try:
            obj = json.loads(match.group(0), strict=False)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and "verdict" in obj:
            found.append(obj)
        if len(found) >= wanted:
            break
    return found


def parse_grades(raw: str, *, expected_nos: set[int]) -> dict[int, dict]:
    """解析模型判定；没判到的题由调用方补 `uncertain`（宁可待确认，不冤枉）。"""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", text, flags=re.IGNORECASE)
    grades: dict[int, dict] = {}
    for obj in _salvage_grades(text, len(expected_nos)):
        try:
            no = int(obj.get("no"))
        except (TypeError, ValueError):
            continue
        if no not in expected_nos:
            continue
        verdict = str(obj.get("verdict") or "").strip().lower()
        if verdict not in ("correct", "incorrect", "uncertain"):
            verdict = "uncertain"
        try:
            confidence = float(obj.get("confidence"))
        except (TypeError, ValueError):
            confidence = 0.5
        confidence = max(0.0, min(1.0, confidence))
        if verdict != "uncertain" and confidence < 0.7:
            verdict = "uncertain"
        error_type = str(obj.get("error_type") or "").strip()
        if verdict != "incorrect" or error_type not in ERROR_TYPES:
            error_type = "" if verdict != "incorrect" else "偶然失误"
        reason = str(obj.get("reason") or "").strip()[:80]
        grades[no] = {
            "verdict": verdict,
            "confidence": confidence,
            "error_type": error_type or None,
            "reason": reason,
        }
    return grades


async def grade_items(
    provider: AIProvider | None, items: list[dict], answers: dict[int, str], *,
    grade: str | None, subject: str, scope: str | None = None,
) -> dict[int, dict]:
    """规则能判的先判，剩下的**一次**调模型。返回 {no: 判定}。"""
    results: dict[int, dict] = {}
    pending: list[dict] = []
    for item in items:
        verdict = rule_verdict(item, answers.get(item["no"]))
        if verdict is None:
            pending.append(item)
        elif verdict == "skipped":
            results[item["no"]] = {"verdict": "skipped", "confidence": 1.0,
                                   "error_type": None, "reason": "没有作答"}
        else:
            results[item["no"]] = {"verdict": verdict, "confidence": 0.99,
                                   "error_type": "计算或表达错误" if verdict == "incorrect" else None,
                                   "reason": "答案与标准答案不一致" if verdict == "incorrect" else "答案与标准答案一致"}
    if not pending:
        return results

    if provider is None:
        for item in pending:
            results.setdefault(item["no"], {
                "verdict": "uncertain", "confidence": 0.0, "error_type": None,
                "reason": "自动判卷这次没成功，需要家长核对",
            })
        return results

    messages = build_grading_messages(pending, answers, grade=grade, subject=subject, scope=scope)
    try:
        reply = await provider.chat(messages, temperature=0.1, max_tokens=4000)
    except AIError:
        for item in pending:
            results.setdefault(item["no"], {
                "verdict": "uncertain", "confidence": 0.0, "error_type": None,
                "reason": "自动判卷这次没成功，需要家长核对",
            })
        return results

    parsed = parse_grades(reply.content, expected_nos={item["no"] for item in pending})
    for item in pending:
        results[item["no"]] = parsed.get(item["no"], {
            "verdict": "uncertain", "confidence": 0.0, "error_type": None,
            "reason": "自动判卷没覆盖这道题，需要家长核对",
        })
    return results


# ---------------------------------------------------------------- 答题期的鼓励
# 答题期**不调模型**：模型一旦在场，就有漏嘴的可能。鼓励语从固定池里按进度挑一句，
# 物理上不可能含答案（这也是「允许鼓励但不给提示」最省心的实现）。
ENCOURAGEMENTS = (
    ("start", "慢慢来，先看清题目问的是什么。"),
    ("start", "不会的先跳过，回头再看也来得及。"),
    ("mid", "做到一半了，保持这个节奏就好。"),
    ("mid", "卡住也不要紧，写清楚你想到的那一步。"),
    ("late", "快写完了，剩下的题再读一遍题干。"),
    ("late", "就差一点了，别急，一题一题来。"),
)


def encouragement_for(answered: int, total: int) -> str:
    total = max(0, total)
    ratio = (answered / total) if total else 0.0
    bucket = "start" if ratio < 0.34 else ("mid" if ratio < 0.75 else "late")
    pool = [text for tag, text in ENCOURAGEMENTS if tag == bucket]
    return pool[answered % len(pool)] if pool else "慢慢来。"


def leaks_answer(text: str, items: list[dict]) -> bool:
    """后置校验：一段话里如果出现任何题的 `key` 或答案前 8 个字，就算漏嘴。

    只在「万一以后真让模型开口」时用；即使不走模型，测试也拿它守住底线。
    """
    body = (text or "").strip()
    if not body:
        return False
    normalized_body = normalise_answer(body)
    for item in items:
        key = normalise_answer(item.get("key"))
        answer = normalise_answer(item.get("answer"))
        if key and len(key) >= 2 and key in normalized_body:
            return True
        if answer and len(answer) >= 6 and answer[:8] in normalized_body:
            return True
    return False
