"""摸底试卷的请求/响应模型。"""
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class AssessmentCreate(BaseModel):
    subject: str = Field(default="综合", max_length=20,
                         description="科目，例如「数学」「语文」「英语」「综合」")
    item_count: int | None = Field(default=12, ge=3, le=20, description="题目数量，3~20 题")
    focus: str | None = Field(default=None, max_length=120,
                             description="可选：希望重点覆盖的内容，例如「分数、应用题」")
    textbook: str | None = Field(default=None, max_length=60,
                                 description="教材版本，例如「人教版」「北师大版」「苏教版」")
    scope: str | None = Field(default=None, max_length=200,
                              description="这次只考哪些章节/知识点，例如「第四单元 分数的意义」")
    target: str = Field(default="formal", pattern="^(formal|practice|retest)$",
                        description="formal=正式摸底（受冷却）/ practice=随堂练习 / retest=阶段复测")


class AssessmentActivate(BaseModel):
    active: bool = Field(description="true=让孩子开始做；false=先收起来")


class AssessmentItem(BaseModel):
    no: int
    level: str
    kind: str = ""
    type: str = ""
    point: str = ""
    stem: str
    options: list[str] = Field(default_factory=list)
    key: str = ""
    answer: str = ""
    hint: str = ""
    rubric: list[str] = Field(default_factory=list)
    open_ended: bool = False


class AssessmentResponse(BaseModel):
    id: str
    child_id: str
    subject: str
    title: str
    grade: str | None = None
    stage: str
    stage_label: str = ""
    item_count: int
    status: str
    created_at: datetime
    activated_at: datetime | None = None
    model_name: str | None = None
    textbook: str | None = None
    scope: str | None = None
    target: str = "formal"
    summary: str = Field(default="", description="前十来道题的题干串，给列表页看")


class AssessmentDetail(AssessmentResponse):
    items: list[AssessmentItem] = Field(default_factory=list)
    content_md: str = ""
    download_url: str = ""
    download_md_url: str = ""
    selfcheck: dict = Field(default_factory=dict, description="出题自检：剔掉了哪些、为什么")

    model_config = {"extra": "ignore"}


def to_response(row: Any, *, stage_label: str = "", summary: str = "") -> AssessmentResponse:
    return AssessmentResponse(
        id=str(row.id), child_id=str(row.child_id), subject=row.subject, title=row.title,
        grade=row.grade_snapshot, stage=row.stage, stage_label=stage_label,
        item_count=row.item_count, status=row.status, created_at=row.created_at,
        activated_at=row.activated_at, model_name=row.model_name, summary=summary,
        textbook=row.textbook, scope=row.scope, target=row.target or "formal",
    )


def to_detail(row: Any, *, stage_label: str = "") -> AssessmentDetail:
    return AssessmentDetail(
        id=str(row.id), child_id=str(row.child_id), subject=row.subject, title=row.title,
        grade=row.grade_snapshot, stage=row.stage, stage_label=stage_label,
        item_count=row.item_count, status=row.status, created_at=row.created_at,
        activated_at=row.activated_at, model_name=row.model_name,
        textbook=row.textbook, scope=row.scope, target=row.target or "formal",
        items=[AssessmentItem(**item) for item in (row.items or [])],
        content_md=row.content_md or "",
        download_url=f"/api/v1/assessments/{row.id}/download",
        download_md_url=f"/api/v1/assessments/{row.id}/download?format=md",
        summary=summary_of(row.items or []),
        selfcheck=row.selfcheck or {},
    )


def summary_of(items: list[dict]) -> str:
    stems = [str(i.get("stem", "")) for i in items][:5]
    text = "；".join(s[:40] for s in stems if s)
    if len(items) > 5:
        text += f"…（共 {len(items)} 题）"
    return text
