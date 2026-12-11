"""摸底试卷接口（batch 49）。

三种角色三种命：
- **家长 / 监护人**：生成、看、下载、决定让不让孩子做；
- **协作者 / 孩子自己**：一律没有这个出口——孩子那边"不吐文件"是产品决定，
  所以连 403 之前都不需要区分"存在但没权限"，统一 403 即可（这里没有 404 泄露问题）。
- 下载走 `FileResponse` 之外的一条普通流式响应：文件名带中文，用 RFC 5987 编码。

为什么生成要 20~40 秒还不放在后台任务里
----------------------------------------
家长点「生成」就在等这一份东西，先落到 `draft` 再轮询反而多一层状态机；
模型挂了就直接告诉他「没出成，重试一次」，不写半份残卷进库。
"""
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai.assessment import (
    MIN_ACCEPTABLE_ITEMS,
    build_messages,
    build_selfcheck_messages,
    clamp_item_count,
    normalise_subject,
    parse_result,
    parse_selfcheck,
    render_html,
    render_markdown,
)
from app.ai.base import AIError
from app.ai.router import get_provider
from app.ai.stages import get_stage
from app.api.deps import get_current_user, get_family_context
from app.core.database import get_db
from app.models.assessment import Assessment
from app.models.child import ChildProfile
from app.schemas.assessment import (
    AssessmentActivate,
    AssessmentCreate,
    AssessmentDetail,
    AssessmentResponse,
    summary_of,
    to_detail,
    to_response,
)
from app.services import audit_service

PARENT_ROLES = ("parent", "guardian")

router = APIRouter(prefix="/children/{child_id}/assessments", tags=["摸底试卷"])
detail_router = APIRouter(prefix="/assessments", tags=["摸底试卷"])


def _require_parent(role: str) -> None:
    if role not in PARENT_ROLES:
        raise HTTPException(status_code=403, detail="只有家长或监护人可以出摸底卷")


def _get_child(db: Session, family_id: uuid.UUID, child_id: uuid.UUID) -> ChildProfile:
    child = db.get(ChildProfile, child_id)
    if child is None or child.family_id != family_id or not child.is_active:
        raise HTTPException(status_code=404, detail="没找到这个孩子")
    return child


def _get_assessment(db: Session, family_id: uuid.UUID, assessment_id: uuid.UUID) -> Assessment:
    row = db.get(Assessment, assessment_id)
    if row is None or row.family_id != family_id or row.status == "archived":
        raise HTTPException(status_code=404, detail="没找到这份摸底卷")
    return row


def _stage_label(stage_key: str) -> str:
    stage = get_stage(stage_key)
    return f"{stage.label} · {stage.persona}"


def _child_name(db: Session, row: Assessment) -> str:
    child = db.get(ChildProfile, row.child_id)
    return child.display_name if child else "孩子"


def _filename(row: Assessment, ext: str = "html") -> str:
    grade = (row.grade_snapshot or "").replace("/", "-").strip()
    stamp = row.created_at.strftime("%Y%m%d")
    name = f"摸底卷-{row.subject}-{grade or '未填年级'}-{stamp}.{ext}"
    return name.replace("\\", "-")


@router.post("", response_model=AssessmentDetail, status_code=status.HTTP_201_CREATED,
             summary="给这个孩子生成一份摸底试卷（家长/监护人）")
