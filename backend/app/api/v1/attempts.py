"""摸底考核接口：开始／作答／交卷／阅卷报告（batch 50）。

角色分工（和卷子接口一致，但多了一条「孩子本人」的入口）
------------------------------------------------------
- **孩子本人**（角色 `child`，且登录账号绑定的正是这个孩子档案）：可以看「有没有一份要我做的卷」、
  开始、逐题保存、交卷、看**不带答案**的结果。**看不到标准答案、看不到别的孩子的卷。**
- **家长 / 监护人**：可以代开一轮（含强制提前）、看带答案与待确认队列的诊断报告、人工核对判不准的题。
- 协作者：两边都不进（既不答题也不看诊断）。

冷却（草案 §7）
----------------
正式摸底（`formal`）按**科目**冷却：同一科目在 `cooldown_days`（默认 30）天内不允许再开新的。
随堂练习（`practice`）和阶段复测（`retest`）不受限。家长可以 `force=true` + 理由提前开新一轮，
理由写进 `force_reason` 与审计，报告里能看见「这轮为什么提前」。
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai import diagnosis
from app.ai.base import AIError
from app.ai.grading import encouragement_for, grade_items
from app.ai.router import get_provider
from app.api.deps import get_current_user, get_family_context
from app.api.v1.assessments import _get_assessment, _require_parent
from app.core.database import get_db
from app.models.assessment import Assessment
from app.models.child import ChildProfile
from app.models.exam import AssessmentAttempt, AssessmentSettings, AttemptAnswer
from app.models.memory import MemoryEvent
from app.schemas.memory import ReviewRequest as MemoryReviewRequest
from app.schemas.exam import (
    AnswerSave,
    AssessmentSettingsIn,
    AssessmentSettingsOut,
    AttemptStart,
    AttemptState,
    AttemptSummary,
    ReviewRequest,
    question_view,
    summarise_counts,
)
from app.services import audit_service, memory_service

router = APIRouter(tags=["摸底考核"])

logger = logging.getLogger(__name__)

ANSWERABLE_ROLES = ("child", "parent", "guardian")
FORMAL_REVIEW_ROLES = ("parent", "guardian")


# ---------------------------------------------------------------- 存取与守卫
def _get_child(db: Session, family_id: uuid.UUID, child_id: uuid.UUID) -> ChildProfile:
    child = db.get(ChildProfile, child_id)
    if child is None or child.family_id != family_id or not child.is_active:
        raise HTTPException(status_code=404, detail="没找到这个孩子")
    return child


def _ensure_scope(role: str, user, child: ChildProfile) -> None:
    """孩子只能碰自己的档案；家长/监护人能碰家里任何一个孩子。"""
    if role in ("parent", "guardian"):
        return
    if role == "child" and child.user_id is not None and child.user_id == user.id:
        return
    raise HTTPException(status_code=403, detail="没有权限看别的孩子的摸底")


def _require_answer_role(role: str) -> None:
    if role not in ANSWERABLE_ROLES:
        raise HTTPException(status_code=403, detail="只有孩子本人或家长可以开始摸底")


def _get_attempt(db: Session, family_id: uuid.UUID, attempt_id: uuid.UUID) -> AssessmentAttempt:
    attempt = db.get(AssessmentAttempt, attempt_id)
    if attempt is None or attempt.family_id != family_id:
        raise HTTPException(status_code=404, detail="没找到这一轮摸底")
    return attempt


def _attempt_subject(db: Session, attempt: AssessmentAttempt) -> str:
    assessment = db.get(Assessment, attempt.assessment_id)
    return assessment.subject if assessment else ""


def _settings(db: Session, family_id: uuid.UUID) -> AssessmentSettings:
    """读家庭设置；没配过就按默认 30 天（不写库，读的时候不产生副作用）。"""
    row = db.get(AssessmentSettings, family_id)
    if row is None:
        return AssessmentSettings(family_id=family_id, cooldown_days=30)
    return row


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _cooldown_block(
    db: Session, *, child_id: uuid.UUID, subject: str, kind: str, settings: AssessmentSettings,
) -> tuple[AssessmentAttempt, datetime] | None:
    """同一科目 30 天内已经做过正式摸底 → 返回（那一轮，什么时候可以再开）。"""
    if kind != "formal" or settings.cooldown_days <= 0:
        return None
    last = db.execute(
        select(AssessmentAttempt)
        .join(Assessment, Assessment.id == AssessmentAttempt.assessment_id)
        .where(
            AssessmentAttempt.child_id == child_id,
            AssessmentAttempt.kind == "formal",
            AssessmentAttempt.status.in_(("submitted", "graded")),
            Assessment.subject == subject,
        )
        .order_by(AssessmentAttempt.started_at.desc())
    ).scalars().first()
    if last is None:
        return None
    started = _aware(last.started_at) or datetime.now(timezone.utc)
    available = started + timedelta(days=settings.cooldown_days)
    if datetime.now(timezone.utc) < available:
        return last, available
    return None


def _state(db: Session, attempt: AssessmentAttempt, assessment: Assessment,
           answers: list[AttemptAnswer]) -> AttemptState:
    saved = {a.item_no: a.answer_text for a in answers if a.answer_text}
    return AttemptState(
        id=str(attempt.id), assessment_id=str(assessment.id), title=assessment.title,
        subject=assessment.subject, status=attempt.status, kind=attempt.kind,
        item_count=attempt.item_count or len(assessment.items or []),
        answered_count=attempt.answered_count,
        started_at=attempt.started_at,
        last_activity_at=attempt.last_activity_at,
        encouragement=encouragement_for(attempt.answered_count,
                                        attempt.item_count or len(assessment.items or [])),
        questions=[question_view(item) for item in (assessment.items or [])],
        answers=saved,
        hints_enabled=False,
    )


def _answers_of(db: Session, attempt_id: uuid.UUID) -> list[AttemptAnswer]:
    return list(db.execute(
        select(AttemptAnswer).where(AttemptAnswer.attempt_id == attempt_id)
        .order_by(AttemptAnswer.item_no)
    ).scalars().all())


def _proposal_row(event: MemoryEvent) -> dict:
    return {
        "id": str(event.id),
        "content": event.content,
        "source_quote": event.source_quote,
        "source_item_no": event.source_item_no,
        "confidence": float(event.confidence) if event.confidence is not None else None,
        "status": event.status,
    }


def _exam_memory_rows(db: Session, attempt: AssessmentAttempt) -> dict:
    """报告里的记忆候选账目：**账本与数据库双向都要对上**。

    报告只记候选 id 列表（12-09 主人定：不许存 ``len()`` 快照）。展示时做双向核对：

    - ``items``：账本里有、库里也有 —— 账本确认的有效记录（``ledger="confirmed"``）；
    - ``missing``：账本里有、库里没有 —— 标 ``invalid``，让「报告说有、库里没有」显形；
    - ``unexpected``：库里有、账本里没有 —— 标 ``ledger="unexpected"``，不能冒充账本记录；
    - ``legacy``：报告里**没有 ``proposal_ids`` 字段**的旧格式。

    格式按**报告里有没有 ``proposal_ids`` 这个字段**判断，不看库里有几行（12-09 复核）：

    - 新格式 + ``proposal_ids=[]``：确实没产生候选，``expected=0``；
    - 旧格式 + 库里也没行：**仍是旧格式**（``legacy=True``，``expected=None``），
      不能被读成新格式的「确实没有候选」；
    - 旧格式 + 库里有行：``legacy=True``，那些行进 ``unexpected``（历史遗留，不是账本）；
    - 新格式 + 账本与库不一致：``items`` 少、``missing``/``unexpected`` 显形。
    """
    report_line = (attempt.report or {}).get("memory_proposals") or {}
    # 有字段 = 新格式（哪怕值是空列表）；没有字段 = 旧格式。
    has_ledger = "proposal_ids" in report_line
    ledger = [str(x) for x in (report_line.get("proposal_ids") or [])]
    events = db.execute(
        select(MemoryEvent).where(MemoryEvent.source_attempt_id == attempt.id)
        .order_by(MemoryEvent.created_at)
    ).scalars().all()
    by_id = {str(event.id): _proposal_row(event) for event in events}
    ledger_set = set(ledger)

    items = [{**by_id[pid], "ledger": "confirmed"} for pid in ledger if pid in by_id]
    missing = [{
        "id": pid, "status": "invalid", "content": "", "source_quote": "",
        "source_item_no": None, "confidence": None, "ledger": "missing",
        "reason": "这条候选在库里已经查不到了",
    } for pid in ledger if pid not in by_id]
    unexpected = [
        {**row, "ledger": "unexpected",
         "reason": "这条候选在报告账本里没有 id（旧格式报告，或账本被改过）"}
        for pid, row in by_id.items() if pid not in ledger_set
    ]
    legacy = not has_ledger
    return {
        "items": items,
        "missing": missing,
        "unexpected": unexpected,
        # 旧格式没有「应该有几位」这一说：给 None，而不是 0（0 会被读成「确实没有候选」）
        "expected": None if legacy else len(ledger),
        "legacy": legacy,
        "format": "legacy" if legacy else "ledger",
    }


def _append_knowledge_changes(attempt: AssessmentAttempt, changes: list[dict]) -> int:
    """把新的知识点轨迹**追加**到报告账本；同一条轨迹（``event_id`` 相同）只记一次。

    历史不可被覆盖（12-09 主人定），但历史也不许被**同一条事件重复记账**：
    复核路径会重跑 ``apply_knowledge`` 并写入新的 ``KnowledgeEvent``，接口重试或以后
    新增的调用方都可能把同一行再塞一遍。这里按 ``event_id`` 去重；没有 ``event_id``
    的变化一律不记（失败关闭——核不了来源就不写账）。**批内也去重**：同一个
    ``changes`` 列表里出现两个相同 ``event_id``，只追加第一条（边追加边记 seen）。

    **这是行级幂等，不是业务事件级幂等**：它只保证「同一条轨迹不会记两次」，不保证
    「同一个复核动作只会发生一次」。业务级由复核接口负责（``review_answer`` 对作答行
    加行锁）；且那条保证只在 PostgreSQL 行锁下成立，本批没有并发自动化测试——别把
    ``event_id`` 去重读成「并发复核不可能产生两条轨迹」。
    """
    ledger = list((attempt.report or {}).get("knowledge_changes") or [])
    seen = {str(c.get("event_id")) for c in ledger if c.get("event_id")}
    added = 0
    for change in changes:
        event_id = change.get("event_id")
        if not event_id:
            continue                      # 没有 event_id → 核不了来源，不写账（失败关闭）
        key = str(event_id)
        if key in seen:
            continue
        # 边追加边记 seen：同一批 changes 里若出现两个相同的 event_id，也只会记一条
        # （2026-12-09 v4 主人复核：原来只在历史账本里建 seen，批内重复会漏过去）。
        seen.add(key)
        ledger.append(change)
        added += 1
    if added:
        attempt.report = {**(attempt.report or {}), "knowledge_changes": ledger}
    return added


def _wrong_items(report: dict, assessment: Assessment) -> list[dict]:
    """只回题号/题干/知识点，不回正确答案——复习时先让孩子自己再看一遍。"""
    by_no = {int(item.get("no")): item for item in (assessment.items or [])
             if item.get("no") is not None}
    out: list[dict] = []
    for change in report.get("knowledge_changes", []):
        if change.get("verdict") != "incorrect":
            continue
        no = change.get("item_no")
        if not isinstance(no, int):
            continue
        item = by_no.get(no, {})
        out.append({
            "no": no,
            "stem": item.get("stem") or "",
            "point": change.get("point") or item.get("point") or "",
            "error_type": change.get("error_type"),
        })
    return sorted(out, key=lambda row: row["no"])


def _child_report(attempt: AssessmentAttempt, assessment: Assessment, report: dict) -> dict:
    """孩子看到的版本：**没有分数、没有排名、没有答案、没有判错原因**。

    交卷后只多给「错的是哪几题」的题号/题干/知识点，方便复习；
    正确答案和解析仍然不直接下发，要孩子先自己回看。
    """
    counts = summarise_counts(report)
    weak = [p["point"] for p in report.get("weak_points", [])][:5]
    solid = [p["point"] for p in report.get("solid_points", [])][:5]
    return {
        "attempt_id": str(attempt.id),
        "title": assessment.title,
        "subject": assessment.subject,
        "status": attempt.status,
        "counts": {"correct": counts["correct"], "incorrect": counts["incorrect"],
                   "skipped": counts["skipped"]},
        "solid_points": solid,
        "weak_points": weak,
        "wrong_items": _wrong_items(report, assessment),
        "next_steps": [s for s in report.get("next_steps", []) if "判不准" not in s][:3],
        "graded": attempt.status == "graded",
    }


# ---------------------------------------------------------------- 孩子侧
@router.get("/children/{child_id}/assessment", summary="孩子这边有没有要我做的卷子")
def child_assessment_brief(
    child_id: uuid.UUID,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    family_id, role = context
    child = _get_child(db, family_id, child_id)
    _ensure_scope(role, user, child)
    from app.api.v1.assessments import active_for_child

    assessment = active_for_child(db, child_id=child.id) if role == "child" else None
    if assessment is None and role in ("parent", "guardian"):
        assessment = active_for_child(db, child_id=child.id)
    if assessment is None:
        return {"available": False}
    running = db.execute(
        select(AssessmentAttempt).where(
            AssessmentAttempt.assessment_id == assessment.id,
            AssessmentAttempt.status == "in_progress",
        ).order_by(AssessmentAttempt.started_at.desc())
    ).scalars().first()
    graded = None if running else db.execute(
        select(AssessmentAttempt).where(
            AssessmentAttempt.assessment_id == assessment.id,
            AssessmentAttempt.status == "graded",
        ).order_by(AssessmentAttempt.graded_at.desc())
    ).scalars().first()
    return {
        "available": True,
        "assessment_id": str(assessment.id),
        "title": assessment.title,
        "subject": assessment.subject,
        "item_count": len(assessment.items or []),
        "attempt_id": str(running.id) if running else None,
        "answered_count": running.answered_count if running else 0,
        "review_attempt_id": str(graded.id) if graded else None,
        "wrong_items": _wrong_items(graded.report or {}, assessment) if graded else [],
    }


@router.post("/children/{child_id}/assessments/{assessment_id}/attempts",
             response_model=AttemptState, status_code=status.HTTP_201_CREATED,
             summary="开始（或接着做）一轮摸底")
def start_attempt(
    child_id: uuid.UUID,
    assessment_id: uuid.UUID,
    payload: AttemptStart,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    family_id, role = context
    _require_answer_role(role)
    child = _get_child(db, family_id, child_id)
    _ensure_scope(role, user, child)
    assessment = _get_assessment(db, family_id, assessment_id)
    if assessment.child_id != child.id:
        raise HTTPException(status_code=404, detail="没找到这份摸底卷")
    if assessment.status != "active":
        raise HTTPException(status_code=409, detail="家长还没让你做这份卷子")
    if not assessment.items:
        raise HTTPException(status_code=409, detail="这份卷子里没有题，请家长重新生成")

    # 断点续答：已经有 in_progress 的一轮，直接还回去（不新建、不重置）
    running = db.execute(
        select(AssessmentAttempt).where(
            AssessmentAttempt.assessment_id == assessment.id,
            AssessmentAttempt.child_id == child.id,
            AssessmentAttempt.status == "in_progress",
        ).order_by(AssessmentAttempt.started_at.desc())
    ).scalars().first()
    if running is not None:
        return _state(db, running, assessment, _answers_of(db, running.id))

    settings = _settings(db, family_id)
    kind = payload.kind or (assessment.target or "formal")
    blocked = _cooldown_block(db, child_id=child.id, subject=assessment.subject,
                              kind=kind, settings=settings)
    if blocked is not None:
        last, available = blocked
        if not (payload.force and role in FORMAL_REVIEW_ROLES):
            raise HTTPException(
                status_code=409,
                detail=(f"这个科目的正式摸底 {settings.cooldown_days} 天一次，"
                        f"上次是 {last.started_at:%Y-%m-%d}，{available:%Y-%m-%d} 之后才能再摸底。"
                        "想练可以选「随堂练习」。"),
            )
        if not (payload.force_reason or "").strip():
            raise HTTPException(status_code=400, detail="提前开新一轮要写一句原因（会记进报告）")

    attempt = AssessmentAttempt(
        family_id=family_id, child_id=child.id, assessment_id=assessment.id,
        status="in_progress", kind=kind,
        item_count=len(assessment.items or []), answered_count=0,
        force_reason=((payload.force_reason or "").strip() or None) if payload.force else None,
    )
    db.add(attempt)
    db.flush()
    audit_service.log_access(
        db, family_id=family_id, child_id=child.id, actor_user_id=user.id,
        action="start_assessment", target_type="assessment_attempt", target_id=attempt.id,
        result="ok")
    db.commit()
    db.refresh(attempt)
    return _state(db, attempt, assessment, [])


@router.get("/attempts/{attempt_id}", response_model=AttemptState,
            summary="断点续答：把已经保存的作答还回来")
def get_attempt(
    attempt_id: uuid.UUID,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    family_id, role = context
    _require_answer_role(role)
    attempt = _get_attempt(db, family_id, attempt_id)
    child = _get_child(db, family_id, attempt.child_id)
    _ensure_scope(role, user, child)
    assessment = db.get(Assessment, attempt.assessment_id)
    if assessment is None:
        raise HTTPException(status_code=404, detail="这份卷子已经不在了")
    return _state(db, attempt, assessment, _answers_of(db, attempt.id))


@router.put("/attempts/{attempt_id}/answers/{item_no}", response_model=AttemptState,
            summary="保存一道题的作答（每答一题就存，断网也不丢）")
def save_answer(
    attempt_id: uuid.UUID,
    item_no: int,
    payload: AnswerSave,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    family_id, role = context
    _require_answer_role(role)
    attempt = _get_attempt(db, family_id, attempt_id)
    child = _get_child(db, family_id, attempt.child_id)
    _ensure_scope(role, user, child)
    if attempt.status != "in_progress":
        raise HTTPException(status_code=409, detail="这一轮已经交卷了，不能再改答案")
    assessment = db.get(Assessment, attempt.assessment_id)
    if assessment is None:
        raise HTTPException(status_code=404, detail="这份卷子已经不在了")
    total = len(assessment.items or [])
    if item_no < 1 or item_no > total:
        raise HTTPException(status_code=404, detail="没有这道题")

    answer = db.execute(
        select(AttemptAnswer).where(
            AttemptAnswer.attempt_id == attempt.id, AttemptAnswer.item_no == item_no)
    ).scalars().first()
    if answer is None:
        answer = AttemptAnswer(attempt_id=attempt.id, item_no=item_no, verdict="pending")
        db.add(answer)
    answer.answer_kind = payload.answer_kind
    answer.answer_text = payload.answer_text[:4000]
    attempt.last_activity_at = datetime.now(timezone.utc)
    db.flush()
    attempt.answered_count = db.query(AttemptAnswer).filter(
        AttemptAnswer.attempt_id == attempt.id,
        AttemptAnswer.answer_text != "",
    ).count()
    db.commit()
    return _state(db, attempt, assessment, _answers_of(db, attempt.id))


async def _grade_and_diagnose(db: Session, attempt: AssessmentAttempt,
                              assessment: Assessment) -> dict:
    answers = _answers_of(db, attempt.id)
    items = list(assessment.items or [])
    answers_map = {a.item_no: a.answer_text for a in answers}
    # 全对/全错/空白都能用规则判；没配模型不该卡住一份纯客观卷子。
    # 真需要模型时再取；取不到就留给家长核对（uncertain），但不让交卷 500。
    try:
        provider = get_provider()
    except AIError:
        provider = None
    grades = await grade_items(
        provider, items, answers_map,
        grade=assessment.grade_snapshot, subject=assessment.subject, scope=assessment.scope)

    now = datetime.now(timezone.utc)
    for answer in answers:
        grade = grades.get(answer.item_no) or {
            "verdict": "uncertain", "confidence": 0.0, "error_type": None,
            "reason": "这次没判到这道题，需要家长核对",
        }
        answer.verdict = grade["verdict"]
        answer.confidence = grade.get("confidence")
        answer.error_type = grade.get("error_type")
        answer.reason = grade.get("reason") or ""
        answer.graded_at = now

    attempt.status = "graded"
    attempt.submitted_at = now
    attempt.graded_at = now
    child = db.get(ChildProfile, attempt.child_id)
    name = child.display_name if child else "孩子"
    report = diagnosis.summarise(items, answers, child_name=name)
    changes = diagnosis.apply_knowledge(
        db, attempt=attempt, subject=assessment.subject, items=items, answers=answers)
    report["knowledge_changes"] = changes
    attempt.report = report
    audit_service.log_access(
        db, family_id=attempt.family_id, child_id=attempt.child_id, actor_user_id=None,
        action="grade_assessment", target_type="assessment_attempt", target_id=attempt.id,
        result="ok")
    db.commit()

    # 摸底结果进既有记忆层：模型只提候选，状态一律 pending，等家长审核。
    # 提案失败（没配模型/模型超时/输出坏）**绝不能**把已经完成的阅卷带崩。
    # 账目口径（2026-12-09 主人定）：报告里只存**落库的候选 id**，不存计数快照。
    memory_result = {"proposal_ids": [], "rejected": 0, "error": None}
    try:
        # 三层原则：单次答错只是证据，进不了长期记忆。
        # 只有「跨 ≥2 个作答轮次」且「累积够 3 次」或「状态确实到 stable（两个不同
        # **真实作答判定**都判对）」的知识点才够格；同一轮的复核只是重新判断，不许把
        # 状态多推一档，也不许在后续调用里被拿去凑 stable 的判对轮次（v7）。本轮判不准
        # （uncertain）的题一律不许提候选。
        eligible = memory_service.eligible_for_long_term(changes)
        if not eligible:
            proposals, mem_error = [], None
        else:
            proposals, mem_error = await memory_service.propose_exam_memories_async(
                provider, subject=assessment.subject,
                grade=assessment.grade_snapshot or "",
                stable_points=eligible,
                items=items, answers=answers)
        if mem_error:
            memory_result["error"] = mem_error
        else:
            stored = memory_service.store_exam_proposals(
                db, family_id=attempt.family_id, attempt=attempt,
                proposals=proposals, items=items, answers=answers,
                proposed_by="assessment-memory/ark",
                eligible_points={c["point"] for c in eligible})
            # 记账：只记实际落库的 id。页面展示时按 id 回查，查不到就标「已失效」。
            memory_result["proposal_ids"] = [str(i) for i in stored["saved_ids"]]
            memory_result["rejected"] = len(stored["rejected"])
    except Exception as exc:  # noqa: BLE001 —— 记忆是附加产物，不许反过来卡住交卷
        logger.exception("摸底记忆提案失败：attempt=%s", attempt.id)
        db.rollback()
        memory_result["error"] = "记忆候选生成失败，阅卷结果不受影响"
        memory_result["exception"] = type(exc).__name__
    report["memory_proposals"] = memory_result
    attempt.report = report
    db.commit()
    return report


@router.post("/attempts/{attempt_id}/submit", summary="交卷 → 自动阅卷 → 知识诊断")
async def submit_attempt(
    attempt_id: uuid.UUID,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    family_id, role = context
    _require_answer_role(role)
    attempt = _get_attempt(db, family_id, attempt_id)
    child = _get_child(db, family_id, attempt.child_id)
    _ensure_scope(role, user, child)
    assessment = db.get(Assessment, attempt.assessment_id)
    if assessment is None:
        raise HTTPException(status_code=404, detail="这份卷子已经不在了")
    if attempt.status == "graded":
        report = attempt.report or {}
        return _child_report(attempt, assessment, report)
    if attempt.answered_count == 0:
        raise HTTPException(status_code=400, detail="一道题都还没答，先写一题再交卷吧")

    report = await _grade_and_diagnose(db, attempt, assessment)
    return _child_report(attempt, assessment, report)


@router.post("/attempts/{attempt_id}/abandon", status_code=status.HTTP_204_NO_CONTENT,
             summary="这一轮不做了（下次还能接着做）")
def abandon_attempt(
    attempt_id: uuid.UUID,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    family_id, role = context
    _require_answer_role(role)
    attempt = _get_attempt(db, family_id, attempt_id)
    child = _get_child(db, family_id, attempt.child_id)
    _ensure_scope(role, user, child)
    if attempt.status != "in_progress":
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    attempt.status = "abandoned"
    attempt.last_activity_at = datetime.now(timezone.utc)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------- 家长侧
@router.get("/children/{child_id}/assessments/{assessment_id}/attempts",
            response_model=list[AttemptSummary], summary="这份卷子做过哪几轮")
def list_attempts(
    child_id: uuid.UUID,
    assessment_id: uuid.UUID,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    family_id, role = context
    _require_parent(role)
    child = _get_child(db, family_id, child_id)
    assessment = _get_assessment(db, family_id, assessment_id)
    if assessment.child_id != child.id:
        raise HTTPException(status_code=404, detail="没找到这份摸底卷")
    rows = list(db.execute(
        select(AssessmentAttempt)
        .where(AssessmentAttempt.assessment_id == assessment.id,
               AssessmentAttempt.child_id == child.id)
        .order_by(AssessmentAttempt.started_at.desc())
    ).scalars().all())
    out: list[AttemptSummary] = []
    for row in rows:
        counts = summarise_counts(row.report or {})
        out.append(AttemptSummary(
            id=str(row.id), assessment_id=str(assessment.id), title=assessment.title,
            subject=assessment.subject, status=row.status, kind=row.kind,
            item_count=row.item_count, answered_count=row.answered_count,
            started_at=row.started_at, submitted_at=row.submitted_at, graded_at=row.graded_at,
            **counts))
    return out


@router.get("/attempts/{attempt_id}/report", summary="家长诊断报告（含答案、错因、待确认）")
def attempt_report(
    attempt_id: uuid.UUID,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    family_id, role = context
    _require_parent(role)
    attempt = _get_attempt(db, family_id, attempt_id)
    assessment = db.get(Assessment, attempt.assessment_id)
    if assessment is None:
        raise HTTPException(status_code=404, detail="这份卷子已经不在了")
    answers = _answers_of(db, attempt.id)
    items = list(assessment.items or [])
    if attempt.status != "graded":
        return {
            "attempt": {"id": str(attempt.id), "status": attempt.status, "kind": attempt.kind,
                        "started_at": attempt.started_at.isoformat() if attempt.started_at else "",
                        "answered_count": attempt.answered_count},
            "assessment": {"title": assessment.title, "subject": assessment.subject,
                           "grade": assessment.grade_snapshot, "textbook": assessment.textbook,
                           "scope": assessment.scope, "selfcheck": assessment.selfcheck or {}},
            "graded": False,
            "items": [],
            "memory_proposals": [],
        }
    by_no = {item["no"]: item for item in items}
    rows = []
    answered_nos = set()
    for answer in answers:
        item = by_no.get(answer.item_no, {})
        answered_nos.add(answer.item_no)
        rows.append({
            "no": answer.item_no,
            "point": item.get("point", ""),
            "stem": item.get("stem", ""),
            "kind": item.get("kind", ""),
            "child_answer": answer.answer_text,
            "key": item.get("key", ""),
            "answer": item.get("answer", ""),
            "explanation": item.get("answer") or item.get("hint") or "",
            "rubric": item.get("rubric") or [],
            "verdict": answer.verdict,
            "reviewed_verdict": answer.reviewed_verdict,
            "confidence": answer.confidence,
            "error_type": answer.error_type,
            "reason": answer.reason,
            "needs_review": answer.verdict == "uncertain" and not answer.reviewed_verdict,
        })
    # 没写过的题没有 AttemptAnswer 行；报告里也要逐题列出来，
    # 不能只给一个「没作答 1 题」的计数让孩子/家长猜是哪道。
    for item in items:
        if item.get("no") in answered_nos:
            continue
        rows.append({
            "no": item.get("no"), "point": item.get("point", ""),
            "stem": item.get("stem", ""), "kind": item.get("kind", ""),
            "child_answer": "", "key": item.get("key", ""),
            "answer": item.get("answer", ""),
            "explanation": item.get("answer") or item.get("hint") or "",
            "rubric": item.get("rubric") or [],
            "verdict": "skipped",
            "reviewed_verdict": None, "confidence": 1.0,
            "error_type": None, "reason": "没有作答", "needs_review": False,
        })
    rows.sort(key=lambda row: row["no"])
    child = db.get(ChildProfile, attempt.child_id)
    report = attempt.report or diagnosis.summarise(items, answers,
                                                   child_name=child.display_name if child else "孩子")
    # 旧报告里只有 skipped 计数，没有逐题列表；家长现在打开也要能看见「第 10 题空着」。
    if "unanswered" not in report:
        answered_nos = {a.item_no for a in answers if (a.answer_text or "").strip()}
        unanswered = [
            {"no": item["no"], "point": str(item.get("point") or ""),
             "stem": str(item.get("stem") or "")[:80], "child_answer": ""}
            for item in items if item["no"] not in answered_nos
        ]
        report = {**report, "unanswered": unanswered}
        if unanswered and not any("空着" in s for s in (report.get("next_steps") or [])):
            report["next_steps"] = list(report.get("next_steps") or []) + [
                f"有 {len(unanswered)} 题空着：先问他是没看懂、没时间，还是不想写；别直接当不会。"
            ]
    return {
        "attempt": {"id": str(attempt.id), "status": attempt.status, "kind": attempt.kind,
                    "started_at": attempt.started_at.isoformat() if attempt.started_at else "",
                    "graded_at": attempt.graded_at.isoformat() if attempt.graded_at else "",
                    "force_reason": attempt.force_reason},
        "assessment": {"title": assessment.title, "subject": assessment.subject,
                       "grade": assessment.grade_snapshot, "textbook": assessment.textbook,
                       "scope": assessment.scope, "selfcheck": assessment.selfcheck or {}},
        "graded": True,
        "report": report,
        "items": rows,
        "memory_proposals": _exam_memory_rows(db, attempt),
    }


@router.post("/attempts/{attempt_id}/answers/{item_no}/review", summary="家长核对判不准的题")
def review_answer(
    attempt_id: uuid.UUID,
    item_no: int,
    payload: ReviewRequest,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    family_id, role = context
    _require_parent(role)
    attempt = _get_attempt(db, family_id, attempt_id)
    if attempt.status != "graded":
        raise HTTPException(status_code=409, detail="还没交卷，暂时不用核对")
    # 幂等范围（12-09 主人复核定）：顺序重试靠 `reviewed_verdict` 判 409；并发双击
    # 由这里对作答行加行锁串行化——第二个请求要等第一个提交，再读到 `reviewed_verdict`
    # 后照样 409，不会产生两条 KnowledgeEvent。注意：行锁只在 PostgreSQL 生效
    # （SQLite 测试环境的 FOR UPDATE 被忽略），所以**并发路径没有自动化测试覆盖**；
    # 本批只保证「有锁、顺序幂等可证」，不宣称「并发已实测通过」。
    answer = db.execute(
        select(AttemptAnswer).where(
            AttemptAnswer.attempt_id == attempt.id, AttemptAnswer.item_no == item_no)
        .with_for_update()
    ).scalars().first()
    if answer is None:
        raise HTTPException(status_code=404, detail="这一轮没有这道题")
    if answer.reviewed_verdict:
        raise HTTPException(status_code=409, detail="这道题已经核对过了，不用再来一遍")
    if answer.verdict != "uncertain":
        raise HTTPException(status_code=409, detail="这道题不是「判不准」，不用核对")

    answer.reviewed_verdict = payload.verdict
    answer.reviewed_by_user_id = user.id
    answer.reviewed_at = datetime.now(timezone.utc)
    answer.review_note = (payload.note or "").strip()[:200] or None
    audit_service.log_access(
        db, family_id=family_id, child_id=attempt.child_id, actor_user_id=user.id,
        action="review_attempt_answer", target_type="attempt_answer", target_id=answer.id,
        result="ok")

    assessment = db.get(Assessment, attempt.assessment_id)
    items = list(assessment.items or []) if assessment else []
    # 家长确认之后：知识点状态按「真判定」再走一次（只追加，不改旧轨迹）
    if assessment is not None:
        changes = diagnosis.apply_knowledge(
            db, attempt=attempt, subject=assessment.subject, items=items,
            answers=_answers_of(db, attempt.id), only_item_no=item_no, reviewed=True)
        if changes:
            # 复核改判也要留痕：把这次的状态变化**追加**到账本，旧记录一条不动
            # （12-09 主人定：历史不可被当前分析结果覆盖）；同一条轨迹只记一次。
            _append_knowledge_changes(attempt, changes)
    child = db.get(ChildProfile, attempt.child_id)
    report = diagnosis.summarise(items, _answers_of(db, attempt.id),
                                 child_name=child.display_name if child else "孩子")
    # 重算报告时把「账本」和上一轮的知识点变化原样留住：
    # 一次重新生成不许把候选 id 列表、历史变化抹掉（12-09 主人定：历史不可被覆盖）。
    previous = attempt.report or {}
    for key in ("memory_proposals", "knowledge_changes"):
        if key in previous:
            report[key] = previous[key]
    attempt.report = report
    db.commit()
    return {"ok": True, "verdict": answer.reviewed_verdict, "needs_review":
            sum(1 for row in report.get("pending_confirm", []))}


@router.post("/attempts/{attempt_id}/memory-proposals/{memory_id}/review",
             summary="家长审核摸底记忆候选（通过后才进孩子的长期记忆）")
def review_exam_memory(
    attempt_id: uuid.UUID,
    memory_id: uuid.UUID,
    payload: MemoryReviewRequest,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    family_id, role = context
    _require_parent(role)
    attempt = _get_attempt(db, family_id, attempt_id)
    if attempt.status != "graded":
        raise HTTPException(status_code=409, detail="还没交卷，暂时没有记忆候选")
    try:
        event = memory_service.review_exam_memory(
            db, family_id=family_id, attempt=attempt, memory_id=memory_id,
            decision=payload.decision, reviewer_id=user.id, role=role)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except LookupError:
        raise HTTPException(status_code=404, detail="没找到这条摸底记忆候选")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except memory_service.AuditWriteError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return {"ok": True, "status": event.status}


@router.get("/children/{child_id}/assessment-settings", response_model=AssessmentSettingsOut,
            summary="看这个家庭的摸底冷却设置")
def get_settings(
    child_id: uuid.UUID,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    family_id, role = context
    _require_parent(role)
    _get_child(db, family_id, child_id)
    return AssessmentSettingsOut(cooldown_days=_settings(db, family_id).cooldown_days)


@router.put("/children/{child_id}/assessment-settings", response_model=AssessmentSettingsOut,
            summary="改摸底冷却天数（0 = 不设冷却）")
def put_settings(
    child_id: uuid.UUID,
    payload: AssessmentSettingsIn,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    family_id, role = context
    _require_parent(role)
    _get_child(db, family_id, child_id)
    row = db.get(AssessmentSettings, family_id)
    if row is None:
        row = AssessmentSettings(family_id=family_id, cooldown_days=payload.cooldown_days)
        db.add(row)
    else:
        row.cooldown_days = payload.cooldown_days
    audit_service.log_access(
        db, family_id=family_id, child_id=child_id, actor_user_id=user.id,
        action="update_assessment_settings", target_type="assessment_settings",
        target_id=family_id, result="ok")
    db.commit()
    return AssessmentSettingsOut(cooldown_days=payload.cooldown_days)
