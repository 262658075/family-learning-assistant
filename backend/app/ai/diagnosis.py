"""知识诊断（调研草案 §6、§8）。

不统计「分数」，只回答三个问题：
1. 哪些知识点**站住了**（连对 / 之前弱过这次对了）；
2. 哪些**还要练**，以及卡在哪一类（六种错误原因）；
3. 哪些**判不准**，要家长核一眼（`uncertain` 单独一档）。

掌握状态刻意用 `unknown / weak / learning / stable` 四档，而不是「会/不会」：
一次答对不代表掌握（草案原话），所以答对只把状态往 `learning` 推；
**两个不同作答轮次都判对**才算 `stable`——同一轮的复核只是重新判断，不能把状态往
前推，也不能把某一轮「补」成 stable（v6，2026-12-09 主人定）。而且 stable 只数
**原始作答判定**：复核改判出来的「判对轮次」不算真实表现，不能在后续调用里被拿来
凑第二个轮次（v7，2026-12-09 主人定）。答错直接把状态压回 `weak`，但**历史一条不删**，
全进 `knowledge_events`。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.assessment import Assessment
from app.models.exam import AssessmentAttempt, AttemptAnswer, KnowledgeEvent, KnowledgeState

STATUS_LABELS = {
    "unknown": "还没接触",
    "weak": "还要练",
    "learning": "刚有点起色",
    "stable": "比较稳",
}

# v6（2026-12-09 主人定）：状态台阶必须由**两个不同作答轮次都判对**来证明，
# 不能由「同一轮多道题反复复核」追加的事件条数来证明。
# 同一轮里同一知识点多道题只要有一道判错，这轮就按「错」算——复核某一道题
# 也不能把这一整轮翻成「对」。
STABLE_CORRECT_ATTEMPTS = 2


def _verdict_of(answer: AttemptAnswer) -> str:
    """家长人工确认过的判定优先——人比模型可信。"""
    return answer.reviewed_verdict or answer.verdict


def _attempt_verdicts(history) -> dict:
    """把同一知识点的事件按**真实作答轮次**收拢成一条判定。

    v6（2026-12-09 主人定）：状态台阶看的是「这一轮真实表现怎么样」，
    不是「这一轮留了几条轨迹」。
      - 同一轮只要有一道题判错，这轮就算错（保守：有一道没站稳就不算掌握）；
      - 否则有判对就算对；
      - 全是判不准才算 uncertain。
    复核改判改的是这一轮的判定，不会变出第二个作答轮次。
    """
    merged: dict = {}
    for row in history:
        attempt_id = row.attempt_id
        current = merged.get(attempt_id, "uncertain")
        if row.verdict == "incorrect":
            merged[attempt_id] = "incorrect"
        elif row.verdict == "correct" and current != "incorrect":
            merged[attempt_id] = "correct"
        else:
            merged.setdefault(attempt_id, current)
    return merged


def _direct_attempt_verdicts(db: Session, history, point: str) -> dict:
    """按**原始作答判定**聚合每个真实作答轮次（复核改判不计入）。

    v7（2026-12-09 主人定）：``evidence_correct_attempts`` 可以含复核补出来的
    「判对轮次」，但 ``stable`` 台阶与准入不能拿它当真实表现。复核把 ``uncertain``
    改成 ``correct`` 时只写 ``AttemptAnswer.reviewed_verdict``，原始 ``verdict``
    仍是作答当时的判定；所以真实作答表现直接读 ``verdict``，不看复核结果。

    批次 1 的 ``KnowledgeEvent`` 还没有 ``item_no``（批次 2 落库），这里借
    ``Assessment.items`` 把 ``item_no`` 映射回知识点；映射不到就跳过——
    核不了的轮次不许算成「判对」（失败关闭）。
    """
    attempt_ids = {row.attempt_id for row in history if row.attempt_id is not None}
    if not attempt_ids:
        return {}
    assessment_by_attempt: dict = {}
    assessment_ids: set = set()
    for row in history:
        if row.attempt_id is None or row.assessment_id is None:
            continue
        assessment_by_attempt.setdefault(row.attempt_id, row.assessment_id)
        assessment_ids.add(row.assessment_id)
    point_by_item: dict = {}
    if assessment_ids:
        for assessment_id, items in db.execute(
                select(Assessment.id, Assessment.items).where(
                    Assessment.id.in_(assessment_ids))).all():
            if not isinstance(items, list):
                continue              # 形状不对就核不了，失败关闭
            for item in items:
                if not isinstance(item, dict):
                    continue
                no = item.get("no")
                item_point = str(item.get("point") or "").strip()[:80]
                if no is not None and item_point:
                    point_by_item[(assessment_id, no)] = item_point
    verdicts = {row.attempt_id: "uncertain" for row in history if row.attempt_id is not None}
    if not point_by_item:
        return verdicts
    for answer in db.execute(
            select(AttemptAnswer.attempt_id, AttemptAnswer.item_no,
                   AttemptAnswer.verdict)
            .where(AttemptAnswer.attempt_id.in_(attempt_ids))).all():
        assessment_id = assessment_by_attempt.get(answer.attempt_id)
        item_point = point_by_item.get((assessment_id, answer.item_no))
        if item_point != point:
            continue
        current = verdicts.get(answer.attempt_id, "uncertain")
        if answer.verdict == "incorrect":
            verdicts[answer.attempt_id] = "incorrect"
        elif answer.verdict == "correct" and current != "incorrect":
            verdicts[answer.attempt_id] = "correct"
    return verdicts


def summarise(
    items: list[dict], answers: list[AttemptAnswer], *, child_name: str = "他",
) -> dict:
    """生成给家长看的诊断报告（结构化，前端直接渲染）。"""
    by_no = {item["no"]: item for item in items}
    counts = {"correct": 0, "incorrect": 0, "uncertain": 0, "skipped": 0}
    pending: list[dict] = []
    weak: dict[str, dict] = {}
    solid: dict[str, int] = {}

    for answer in answers:
        verdict = _verdict_of(answer)
        if verdict not in counts:
            verdict = "uncertain"
        if verdict == "skipped":
            continue                       # 空着的题在最后按「题数 - 实际答过」算
        counts[verdict] += 1
        item = by_no.get(answer.item_no, {})
        point = str(item.get("point") or "没标知识点")
        if verdict == "incorrect":
            slot = weak.setdefault(point, {"point": point, "count": 0, "error_type": answer.error_type or "偶然失误",
                                           "samples": []})
            slot["count"] += 1
            if len(slot["samples"]) < 2:
                slot["samples"].append(str(item.get("stem") or "")[:40])
        elif verdict == "correct":
            solid[point] = solid.get(point, 0) + 1
        elif verdict == "uncertain":
            pending.append({
                "no": answer.item_no,
                "stem": str(item.get("stem") or "")[:80],
                "answer": str(item.get("key") or ""),
                "child_answer": answer.answer_text[:80],
                "reason": answer.reason or "判不准，需要看一眼",
                "confidence": answer.confidence,
            })

    weak_points = sorted(weak.values(), key=lambda x: -x["count"])
    # 没作答也是一种信息：孩子可能没看懂题、时间不够，或干脆跳过了。
    # 但它**不是**「不会」，所以不进薄弱点、不动知识点状态；只在报告里逐题标出来。
    answered_nos = {a.item_no for a in answers if (a.answer_text or "").strip()}
    unanswered = [
        {"no": item["no"], "point": str(item.get("point") or ""),
         "stem": str(item.get("stem") or "")[:80], "child_answer": ""}
        for item in items if item["no"] not in answered_nos
    ]
    counts["skipped"] = len(unanswered)
    return {
        "child_name": child_name,
        "counts": counts,
        "weak_points": weak_points,
        "solid_points": [{"point": k, "count": v} for k, v in sorted(solid.items(), key=lambda kv: -kv[1])],
        "pending_confirm": pending,
        "unanswered": unanswered,
        "next_steps": _next_steps(weak_points, counts, child_name),
        "need_parent": bool(pending),
    }


def _next_steps(weak_points: list[dict], counts: dict, child_name: str) -> list[str]:
    steps: list[str] = []
    if weak_points:
        first = weak_points[0]
        steps.append(f"先补「{first['point']}」：这一类卡在{first['error_type']}，别急着往后推新课。")
    if counts["incorrect"] >= 3:
        steps.append("错的题先别一次全讲：挑一道，问他「当时是怎么想的」，让他自己说出卡在哪一步。")
    if counts["uncertain"]:
        steps.append(f"有 {counts['uncertain']} 道我判不准，你在报告里点一下对错，我再按真的来安排。")
    if counts["skipped"]:
        steps.append(f"有 {counts['skipped']} 题空着：先问他是没看懂、没时间，还是不想写；别直接当不会。")
    if counts["correct"] and not counts["incorrect"] and not counts["uncertain"]:
        steps.append("这一轮答对的题隔一周换几道同类的再验一次，别只信这一次。")
    if not steps:
        steps.append("这一轮没看出明显缺口，下一轮摸底可以隔久一点。")
    return steps


# 有效证据（2026-12-09 主人复核定）：只有明确判过「对 / 错」的作答，才能当长期记忆的
# 证据。``uncertain``（判不准）与 ``skipped``（没作答）照样留在轨迹里，但**不贡献**有效
# 证据轮次 / 试卷数 / 次数——「两次作答记录、一次判得准」不能读成「观察了孩子两次」。
# 注意：``knowledge_states.evidence_count`` 这个**列名是历史包袱**——它数的是
# ``KnowledgeEvent`` 轨迹条数（含判不准、含人工复核留痕），**不是实际作答观察次数**。
# v5（2026-12-09 主人定）：报告里的 ``evidence_events`` 才是轨迹条数，
# ``evidence_observed`` 是实际作答观察次数（按 attempt + 知识点去重）。两者都只展示，
# 准入门槛只看 ``evidence_valid``。
EVIDENCE_VERDICTS = ("correct", "incorrect")


def count_effective_evidence(events) -> dict[str, int]:
    """数「有效证据」：只数明确判过对 / 错的轨迹，并按**实际作答**去重。

    2026-12-09 v4（主人复核）定：同一道题的原始判定 + 人工复核是**同一份证据**，
    不是两次观察。轨迹两条都留（历史不可覆盖），但这里按 ``(attempt_id, point)``
    只算一份——``KnowledgeEvent`` 本批还没有 ``item_no`` 列（批次 2 落库），所以
    粒度比 ``(attempt_id, item_no)`` 更粗一档：同一次作答里同一知识点的多道题
    也只算一份。这跟既有口径一致（同一份卷子里的相似题不是独立表现），而且更保守。

    ``attempts`` = 有效轮次（不同 attempt）；``papers`` = 有效试卷；
    ``valid`` = 有效证据份数（长期记忆准入用它）。
    """
    return {
        "attempts": len({event.attempt_id for event in events}),
        "papers": len({event.assessment_id for event in events}),
        "valid": len({(event.attempt_id, event.point) for event in events}),
    }


def apply_knowledge(
    db: Session, *, attempt: AssessmentAttempt, subject: str,
    items: list[dict], answers: list[AttemptAnswer], only_item_no: int | None = None,
    reviewed: bool = False,
) -> list[dict]:
    """把这一轮的判定写进知识点状态 + 轨迹（**只追加，不覆盖历史**）。

    返回这一轮的状态变化，给报告用（例：分数加减法「还要练」→「刚有点起色」）。
    ``reviewed=True`` 表示这是家长复核改判（不是一次新的真实作答）：复核可以让
    状态从 weak 回到 learning，但**不许把状态推到 stable**——stable 是两个不同真实
    作答轮次都判对才配得上的台阶，不能靠同一轮的复核「补」出来。
    **v7 再收紧**：stable 只数原始作答判定（``AttemptAnswer.verdict``），复核补出来的
    「判对轮次」不计入；否则复核会在后续的非复核调用里被间接拿去凑第二个轮次。
    """
    by_no = {item["no"]: item for item in items}
    now = datetime.now(timezone.utc)
    changes: list[dict] = []

    for answer in answers:
        if only_item_no is not None and answer.item_no != only_item_no:
            continue
        verdict = _verdict_of(answer)
        if verdict == "skipped":
            continue                      # 没作答不构成「会不会」的证据
        item = by_no.get(answer.item_no)
        if not item:
            continue
        point = str(item.get("point") or "").strip()[:80]
        if not point:
            continue

        state = db.execute(
            select(KnowledgeState).where(
                KnowledgeState.child_id == attempt.child_id,
                KnowledgeState.subject == subject[:20],
                KnowledgeState.point == point,
            )
        ).scalars().first()
        previous = state.status if state else None
        if state is None:
            state = KnowledgeState(
                child_id=attempt.child_id, subject=subject[:20], point=point,
                status="unknown", evidence_count=0, first_seen_at=now,
            )
            db.add(state)
            db.flush()

        # 旧列：知识事件轨迹条数（含判不准 / 复核留痕）。v6 起**不再参与状态台阶**判断，
        # 只留作历史计数与兼容展示；真实观察次数看下面的 evidence_observed。
        state.evidence_count += 1
        state.last_seen_at = now

        event = KnowledgeEvent(
            child_id=attempt.child_id,
            subject=subject[:20],
            point=point,
            attempt_id=attempt.id,
            assessment_id=attempt.assessment_id,
            verdict=verdict,
            error_type=answer.error_type if verdict == "incorrect" else None,
            note=(answer.reason or "")[:200],
        )
        db.add(event)
        # 证据独立性（2026-12-09 主人定）：**不同 attempt 只是最低门槛，不等于证据独立**。
        # 这里只数两个维度：不同作答轮次 / 不同试卷。它们都只是「计数器」，不许单独
        # 决定长期记忆——「同卷复交」现在仍会被算成 2 轮（已知局限，本批不解决），
        # 但 ``evidence_papers`` 会把这种「轮次 2、试卷 1」的形状在数据里露出来；
        # 日期 / 题型维度等后续批次再补。
        # 计数只算**有效判定**（``EVIDENCE_VERDICTS``）：判不准的那一轮留在轨迹里，
        # 但不算「看过孩子一次」——否则「一次判不准 + 一次答对」会假装成两轮证据。
        # 有效证据再按**实际作答**去重（2026-12-09 v4 主人定）：同一道题的原始判定
        # 和人工复核只算一份，不能因为留了两次痕就当成两次观察。
        db.flush()
        history = db.execute(
            select(
                KnowledgeEvent.attempt_id, KnowledgeEvent.assessment_id,
                KnowledgeEvent.point, KnowledgeEvent.verdict, KnowledgeEvent.error_type,
            ).where(
                KnowledgeEvent.child_id == attempt.child_id,
                KnowledgeEvent.subject == subject[:20],
                KnowledgeEvent.point == point,
            )
        ).all()
        # v5（2026-12-09 主人定）：**轨迹条数 ≠ 实际观察次数**。
        # 复核只是对既有作答的重新判断，会追加一条轨迹，但没有再多观察孩子一次。
        evidence_events = len(history)                                     # 轨迹条数（含判不准 / 复核）
        evidence_observed = len({(row.attempt_id, row.point) for row in history})  # 实际作答观察次数
        evidence = count_effective_evidence(
            [row for row in history if row.verdict in EVIDENCE_VERDICTS])
        # v6（2026-12-09 主人定）：状态台阶按**真实作答轮次**算，不按事件条数算。
        # 同一轮的复核再多，也只是一个 attempt；状态不能因此多跨一档。
        attempt_verdicts = _attempt_verdicts(history)
        current_verdict = attempt_verdicts.get(attempt.id, "uncertain")
        correct_attempts = sum(1 for v in attempt_verdicts.values() if v == "correct")
        # v7（2026-12-09 主人定）：判对轮次还要分两个口径——
        #   correct_attempts：按事件聚合，含复核改判，只给报告看；
        #   stable_attempts：只按原始作答判定，复核补出来的「对」不算真实表现。
        # stable 台阶只认后者，免得复核在后续调用里被拿来凑数。
        direct_verdicts = _direct_attempt_verdicts(db, history, point)
        stable_attempts = sum(1 for v in direct_verdicts.values() if v == "correct")
        if verdict != "uncertain":
            # 判不准的事件只留痕，不再推动状态（复核改判除外：它使这一轮的聚合判定生效）
            if current_verdict == "correct":
                # 一次对（一个轮次）只到 learning；两个不同轮次都判对才 stable。
                # reviewed 复核只许把 weak 拉回 learning，不许补出 stable 台阶。
                if state.status in ("unknown", "weak"):
                    state.status = "learning"
                    state.error_type = None
                elif (state.status == "learning"
                      and stable_attempts >= STABLE_CORRECT_ATTEMPTS
                      and not reviewed):
                    state.status = "stable"
                    state.error_type = None
            elif current_verdict == "incorrect":
                state.status = "weak"
                state.error_type = next(
                    (row.error_type for row in history
                     if row.attempt_id == attempt.id and row.verdict == "incorrect"),
                    None,
                ) or "偶然失误"
        changes.append({
            "point": point,
            "item_no": answer.item_no,               # 复核/追溯都要能定位到题（批次 2 落库）
            "from": previous,
            "to": state.status,
            "label": STATUS_LABELS.get(state.status, state.status),
            "changed": previous != state.status,
            # v5：两个口径分开命名，别再让一个字段同时当「事件数」和「观察次数」。
            "evidence_events": evidence_events,          # 历史轨迹条数（含判不准 / 复核留痕）
            "evidence_observed": evidence_observed,      # 实际作答观察次数（按 attempt+point 去重）
            "evidence_attempts": evidence["attempts"],   # 有效轮次（只数对/错）
            "evidence_papers": evidence["papers"],       # 有效试卷（同一口径）
            "evidence_valid": evidence["valid"],         # 有效证据份数（按作答去重，准入口径）
            "evidence_correct_attempts": correct_attempts,  # v6：按事件聚合后判对的轮次数（含复核）
            "evidence_stable_attempts": stable_attempts,    # v7：只按原始作答判定的判对轮次数
            "verdict": verdict,
            "event_id": str(event.id),               # 幂等键：同一条轨迹不许重复记账
            "error_type": state.error_type,
        })
    return changes