async def create_assessment(
    child_id: uuid.UUID,
    payload: AssessmentCreate,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """调模型出卷 → 落库为 `draft`（还没让孩子做）。

    - 题数 3~20，默认 12；难度按 基础:中档:提高 ≈ 4:4:2 分布。
    - 模型没按格式吐 JSON / 题不够 → 502，**不写半份残卷**。
    - 家长不点「让孩子做」（activate），孩子的助理就不会提这张卷子。
    """
    family_id, role = context
    _require_parent(role)
    child = _get_child(db, family_id, child_id)

    try:
        subject = normalise_subject(payload.subject)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    item_count = clamp_item_count(payload.item_count)

    provider = get_provider()
    messages = build_messages(
        grade=child.grade, subject=subject, item_count=item_count,
        focus=(payload.focus or "").strip() or None,
        textbook=(payload.textbook or "").strip() or None,
        scope=(payload.scope or "").strip() or None,
        target=payload.target,
    )
    try:
        result = await provider.chat(messages, temperature=0.4, max_tokens=10000)
        if not (result.content or "").strip():
            # 方舟把 reasoning 也算进 max_tokens：偶尔 10000 被思考吃光、content 为空。
            # 只在这时加一次预算重试，别把「模型真吐不出题」也偷偷重试成无限等待。
            result = await provider.chat(messages, temperature=0.4, max_tokens=16000)
        title, items = parse_result(result.content, item_count=item_count)
    except AIError as exc:
        # 密钥没配 / 额度用完 / 超时 / 模型没按格式吐 —— 一律不写半份残卷
        raise HTTPException(status_code=502, detail=f"出卷失败：{exc}") from exc

    # 出完**立刻自检**：超纲题、答案错的题直接剔掉；多解题留但判卷时宽松处理。
    # 自检本身失败（模型抽风）不算出卷失败——题留着，把「没审到」记进 selfcheck。
    selfcheck: dict = {"checked": 0, "dropped": [], "flagged": [], "kept": len(items)}
    try:
        check_messages = build_selfcheck_messages(
            items, grade=child.grade, subject=subject,
            textbook=(payload.textbook or "").strip() or None,
            scope=(payload.scope or "").strip() or None)
        check = await provider.chat(check_messages, temperature=0.1, max_tokens=4000)
        kept, selfcheck = parse_selfcheck(check.content, items)
        if len(kept) >= MIN_ACCEPTABLE_ITEMS:
            items = kept
        else:
            selfcheck["too_few_after_check"] = True
    except AIError as exc:
        selfcheck["error"] = str(exc)[:120]

    if len(items) < MIN_ACCEPTABLE_ITEMS:
        raise HTTPException(
            status_code=502,
            detail=f"自检之后只剩 {len(items)} 道可用的题，请把题数调小或换个知识范围再试",
        )
    content_md = render_markdown(
        title=title, child_name=child.display_name, grade=child.grade, subject=subject,
        items=items, created_at=datetime.now(),
    )

    from app.ai.stages import detect_stage
    row = Assessment(
        family_id=family_id, child_id=child.id, subject=subject, title=title,
        grade_snapshot=child.grade, stage=detect_stage(child.grade),
        item_count=len(items), items=items, content_md=content_md,
        textbook=(payload.textbook or "").strip()[:60] or None,
        scope=(payload.scope or "").strip()[:200] or None,
        target=payload.target, selfcheck=selfcheck,
        status="draft", created_by_user_id=user.id, model_name=getattr(result, "model", None),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return to_detail(row, stage_label=_stage_label(row.stage))


@router.get("", response_model=list[AssessmentResponse],
            summary="这个孩子的摸底卷列表")
def list_assessments(
    child_id: uuid.UUID,
    context: tuple = Depends(get_family_context),
    db: Session = Depends(get_db),
):
    family_id, role = context
    _require_parent(role)
    child = _get_child(db, family_id, child_id)
    rows = db.execute(
        select(Assessment)
        .where(Assessment.child_id == child.id, Assessment.status != "archived")
        .order_by(Assessment.created_at.desc())
    ).scalars().all()
    return [to_response(row, stage_label=_stage_label(row.stage),
                        summary=summary_of(row.items or [])) for row in rows]


@detail_router.get("/{assessment_id}", response_model=AssessmentDetail, summary="看一份摸底卷（含答案）")
def get_assessment(
    assessment_id: uuid.UUID,
    context: tuple = Depends(get_family_context),
    db: Session = Depends(get_db),
):
    family_id, role = context
    _require_parent(role)
    row = _get_assessment(db, family_id, assessment_id)
    return to_detail(row, stage_label=_stage_label(row.stage))


@detail_router.get("/{assessment_id}/download", summary="下载试卷文件（默认打印版 .html，可选 .md）")
def download_assessment(
    assessment_id: uuid.UUID,
    format: str = Query("html", pattern="^(html|md)$"),
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """家长专用。孩子端**没有**这个出口——产品上决定"孩子那边不吐文件"。"""
    family_id, role = context
    _require_parent(role)
    row = _get_assessment(db, family_id, assessment_id)

    audit_service.log_access(
        db, family_id=family_id, child_id=row.child_id, actor_user_id=user.id,
        action="download_assessment", target_type="assessment", target_id=row.id,
        result="ok")
    db.commit()

    from urllib.parse import quote

    if format == "md":
        name = _filename(row, "md")
        return Response(
            content=row.content_md.encode("utf-8"),
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": (
                f"attachment; filename=\"assessment-{str(row.id)[:8]}.md\"; "
                f"filename*=UTF-8''{quote(name)}")},
        )

    # 打印版：双击就在浏览器里打开、直接按 Ctrl+P。文件名同样是中文。
    name = _filename(row, "html")
    html_text = render_html(
        title=row.title,
        child_name=_child_name(db, row),
        grade=row.grade_snapshot,
        subject=row.subject,
        items=row.items or [],
        created_at=row.created_at,
    )
    return Response(
        content=html_text.encode("utf-8"),
        media_type="text/html; charset=utf-8",
        headers={"Content-Disposition": (
            f"attachment; filename=\"assessment-{str(row.id)[:8]}.html\"; "
            f"filename*=UTF-8''{quote(name)}")},
    )


@detail_router.post("/{assessment_id}/activate", response_model=AssessmentDetail,
                    summary="决定让不让孩子做（同一时间只有一份生效）")
def activate_assessment(
    assessment_id: uuid.UUID,
    payload: AssessmentActivate,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    family_id, role = context
    _require_parent(role)
    row = _get_assessment(db, family_id, assessment_id)

    if payload.active:
        # 先把同孩子其它 active 退下去，再开这份（唯一索引只允许一个 active）
        others = db.execute(
            select(Assessment).where(
                Assessment.child_id == row.child_id, Assessment.id != row.id,
                Assessment.status == "active")
        ).scalars().all()
        for other in others:
            other.status = "draft"
            other.activated_at = None
        db.flush()          # 先把「退位」写下去，再让这一份上位（唯一索引的顺序）
        row.status = "active"
        row.activated_at = datetime.now(timezone.utc)
    else:
        if row.status == "active":
            row.status = "draft"
            row.activated_at = None

    audit_service.log_access(
        db, family_id=family_id, child_id=row.child_id, actor_user_id=user.id,
        action="activate_assessment" if payload.active else "deactivate_assessment",
        target_type="assessment", target_id=row.id, result="ok")
    db.commit()
    db.refresh(row)
    return to_detail(row, stage_label=_stage_label(row.stage))


@detail_router.delete("/{assessment_id}/purge", status_code=status.HTTP_204_NO_CONTENT,
                      summary="彻底删除一份摸底卷（题目和作答记录一起删）")
def purge_assessment(
    assessment_id: uuid.UUID,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """真删除：卷子 + 题目（jsonb 跟着走）+ 作答记录。

    `knowledge_events.assessment_id` 是 SET NULL，所以**孩子已经测出来的知识点
    掌握情况会保留**，只断开关联——删卷子不等于抹掉他学过什么。
    """
    family_id, role = context
    _require_parent(role)
    row = _get_assessment(db, family_id, assessment_id)
    child_id = row.child_id
    audit_service.log_access(
        db, family_id=family_id, child_id=child_id, actor_user_id=user.id,
        action="purge_assessment", target_type="assessment", target_id=row.id,
        result="ok")
    db.delete(row)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@detail_router.delete("/{assessment_id}", status_code=status.HTTP_204_NO_CONTENT,
                      summary="收起一份摸底卷（归档，不删数据）")
def archive_assessment(
    assessment_id: uuid.UUID,
    context: tuple = Depends(get_family_context),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    family_id, role = context
    _require_parent(role)
    row = _get_assessment(db, family_id, assessment_id)
    row.status = "archived"
    row.activated_at = None
    row.archived_at = datetime.now(timezone.utc)
    audit_service.log_access(
        db, family_id=family_id, child_id=row.child_id, actor_user_id=user.id,
        action="archive_assessment", target_type="assessment", target_id=row.id,
        result="ok")
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------- 孩子侧读入口
def active_for_child(db: Session, *, child_id: uuid.UUID) -> Assessment | None:
    """孩子的助理看到的那一份：只有家长点了「让他做」的 `active` 卷子。

    `draft`（家长还没决定）和 `archived`（收起了）都不进孩子的提示词——
    这正是「做与不做由家长自己选」在代码里的落点。
    """
    return db.execute(
        select(Assessment).where(
            Assessment.child_id == child_id, Assessment.status == "active")
        .order_by(Assessment.activated_at.desc())
    ).scalars().first()
