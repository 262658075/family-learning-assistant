"""摸底考核（作答 / 报告 / 设置）的请求响应模型。

一条规矩：**孩子看的与家长看的是两个模型**，不是同一份数据加个开关。
- 孩子侧没有 `key`、没有判错原因、没有分数排名（`ChildAttemptState` / `ChildReport`）；
  就算前端把响应打出来，也看不到答案。
- 家长侧才有标准答案、错误类型、待确认队列（`ParentReport`）。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field


class AttemptStart(BaseModel):
    kind: str | None = Field(default=None, pattern="^(formal|practice|retest)$",
                             description="formal=正式摸底（受冷却）/ practice=随堂练习 / retest=阶段复测；不填跟卷子走")
    force: bool = Field(default=False, description="家长强制开新一轮（要写 reason）")
    force_reason: str | None = Field(default=None, max_length=200,
                                     description="为什么提前开，例如「上次没做完」")


class AnswerSave(BaseModel):
    answer_kind: str = Field(default="text", pattern="^(choice|text)$")
    answer_text: str = Field(default="", max_length=4000)


class QuestionView(BaseModel):
    no: int
    level: str
    kind: str
    type: str = ""
    point: str = ""
    stem: str
    options: list[str] = Field(default_factory=list)


class AttemptState(BaseModel):
    id: str
    assessment_id: str
    title: str = ""
    subject: str = ""
    status: str
    kind: str
    item_count: int
    answered_count: int
    started_at: datetime
    last_activity_at: datetime | None = None
    encouragement: str = ""
    questions: list[QuestionView] = Field(default_factory=list)
    answers: dict[int, str] = Field(default_factory=dict, description="题号 → 已保存的作答")
    hints_enabled: bool = False


class ReviewRequest(BaseModel):
    verdict: str = Field(pattern="^(correct|incorrect)$", description="家长核对后的结论")
    note: str | None = Field(default=None, max_length=200)


class AssessmentSettingsIn(BaseModel):
    cooldown_days: int = Field(ge=0, le=365, description="同一科目正式摸底的最短间隔（天）")


class AssessmentSettingsOut(BaseModel):
    cooldown_days: int


class AttemptSummary(BaseModel):
    id: str
    assessment_id: str
    title: str = ""
    subject: str = ""
    status: str
    kind: str
    item_count: int
    answered_count: int
    started_at: datetime
    submitted_at: datetime | None = None
    graded_at: datetime | None = None
    correct: int = 0
    incorrect: int = 0
    uncertain: int = 0
    skipped: int = 0


def _iso_local(value: datetime | None) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def question_view(item: dict) -> QuestionView:
    """孩子侧的一道题：**剥掉 key / answer / hint / rubric**。"""
    return QuestionView(
        no=int(item.get("no")),
        level=str(item.get("level") or ""),
        kind=str(item.get("kind") or ""),
        type=str(item.get("type") or ""),
        point=str(item.get("point") or ""),
        stem=str(item.get("stem") or ""),
        options=[str(x) for x in (item.get("options") or [])],
    )


def summarise_counts(report: dict[str, Any]) -> dict[str, int]:
    counts = report.get("counts") or {}
    return {
        "correct": int(counts.get("correct", 0)),
        "incorrect": int(counts.get("incorrect", 0)),
        "uncertain": int(counts.get("uncertain", 0)),
        "skipped": int(counts.get("skipped", 0)),
    }
