"""W4：孩子聊天里的试卷答案准入。

设计口径见 `docs/SPEC-2026-12-10-teaching-gate.md` 第 5 节：
- 默认零答案；
- 只有已提交/已批改（`submitted/graded`）且孩子明确指向某一道题，才放这一道；
- 作答中、未开始、已放弃一律不放；
- 不整卷注入；不靠提示词保密；
- 输出侧再按同一张 allowlist 拦一次，短答案（选择题 A）也不能跳过。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai.grading import normalise_answer
from app.ai.teaching_intent import convert_chinese_numbers, normalise_text
from app.models.assessment import Assessment
from app.models.child import ChildProfile
from app.models.exam import AssessmentAttempt

PHASE_NOT_STARTED = "not_started"
PHASE_ANSWERING = "answering"
PHASE_SUBMITTED = "submitted"
PHASE_GRADED = "graded"
PHASE_ABANDONED = "abandoned"
PHASES = (PHASE_NOT_STARTED, PHASE_ANSWERING, PHASE_SUBMITTED,
          PHASE_GRADED, PHASE_ABANDONED)

# 交卷后可以单题复习的两个相位；其余一律零答案。
REVIEW_PHASES = (PHASE_SUBMITTED, PHASE_GRADED)

_QUESTION_RE = re.compile(r"(?:第\s*(\d{1,3})\s*(?:题)?|q\s*(\d{1,3})|问题\s*(\d{1,3}))", re.I)
_BARE_ITEM_RE = re.compile(r"^\s*(?:第\s*)?(\d{1,3})(?:\s*题)?\s*$")
_REVIEW_ASK_RE = re.compile(
    r"(错|为什么|答案|对不对|怎么做|这题|那道|哪题|讲解|讲讲|看看|批改|得分|几分|"
    r"第\s*\d+\s*题|q\s*\d+)", re.I)


@dataclass(frozen=True)
class AssessmentAccess:
    assessment: Assessment
    attempt: AssessmentAttempt | None
    phase: str

    @property
    def reviewing(self) -> bool:
        return self.phase in REVIEW_PHASES

    def answer_for(self, item_no: int | None) -> list[dict]:
        """只返回当前题的一条；没有明确题号返回 []。"""
        if not self.reviewing or item_no is None:
            return []
        for item in (self.assessment.items or []):
            if int(item.get("no") or 0) == int(item_no):
                return [{"no": item.get("no"), "answer": item.get("answer"),
                         "hint": item.get("hint")}]
        return []


def current_for_child(db: Session, child: ChildProfile) -> AssessmentAccess | None:
    """孩子当前 active 卷子 + 最新一次作答 → 五相位。

    没有 active 卷子返回 None（助理完全不知道有卷子）。
    """
    assessment = db.execute(
        select(Assessment).where(
            Assessment.child_id == child.id,
            Assessment.status == "active",
        ).order_by(Assessment.activated_at.desc(), Assessment.created_at.desc()).limit(1)
    ).scalars().first()
    if assessment is None:
        return None

    attempt = db.execute(
        select(AssessmentAttempt).where(
            AssessmentAttempt.assessment_id == assessment.id,
            AssessmentAttempt.child_id == child.id,
        ).order_by(AssessmentAttempt.started_at.desc()).limit(1)
    ).scalars().first()
    if attempt is None:
        phase = PHASE_NOT_STARTED
    elif attempt.status == "in_progress":
        phase = PHASE_ANSWERING
    elif attempt.status == "submitted":
        phase = PHASE_SUBMITTED
    elif attempt.status == "graded":
        phase = PHASE_GRADED
    elif attempt.status == "abandoned":
        phase = PHASE_ABANDONED
    else:
        # 未知状态按最保守的「未开始」处理：不给答案。
        phase = PHASE_NOT_STARTED
    return AssessmentAccess(assessment=assessment, attempt=attempt, phase=phase)


def item_no_in(text: str) -> int | None:
    """孩子明确说的是第几题；中文数字先归一化。"""
    normalised = convert_chinese_numbers(normalise_text(text or ""))
    for match in _QUESTION_RE.finditer(normalised):
        raw = match.group(1) or match.group(2) or match.group(3)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    # 孩子只回一个「10」/「第十」也要认：追问过一次后，他往往只报数字。
    bare = _BARE_ITEM_RE.match(normalised)
    if bare:
        value = int(bare.group(1))
        if value > 0:
            return value
    return None


def asks_about_item(text: str) -> bool:
    """这句话是不是在问某道题（而不是打招呼/闲聊）。"""
    normalised = convert_chinese_numbers(normalise_text(text or ""))
    if _BARE_ITEM_RE.match(normalised):
        return True
    return _REVIEW_ASK_RE.search(text or "") is not None


def visible_questions(assessment: Assessment) -> list[dict]:
    return [
        {"no": item.get("no"), "level": item.get("level"), "type": item.get("type"),
         "point": item.get("point"), "stem": item.get("stem"),
         "options": item.get("options") or []}
        for item in (assessment.items or [])
    ]


def _contains_key(body: str, key: str) -> bool:
    """答案片段是否出现在模型回复里；短答案也查，但按词边界防误伤。"""
    key = normalise_answer(key)
    if not key:
        return False
    if re.fullmatch(r"[a-z]", key):
        # 选择题 A/B/C/D：必须作为独立选项出现，不能在英文单词里误判
        return re.search(rf"(?<![a-z]){re.escape(key)}(?![a-z])", body) is not None
    if re.fullmatch(r"\d+(?:/\d+)?", key):
        return re.search(rf"(?<![\d.]){re.escape(key)}(?!\d)", body) is not None
    return key in body


def unauthorized_leak(text: str, items: list[dict], *, allowed_no: int | None) -> bool:
    """输出侧兜底：除了当前题，其他题的 `key` / `answer` 出现即拦。

    精确匹配优先；改写/同义无法确认时，调用方应按「不确定 fail closed」处理——
    这里只负责「能确定是别的题答案」的那一层。
    """
    body = normalise_answer(text)
    if not body:
        return False
    for item in items:
        try:
            no = int(item.get("no") or 0)
        except (TypeError, ValueError):
            no = 0
        if allowed_no is not None and no == int(allowed_no):
            continue
        if _contains_key(body, item.get("key") or ""):
            return True
        answer = normalise_answer(item.get("answer"))
        if len(answer) >= 6 and answer[:8] in body:
            return True
    return False
