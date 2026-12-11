"""记忆服务：提案 → 规则校验 → 存 pending → 读取（只读 accepted）。

铁律（docs/MEMORY-DESIGN.md 已冻结）：
- 模型只产提案，不碰数据库；
- 校验不信模型给的东西：来源消息要真、要同家庭同孩子、引用要真的是原文子串；
- 入库一律 pending，不会自动 accepted；
- rejected / superseded 不删除。
"""
import json
import logging
import re
import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.ai.base import AIError, AIProvider, ChatMessage
from app.ai.diagnosis import EVIDENCE_VERDICTS, STABLE_CORRECT_ATTEMPTS
from app.models.child import ChildProfile
from app.models.conversation import Message
from app.models.exam import AssessmentAttempt, AttemptAnswer
from app.models.memory import MemoryEvent

logger = logging.getLogger(__name__)

CATEGORIES = {"interest", "preference", "goal", "fact"}
MAX_CONTENT = 120
MAX_QUOTE = 500
MAX_PENDING_PER_MESSAGE = 5

# 敏感信息：出现就不许存成记忆
PII_PATTERNS = [
    r"1[3-9]\d{9}",                       # 手机号
    r"\d{17}[\dXx]",                      # 身份证
    r"\d{6,}@\d{4,}",                     # 疑似地址门牌
]
PII_WORDS = ["身份证", "手机号", "银行卡", "微信", "QQ号", "家庭住址", "学校地址"]

# 「一次表达」不算长期偏好：要有这些标记才算
# v1.3（2026-12-05）：加上比较级与转折说法——「其实我更喜欢语文」是明确表态，不算一次性表达。
PREFERENCE_MARKERS = ["一直", "总是", "从来", "每次", "我一直", "我就是", "一直都",
                      "更喜欢", "比较喜欢", "更想", "最想", "偏爱"]

# v1.1：内容里出现对孩子的评价/标签就不入库（PRODUCT.md「不贴标签」）
# v1.2（2026-12-05）：去掉「不行」「差」这类过宽的词——「数学不太行」是孩子对功课的
# 自我描述，不是人格标签，拦掉它会把「记忆纠错」的正常路径一起堵死。
LABEL_WORDS = ["粗心", "笨", "懒", "马虎", "不认真", "不专心", "玻璃心",
               "内向", "孤僻", "叛逆", "多动", "差生", "没救", "没出息",
               # v1.7（2026-12-08）：这几种「能力判决」比「粗心」更毒——
               # 它们会把孩子钉死在某个水平上，还会让助理一开口就想「补课」。
               # 换成具体事实是可以的：「sin/cos/tan 容易记混」能提，「记不住」不能提。
               "基础薄弱", "基础差", "完全不会", "什么都", "记不住", "记不清",
               "记不太清", "学不会", "跟不上", "没救了"]

EXTRACT_PROMPT = """你是一个记忆提案器。你的任务：从孩子这句话里，提取**值得长期记住的候选记忆**。

## 什么值得记（要提出来）
- 正在学什么、学到哪：例「我最近在学三角函数」→ fact：孩子在学三角函数
- 卡在哪：例「通分老是搞错」→ fact：孩子通分容易出错
- 明确的兴趣或偏好：例「我特别喜欢看星星」→ interest：孩子对天文感兴趣
- 明确的目标：例「我想考进篮球队」→ goal：孩子想进篮球队

## 什么不要记（宁可不提）
- 一次性的情绪：「今天好累」「好难啊」「不想写作业」
- 临时状态、寒暄、作业题号、隐私信息
- 对孩子的评价或标签（「粗心」「笨」「懒」）
- 你自己推断出来的性格、天赋、职业倾向

## 判断口径
- **学习主题 + 情绪**同时出现时：只提学习主题，不提情绪。
  例：「我最近在学三角函数，好难」→ 提「孩子在学三角函数」，不提「觉得难」。
- 一次表达不算长期偏好；只有孩子说「一直/总是/更喜欢」这类才提 preference。

## 输出
类别只能是：interest（兴趣）/ preference（偏好）/ goal（目标）/ fact（事实）。
`quote` 必须是【孩子原话里的连续片段】，一字不改；做不到就不提。
`content` 是一句中文陈述，30 字以内。
`confidence` 是 0–1 的小数。
只输出 JSON 数组，不要解释、不要 Markdown 代码块。

示例：
孩子说「我最近在学三角函数，好难」
[{"category":"fact","content":"孩子最近在学三角函数","quote":"我最近在学三角函数","confidence":0.8}]

孩子说「今天好累，不想写作业」
[]
"""

# 摸底记忆提案（batch 51）：和聊天记忆共用一张 `memory_events` 表、同一条
# 「模型只提案 → 家长审核」链路，但证据不是「孩子原话」，而是**这次真实作答**。
# 因此模型只许给「内容 + 题号 + 置信度」，引用由服务端从题干/作答/判定拼出来。
EXAM_MEMORY_PROMPT = """你是一个学习记忆提案器。输入是一次已经阅卷完成的摸底结果。

## 目标
从这次真实作答里，提炼 **0–3 条**值得长期记住、以后讲题时用得上的**学习事实**。

## 可以提
- **只提做错或没作答的**：具体知识点卡在哪、错在哪类步骤（必须能对应到给定题号）
- **同一个知识点只提一条**，别用换说法重复提同一件事

## 不要提
- 分数、排名、正确率、题量、用时
- 对孩子的评价或标签（「粗心」「笨」「不认真」）
- 性格、天赋、职业倾向这类推断
- 一次性的情绪（「今天很累」）
- 没有对应题号的泛泛而谈

## 输出
只输出 JSON 数组，不要解释、不要 Markdown 代码块。每条：
- `category`：只能是 `fact`
- `content`：一句中文陈述，2–120 字，说「哪一步/哪个概念还不稳」或「哪一点已经稳了」
- `item_no`：这条依据的题目编号（必须是输入里出现过的题号）
- `confidence`：0–1 的小数

没有值得记的就输出 `[]`。

**全部答对时输出 `[]`**——他已经会了，不需要记。
只有作答记录里有做错或没作答的题时，才提 1–3 条，指向最有代表性的那几道。

示例：
[{"category":"fact","content":"分数意义还不稳，容易把分子和分母看反","item_no":3,"confidence":0.82}]
"""


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def _has_pii(text: str) -> bool:
    if any(w in text for w in PII_WORDS):
        return True
    return any(re.search(p, text) for p in PII_PATTERNS)


def _dedupe_proposals(items: list[dict]) -> list[dict]:
    """同一道题的候选只留第一条——模型常换个说法把同一件事提两遍。"""
    seen: set[int] = set()
    out: list[dict] = []
    for p in items:
        try:
            no = int(p.get("item_no"))
        except (TypeError, ValueError):
            out.append(p)
            continue
        if no in seen:
            continue
        seen.add(no)
        out.append(p)
    return out


def parse_proposals(raw: str) -> list[dict]:
    """把模型输出解析成提案列表。解析不出来就当没有提案，但**必须留日志**——
    静默吞掉会让「模型开始乱输出」这种故障完全看不见。
    """
    if not raw:
        return []
    text = raw.strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
    start, end = text.find("["), text.rfind("]")
    if start == -1 or end == -1 or end <= start:
        logger.warning("记忆提案解析失败：找不到 JSON 数组，原始输出前 200 字：%r", raw[:200])
        return []
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError as exc:
        logger.warning("记忆提案解析失败（%s），原始输出前 200 字：%r", exc, raw[:200])
        return []
    if not isinstance(data, list):
        logger.warning("记忆提案格式不对：顶层不是数组，原始输出前 200 字：%r", raw[:200])
        return []
    cleaned = [d for d in data if isinstance(d, dict)]
    if len(cleaned) != len(data):
        logger.warning("记忆提案里有 %d 条不是对象，已跳过", len(data) - len(cleaned))
    return cleaned


def validate_proposal(db: Session, *, family_id: uuid.UUID, child: ChildProfile,
                      source: Message, proposal: dict) -> tuple[bool, str]:
    """规则引擎。返回 (能不能入库, 不能的原因)。"""
    if source is None:
        return False, "来源消息不存在"
    if source.family_id != family_id or source.child_id != child.id:
        return False, "来源消息不属于这个家庭/这个孩子"

    category = str(proposal.get("category", "")).strip().lower()
    if category not in CATEGORIES:
        return False, f"类别不合法：{category or '空'}"

    content = str(proposal.get("content", "")).strip()
    if not (2 <= len(content) <= MAX_CONTENT):
        return False, "内容长度不合适"

    quote = str(proposal.get("quote", "")).strip()
    if not quote or len(quote) > MAX_QUOTE:
        return False, "缺少原文引用"
    # 证据必须是原文子串——模型不能改写证据
    if quote not in source.content:
        return False, "原文引用对不上（疑似改写证据）"

    if _has_pii(content) or _has_pii(quote):
        return False, "含敏感信息"

    # v1.1：不把对孩子的评价固化成记忆（记事实，不记标签）
    hit = [w for w in LABEL_WORDS if w in content]
    if hit:
        return False, f"含对孩子的评价/标签（{hit[0]}）——请记事实，不记评价"

    if category == "preference" and not any(m in source.content for m in PREFERENCE_MARKERS):
        return False, "一次表达不当长期偏好（缺少「一直/总是」这类标记）"

    raw_conf = proposal.get("confidence", None)
    if raw_conf is not None:
        try:
            conf = float(raw_conf)
        except (TypeError, ValueError):
            return False, "置信度不是数字"
        if not (0 <= conf <= 1):
            return False, "置信度超出 0–1"

    return True, ""


def extract_proposals(provider: AIProvider, source: Message) -> tuple[list[dict], str | None]:
    """让模型提提案。异步调用由上层 await；这里给同步版本给测试和后台任务用。"""
    raise NotImplementedError("用 extract_proposals_async")


async def extract_proposals_async(provider: AIProvider, source: Message) -> tuple[list[dict], str | None]:
    messages = [
        ChatMessage(role="system", content=EXTRACT_PROMPT),
        ChatMessage(role="user", content=f"孩子说：{source.content}"),
    ]
    try:
        result = await provider.chat(messages, temperature=0.2, max_tokens=500)
    except AIError as exc:
        return [], str(exc)
    return parse_proposals(result.content), None


def store_proposals(db: Session, *, family_id: uuid.UUID, child: ChildProfile,
                    source: Message, proposals: list[dict],
                    proposed_by: str) -> dict:
    """逐条校验并入库（pending）。返回统计与拒收原因，全部可追溯。

    每条用 **SAVEPOINT** 单独兜底：某一条撞唯一约束，只回滚这一条，
    不能连累同一批次里已经写进去的其他条（这是 v1 的 bug，2026-12-05 修）。
    """
    saved, rejected = [], []
    for proposal in proposals[:MAX_PENDING_PER_MESSAGE]:
        ok, reason = validate_proposal(db, family_id=family_id, child=child,
                                       source=source, proposal=proposal)
        if not ok:
            rejected.append({"proposal": proposal, "reason": reason})
            continue
        event = MemoryEvent(
            family_id=family_id, child_id=child.id,
            category=str(proposal["category"]).strip().lower(),
            content=str(proposal["content"]).strip(),
            source_message_id=source.id,
            source_quote=str(proposal["quote"]).strip(),
            confidence=proposal.get("confidence"),
            provenance_type="model",
            status="pending",
            proposed_by=proposed_by,
        )
        try:
            with db.begin_nested():       # SAVEPOINT：只回滚这一条
                db.add(event)
                db.flush()
        except IntegrityError:
            # savepoint 回滚后这个实例通常已被踢出 Session，别再硬 expunge
            if event in db:
                db.expunge(event)
            rejected.append({"proposal": proposal, "reason": "重复提案（同一条消息里已有同样的记忆）"})
            continue
        saved.append(event)
    db.commit()
    return {"saved": saved, "rejected": rejected}


# ---------------------------------------------------------------- 摸底记忆（batch 51）

MAX_EXAM_PROPOSALS = 3

VERDICT_LABELS = {
    "correct": "正确", "incorrect": "错误", "skipped": "没作答", "uncertain": "拿不准",
}


def build_exam_memory_messages(*, subject: str, grade: str,
                               stable_points: list[dict], items: list[dict],
                               answers: list[AttemptAnswer]) -> list[ChatMessage]:
    """把「已经反复验证过的知识点状态」压成输入（不是这次错了几道题）。"""
    by_no = {item.get("no"): item for item in items}
    lines = [
        f"科目：{subject or '没说'}；年级：{grade or '没说'}。",
        "",
        "【已经反复验证过的知识点】（次数 = 实际作答过几轮；同一轮的复核不重复计数）",
    ]
    if stable_points:
        for sp in stable_points[:6]:
            # v5（主人定）：只报**实际作答观察次数**；不能把复核留痕的轨迹条数说成观察次数。
            ev = sp.get("evidence_observed") or 0
            changed = "这次状态变了" if sp.get("changed") else "状态没变"
            lines.append(f"- {sp.get('point') or ''}：当前「{sp.get('label') or sp.get('to') or '未知'}」，"
                         f"已作答 {ev} 次，{changed}"
                         + (f"，错因 {sp.get('error_type')}" if sp.get("error_type") else ""))
    else:
        lines.append("- 暂无。")

    lines += ["", "【作答记录】"]
    for answer in answers[:10]:
        item = by_no.get(answer.item_no, {})
        tag = " · ".join(str(x) for x in (
            item.get("kind"), item.get("level"), item.get("point")) if x)
        verdict = VERDICT_LABELS.get(answer.verdict, answer.verdict or "未判")
        child_answer = (answer.answer_text or "").strip()[:120] or "（空）"
        stem = (item.get("stem") or "").strip()[:160]
        lines.append(f"- 第{answer.item_no}题"
                     + (f"（{tag}）" if tag else "")
                     + f"：{stem}｜判定：{verdict}｜孩子作答：{child_answer}")
    lines += [
        "",
        "只针对上面【已经反复验证过的知识点】提候选，凭据用对应的题号；",
        "单次答错不算结论，别把某一道题的对错说成孩子的长期特点。",
        "没有够格的就输出 []。",
    ]
    return [
        ChatMessage(role="system", content=EXAM_MEMORY_PROMPT),
        ChatMessage(role="user", content="\n".join(lines)),
    ]


MEMORY_EVIDENCE_MIN = 3   # 同一知识点至少这么多次证据，才配进长期记忆
# 证据独立性（2026-12-09 主人拍板）：次数不等于证据。同一份卷子里的 3 道相似题
# 只是 1 次学习表现，所以还要跨 ≥2 个**不同作答轮次**才够格。
# **注意：不同 attempt ≠ 证据独立。** 同一份卷子重复提交也会产生不同 attempt_id，
# 仍会被算成 2 轮——这是本批保留的**最低门槛**，不是「已经解决了证据独立性」。
# ``evidence_papers``（不同试卷数）只做展示与后续判据，不参与本次准入。
# 两者都**只数有效判定**（``diagnosis.EVIDENCE_VERDICTS``）：判不准的那一轮留着，
# 但不算轮次、不算试卷——「有两次作答记录，不代表有两次能定论的表现」。
# 不同试卷 / 日期 / 题型维度等后续批次再补——长期记忆升级**不许只看轨迹条数**
# （v5：``evidence_events`` 是轨迹条数、``evidence_observed`` 是实际作答观察次数，
# 两者都只展示；准入只看按作答去重的 ``evidence_valid``）。
# v7（2026-12-09 主人定）：状态台阶准入必须由 ``evidence_stable_attempts`` 证明——
# **只数原始作答判定形成的判对轮次**，复核改判补出来的「对」不算。v6 的
# ``evidence_correct_attempts``（按事件聚合，含复核）仍留给报告，不参与准入；否则复核
# 虽然当场推不动 stable，却能在后续真实作答/重试时被间接拿去凑第二个判对轮次。
MEMORY_MIN_DISTINCT_ATTEMPTS = 2
# 准入失败关闭（2026-12-09 主人定）：只有明确的「对 / 错」才放行。
# 缺判定、未知判定、uncertain、skipped 一律不放行——以后新增调用路径也绕不开这道门。
# **单一来源**（v4 主人定）：直接引用 ``diagnosis.EVIDENCE_VERDICTS``，不再各写一份，
# 避免「统计有效证据」和「准入有效判定」两处未来分叉。
MEMORY_ADMIT_VERDICTS = EVIDENCE_VERDICTS


def eligible_for_long_term(changes: list[dict]) -> list[dict]:
    """从这一轮的知识点变化里，挑出「够格进长期记忆」的。

    首批原则（2026-12-08 主人定；2026-12-09 复核补有效证据口径）：
      1. 原始记录  attempt_answers —— 证据，可追溯
      2. 学习状态  knowledge_states —— 分析结果，可更新可纠正
      3. 长期记忆  memory_events   —— 对孩子的认识

    **单次答错只是个证据，不是认识。** 要够格，必须同时满足：

    - 判定是明确的对 / 错（``MEMORY_ADMIT_VERDICTS``）——**失败关闭**：缺判定、
      未知判定、``uncertain``（判不准 = 系统不知道）都不许变成对孩子的判断；
    - 这个知识点已经跨 ≥2 个**有效**作答轮次（``evidence_attempts``：只数明确判过
      对/错的轮次）——判不准的那一轮留在轨迹里，但不凑这个门槛，也不凑试卷数；
    - 外加「有效证据够 ``MEMORY_EVIDENCE_MIN`` 次」或「状态确实站到 ``stable``」。
      ``evidence_valid`` 只数有效判定，并**按实际作答去重**（v4）：同一道题的原始
      判定 + 人工复核只算一份，不能因为留了两次痕就当成两次观察。
      ``evidence_events``（轨迹条数，含判不准与复核）和 ``evidence_observed``（实际
      作答观察次数，按 attempt+point 去重）**都只展示、都不参与准入**（v5）——否则
      「一次判不准 + 一次答对」或「一次作答 + 一次复核」都会假装成多次证据。
      ``stable`` 这条捷径（v7）必须同时满足：``to == "stable"``，且
      ``evidence_stable_attempts >= STABLE_CORRECT_ATTEMPTS``——**只按原始作答判定**
      聚合后判对的轮次数。复核把 ``uncertain`` 改成 ``correct`` 只改变这一轮的当前
      判定，不会给 ``evidence_stable_attempts`` 加一；因此复核既不能当场推 stable，
      也不能在后续非复核调用里被间接拿去凑第二个轮次。v6 的
      ``evidence_correct_attempts`` 含复核改判，只给报告看，**不再参与准入**。
      光有 ``changed=True`` 的 learning 台阶也不再放行（旧口径正是复核间接推动准入
      的缺口）。

    首次作答（``from is None``）**不再**等于跨台阶——旧判据让第一次见到的知识点
    一答就够格，实测每份 3 题练习都产出 3 条候选，已按 2026-12-09 主人口径删掉。
    """
    out = []
    for c in changes:
        verdict = str(c.get("verdict") or "").strip()
        if verdict not in MEMORY_ADMIT_VERDICTS:
            continue
        evidence = int(c.get("evidence_valid") or 0)      # 有效证据次数（不含判不准）
        independent = int(c.get("evidence_attempts") or 0)
        if independent < MEMORY_MIN_DISTINCT_ATTEMPTS:
            continue
        enough = evidence >= MEMORY_EVIDENCE_MIN
        stable_attempts = int(c.get("evidence_stable_attempts") or 0)
        stepped = (
            bool(c.get("changed"))
            and c.get("to") == "stable"
            and c.get("from") in ("unknown", "weak", "learning")
            and stable_attempts >= STABLE_CORRECT_ATTEMPTS
        )
        if enough or stepped:
            out.append(c)
    return out


async def propose_exam_memories_async(provider: AIProvider | None, *, subject: str,
                                      grade: str, stable_points: list[dict],
                                      items: list[dict],
                                      answers: list[AttemptAnswer]) -> tuple[list[dict], str | None]:
    """让模型提摸底记忆候选；模型不可用返回空列表 + 中文原因，不阻断交卷。"""
    if provider is None:
        return [], "没配置模型，未生成记忆候选"
    messages = build_exam_memory_messages(
        subject=subject, grade=grade, stable_points=stable_points, items=items, answers=answers)
    try:
        # 火山方舟的 reasoning token 也算在 max_tokens 里：给 600/2000 时模型把额度
        # 全花在思考上，content 直接是空串，看起来像「没有值得记的」。4000 起步，
        # 偶尔一次仍会被思考吃光，空串时再给一次更大的预算重试。
        result = await provider.chat(messages, temperature=0.2, max_tokens=4000)
        if not (result.content or "").strip():
            result = await provider.chat(messages, temperature=0.2, max_tokens=8000)
    except AIError as exc:
        return [], str(exc)
    return parse_proposals(result.content), None


def _exam_quote(item: dict, answer: AttemptAnswer | None) -> str:
    """证据由服务端拼：题干 + 孩子真实作答 + 判定，模型不能改写。

    空白题（没有 AttemptAnswer 行）只会显示「没作答」；而且它**不许**成为候选
    （见 ``validate_exam_proposal``），这里只是兜底文案。
    """
    point = (item.get("point") or "").strip()
    stem = (item.get("stem") or "").strip()[:160]
    child_answer = (answer.answer_text or "").strip()[:120] if answer else ""
    verdict = VERDICT_LABELS.get(answer.verdict, answer.verdict or "未判") if answer else "没作答"
    text = f"第{item.get('no')}题"
    if point:
        text += f"（{point}）"
    text += f"：{stem}｜孩子作答：{child_answer or '（空）'}｜判定：{verdict}"
    return text[:MAX_QUOTE]


def validate_exam_proposal(*, proposal: dict,
                           items_by_no: dict[int, dict],
                           answers_by_no: dict[int, AttemptAnswer] | None = None,
                           eligible_points: set[str] | None) -> tuple[bool, str]:
    """摸底提案的规则：只能记「学习事实」，必须能落到一道真实题目上。

    12-09 新增三道硬闸（主人定）：
    - 只有「攒够独立证据」的知识点能上桌（``eligible_points``）——**必填**（v4）：
      没有默认值，传 ``None`` 也按「核不了」直接拒，不许跳过知识点准入；
    - 本轮判不准（``uncertain``）的题**一律不许**成为对孩子的判断；
    - **空白题**（没有 AttemptAnswer 行）同样不许成为能力评价——它只能进诊断报告，
      不能变成「对孩子会不会」的判断。没传作答记录（``answers_by_no=None``）时按
      失败关闭处理：核不了就不放行。
    """
    category = str(proposal.get("category", "")).strip().lower()
    if category != "fact":
        return False, "摸底只能提学习事实（category=fact）"

    content = str(proposal.get("content", "")).strip()
    if not (2 <= len(content) <= MAX_CONTENT):
        return False, "内容长度不合适"

    raw_no = proposal.get("item_no")
    try:
        item_no = int(raw_no)
    except (TypeError, ValueError):
        return False, "缺少可核对的题号"
    if item_no not in items_by_no:
        return False, f"题号 {item_no} 不在这次作答里"

    item = items_by_no[item_no]
    # 失败关闭（2026-12-09 v4 主人定）：``eligible_points`` 是**必填**参数，传 ``None``
    # 也不许当成「不检查知识点」——核不了这个知识点有没有攒够独立证据，就不提候选。
    # 要提候选就必须显式给出一份「够格的知识点集合」（可以是空集合）。
    if eligible_points is None:
        return False, "没有知识点准入结果，核不了，不能提候选"
    point = str(item.get("point") or "").strip()
    if point not in eligible_points:
        return False, f"「{point or '未标知识点'}」还没攒够独立证据，不能提候选"

    if _has_pii(content):
        return False, "含敏感信息"
    hit = [w for w in LABEL_WORDS if w in content]
    if hit:
        return False, f"含对孩子的评价/标签（{hit[0]}）——请记事实，不记评价"

    raw_conf = proposal.get("confidence")
    if raw_conf is not None:
        try:
            conf = float(raw_conf)
        except (TypeError, ValueError):
            return False, "置信度不是数字"
        if not (0 <= conf <= 1):
            return False, "置信度超出 0–1"

    # 判定闸门放最后：内容/格式问题先给更具体的原因，判定问题放最后兜底。
    # 失败关闭：核不了、判不准、空白——一律不许形成对孩子的判断。
    if answers_by_no is None:
        return False, "没有作答记录可核对，不能提候选"
    answer = answers_by_no.get(item_no)
    if answer is None:
        return False, "这道题是空白作答（没有作答记录），不能当成对孩子的判断"
    effective = answer.reviewed_verdict or answer.verdict
    if effective == "uncertain":
        return False, "这道题判不准（uncertain），不能当成对孩子的判断"
    if effective not in MEMORY_ADMIT_VERDICTS:
        return False, f"判定「{effective}」不是确定的对/错，不能当成对孩子的判断"

    return True, ""


def store_exam_proposals(db: Session, *, family_id: uuid.UUID, attempt: AssessmentAttempt,
                         proposals: list[dict], items: list[dict],
                         answers: list[AttemptAnswer], proposed_by: str,
                         eligible_points: set[str] | None) -> dict:
    """逐条校验并入库（一律 pending）。某一条撞唯一约束只回滚它自己。

    返回值带 ``saved_ids``：报告里只记 id 列表，**不记计数快照**——
    账面与库不一致时，页面必须能靠回查显示「已失效」，而不是拿个数字假装成功。
    """
    if attempt.family_id != family_id:
        raise ValueError("作答不属于这个家庭")
    if attempt.status != "graded":
        raise ValueError("还没阅卷，不能提记忆候选")

    items_by_no = {int(item["no"]): item for item in items if item.get("no") is not None}
    answers_by_no = {a.item_no: a for a in answers}
    saved, rejected = [], []
    seen_item_no: set[int] = set()   # 同一道题只留第一条（模型常换说法重复提）
    # 被拒的候选不占「最多 3 条」的名额；只看前 6 条，防止模型长篇跑偏。
    for proposal in proposals[:MAX_EXAM_PROPOSALS * 2]:
        if len(saved) >= MAX_EXAM_PROPOSALS:
            break
        ok, reason = validate_exam_proposal(
            proposal=proposal, items_by_no=items_by_no,
            answers_by_no=answers_by_no, eligible_points=eligible_points)
        if not ok:
            rejected.append({"proposal": proposal, "reason": reason})
            continue

        item_no = int(proposal["item_no"])
        if item_no in seen_item_no:
            rejected.append({"proposal": proposal, "reason": "同一道题已经提过一条"})
            continue
        content = str(proposal["content"]).strip()
        category = "fact"
        existing = db.query(MemoryEvent).filter(
            MemoryEvent.source_attempt_id == attempt.id,
            MemoryEvent.category == category,
            MemoryEvent.content == content).first()
        if existing is not None:
            rejected.append({"proposal": proposal, "reason": "这一轮已经提过同样的记忆"})
            continue

        raw_conf = proposal.get("confidence")
        event = MemoryEvent(
            family_id=family_id, child_id=attempt.child_id,
            category=category, content=content,
            source_message_id=None,
            source_attempt_id=attempt.id,
            source_item_no=item_no,
            source_quote=_exam_quote(items_by_no[item_no], answers_by_no.get(item_no)),
            confidence=float(raw_conf) if raw_conf is not None else None,
            provenance_type="model",
            status="pending",
            proposed_by=proposed_by,
        )
        try:
            with db.begin_nested():
                db.add(event)
                db.flush()
        except IntegrityError:
            if event in db:
                db.expunge(event)
            rejected.append({"proposal": proposal, "reason": "这一轮已经提过同样的记忆"})
            continue
        seen_item_no.add(item_no)   # 同一道题只收第一条
        saved.append(event)

    db.commit()
    return {"saved": saved,
            "saved_ids": [event.id for event in saved],
            "rejected": rejected}


def review_exam_memory(db: Session, *, family_id: uuid.UUID, attempt: AssessmentAttempt,
                       memory_id: uuid.UUID, decision: str, reviewer_id: uuid.UUID,
                       role: str) -> MemoryEvent:
    """家长审核摸底候选。和聊天记忆审核的区别只在权限来源：

    - 聊天记忆要求显式的 `review_memory` 授权（MEMORY-DESIGN 定的产品原则）；
    - 摸底候选由家长/监护人按角色审（和「核对判不准的题」同一条路径），
      因为这是家长自己发起、自己看得见的摸底结果，不涉及偷看聊天。

    状态机、并发、审计和聊天记忆完全一致：只允许 pending→accepted/rejected，
    原子 UPDATE，审计写不进去就整体回滚。
    """
    from datetime import datetime, timezone

    if role not in REVIEW_ROLES:
        raise PermissionError("只有家长/监护人能审核摸底记忆")
    if decision not in ("accept", "reject"):
        raise ValueError("决定只能是 accept 或 reject")

    event = db.get(MemoryEvent, memory_id)
    if (event is None or event.family_id != family_id
            or event.child_id != attempt.child_id
            or event.source_attempt_id != attempt.id):
        raise LookupError("没找到这条摸底记忆候选")
    if event.status != "pending":
        raise ValueError(f"这条记忆已经是 {event.status}，不能再审核")

    new_status = "accepted" if decision == "accept" else "rejected"
    changed = (db.query(MemoryEvent)
               .filter(MemoryEvent.id == memory_id,
                       MemoryEvent.family_id == family_id,
                       MemoryEvent.source_attempt_id == attempt.id,
                       MemoryEvent.status == "pending")
               .update({"status": new_status,
                        "reviewed_at": datetime.now(timezone.utc),
                        "reviewed_by": reviewer_id},
                       synchronize_session=False))
    if changed != 1:
        db.rollback()
        raise ValueError("这条记忆刚被别人审核过，请刷新再看")
    _audit_memory_change(db, family_id=family_id, child_id=attempt.child_id,
                         actor_user_id=reviewer_id, action="review_memory",
                         target_id=memory_id, basis="assessment")
    db.refresh(event)
    return event


ALLOWED_MEMORY_STATUSES = ("pending", "accepted", "rejected", "superseded")


def list_memories(db: Session, *, child: ChildProfile,
                  status: str = "accepted") -> list[MemoryEvent]:
    """默认只返回 accepted——服务层自己就是安全边界，不靠调用方传参。

    列表也按 family_id 过滤（纵深防御），并且拒绝未知状态，
    避免「传个怪值就等于查全部」这种绕过。
    """
    if status not in ALLOWED_MEMORY_STATUSES:
        raise ValueError(f"不支持的记忆状态：{status}")
    query = (db.query(MemoryEvent)
             .filter(MemoryEvent.child_id == child.id,
                     MemoryEvent.family_id == child.family_id,
                     MemoryEvent.status == status))
    return query.order_by(MemoryEvent.created_at.desc()).all()


REVIEW_ROLES = ("parent", "guardian")


class AuditWriteError(RuntimeError):
    """写审计失败：本次改动必须整体回滚（失败关闭）。

    审核/纠正改的是孩子的长期记忆，和读聊天一样要留痕。
    留痕写不进去就不能让它生效——否则会出现「记忆被改了，却查不到是谁改的」。
    """


def _audit_memory_change(db: Session, *, family_id, child_id, actor_user_id,
                         action: str, target_id, basis: str | None,
                         result: str = "success") -> None:
    """审计和业务改动在**同一个事务**里提交；审计写不进去就整体回滚。

    顺序是硬约束：必须先写审计、再 commit。反过来（先提交业务再补审计）一旦审计失败，
    记忆已经改了、痕迹却丢了，事后无法补救。
    """
    from app.services import audit_service

    try:
        audit_service.log_access(
            db, family_id=family_id, child_id=child_id, actor_user_id=actor_user_id,
            action=action, target_type="memory", target_id=target_id,
            basis=basis, result=result,
        )
        db.commit()
    except Exception as exc:
        db.rollback()
        raise AuditWriteError("审计没写进去，这次操作已整体回滚") from exc


def review_memory(db: Session, *, family_id: uuid.UUID, memory_id: uuid.UUID,
                  decision: str, reviewer_id: uuid.UUID) -> MemoryEvent:
    """家长/监护人审核。**权限、状态机、并发三件事都在这一层保证**：

    1. 审核人必须是本家庭的家长/监护人（不看 API 层有没有先查过）；
    2. 只允许 pending → accepted/rejected，用**带条件的原子 UPDATE**，
       两个并发请求只有一个能把状态改掉（后到的拿到 0 行，报冲突）；
    3. rejected 不删除，保留可追溯。
    """
    from datetime import datetime, timezone
    from app.services import access_service

    if decision not in ("accept", "reject"):
        raise ValueError("决定只能是 accept 或 reject")

    event = db.get(MemoryEvent, memory_id)
    if event is None or event.family_id != family_id:
        raise LookupError("没找到这条记忆")

    # 审核权不再是「角色」，而是这个孩子身上的 review_memory 授权（v1.7）；
    # 家长默认没有这项，必须在授权界面显式勾上——这是产品原则，不是漏洞。
    if not access_service.has_permission(
        db, family_id=family_id, child_id=event.child_id,
        user_id=reviewer_id, permission="review_memory",
    ):
        # 被拒也要留痕（和读聊天同一口径）；留痕写不进去同样算失败关闭
        _audit_memory_change(db, family_id=family_id, child_id=event.child_id,
                             actor_user_id=reviewer_id, action="review_memory",
                             target_id=memory_id, basis=None, result="denied")
        raise PermissionError("没有审核这个孩子记忆的权限")
    basis = access_service.permission_basis(
        db, family_id=family_id, child_id=event.child_id,
        user_id=reviewer_id, permission="review_memory",
    )

    if event.status != "pending":
        raise ValueError(f"这条记忆已经是 {event.status}，不能再审核")

    new_status = "accepted" if decision == "accept" else "rejected"
    changed = (db.query(MemoryEvent)
               .filter(MemoryEvent.id == memory_id,
                       MemoryEvent.family_id == family_id,
                       MemoryEvent.status == "pending")
               .update({"status": new_status,
                        "reviewed_at": datetime.now(timezone.utc),
                        "reviewed_by": reviewer_id},
                       synchronize_session=False))
    if changed != 1:
        # 并发：别人先改了——先回滚再报，不留半截事务
        db.rollback()
        raise ValueError("这条记忆刚被别人审核过，请刷新再看")
    # 审计和状态变更同一个事务提交：审计写不进去，审核就不生效
    _audit_memory_change(db, family_id=family_id, child_id=event.child_id,
                         actor_user_id=reviewer_id, action="review_memory",
                         target_id=memory_id, basis=basis)
    db.refresh(event)
    return event


def accepted_memories(db: Session, *, child: ChildProfile, limit: int = 10) -> list[dict]:
    """给聊天用的读取：只读 accepted，且必须带来源（日期 + 证据片段）。

    来源有两种：聊天消息（source_message_id）和摸底作答（source_attempt_id）。
    除了 child_id，**还按 family_id 再过滤一次**——纵深防御：
    正常情况下不可能出现跨家庭的行，但读取层不该只依赖写入层的正确性。
    """
    rows = (db.query(MemoryEvent)
            .filter(MemoryEvent.child_id == child.id,
                    MemoryEvent.family_id == child.family_id,
                    MemoryEvent.status == "accepted")
            .order_by(MemoryEvent.created_at.desc())
            .limit(limit).all())

    message_ids = [e.source_message_id for e in rows if e.source_message_id]
    attempt_ids = [e.source_attempt_id for e in rows if e.source_attempt_id]
    messages = {}
    if message_ids:
        messages = {m.id: m for m in db.query(Message).filter(Message.id.in_(message_ids)).all()}
    attempts = {}
    if attempt_ids:
        attempts = {a.id: a for a in db.query(AssessmentAttempt)
                    .filter(AssessmentAttempt.id.in_(attempt_ids)).all()}

    out = []
    for event in rows:
        if event.source_message_id:
            message = messages.get(event.source_message_id)
            when = message.created_at if message and message.created_at else event.created_at
            source_type, source_label = "message", "孩子说过"
        elif event.source_attempt_id:
            attempt = attempts.get(event.source_attempt_id)
            when = (attempt.submitted_at or attempt.graded_at or attempt.started_at
                    if attempt else event.created_at)
            source_type, source_label = "assessment", "摸底记录"
        else:
            when = event.created_at
            source_type, source_label = "unknown", "之前"
        out.append({
            "category": event.category,
            "content": event.content,
            "source_date": when.strftime("%Y-%m-%d") if when else "",
            "source_quote": event.source_quote,
            "source_type": source_type,
            "source_label": source_label,
        })
    return out

def correct_memory(db: Session, *, family_id, memory_id, new_content: str,
                   reviewer_id) -> tuple:
    """人工确认的「纠正」：旧记忆作废，新说法直接生效。

    v1.3 定的规则：自动 supersede 只允许用在纠正，且必须人工确认。
    这里就是那个「人工确认」——家长亲手写下正确说法，所以新的那条件直接生效，
    旧的标 superseded 并指向新的。不是模型自己改，模型永远只能提 pending。
    """
    from datetime import datetime, timezone
    from app.services import access_service

    new_content = (new_content or "").strip()
    if not new_content:
        raise ValueError("新的说法不能为空")
    if len(new_content) > MAX_CONTENT:
        raise ValueError(f"新的说法太长（超过 {MAX_CONTENT} 字）")

    old = db.get(MemoryEvent, memory_id)
    if old is None or old.family_id != family_id:
        raise LookupError("没找到这条记忆")
    if old.status != "accepted":
        raise ValueError(f"只有「已记住」的记忆才能纠正（当前 {old.status}）")

    if not access_service.has_permission(
        db, family_id=family_id, child_id=old.child_id,
        user_id=reviewer_id, permission="review_memory",
    ):
        # 被拒也要留痕（和读聊天同一口径）；留痕写不进去同样算失败关闭
        _audit_memory_change(db, family_id=family_id, child_id=old.child_id,
                             actor_user_id=reviewer_id, action="correct_memory",
                             target_id=memory_id, basis=None, result="denied")
        raise PermissionError("没有纠正这个孩子记忆的权限")
    basis = access_service.permission_basis(
        db, family_id=family_id, child_id=old.child_id,
        user_id=reviewer_id, permission="review_memory",
    )

    # 人工纠正也必须过基础规则（敏感信息 / 标签），不能成为规则旁路（评审 P0）
    ok, why = _check_basic_rules(new_content, old.source_quote)
    if not ok:
        raise ValueError(f"这个说法不能记成长期记忆：{why}")

    now = datetime.now(timezone.utc)
    fresh = MemoryEvent(
        family_id=old.family_id, child_id=old.child_id, category=old.category,
        content=new_content, source_message_id=old.source_message_id,
        source_attempt_id=old.source_attempt_id,
        source_item_no=old.source_item_no,
        # 旧 quote 保留：它证明「这条纠正针对的是哪段原文」，而不是「原文说了新内容」。
        # provenance_type=manual 明确告诉读取方：证据是旧的，内容是人写的。
        source_quote=old.source_quote,
        # 人工没有「模型置信度」——写 1.0 是在伪造一个不存在的信号（v1.5）。
        confidence=None,
        provenance_type="manual",
        corrected_from=old.id,
        status="pending", proposed_by="manual/correct",
    )
    from sqlalchemy.exc import IntegrityError

    db.add(fresh)
    try:
        db.flush()
    except IntegrityError as exc:
        # 唯一约束 (source_message_id, category, content)：同来源同类别同内容
        db.rollback()
        raise ValueError("这个说法已经记过了（和已有记忆重复），换个说法或直接沿用原来的") from exc

    # 先抢占旧记忆：并发的两个纠正只有一个能把 accepted 改成 superseded
    claimed = (db.query(MemoryEvent)
               .filter(MemoryEvent.id == old.id,
                       MemoryEvent.family_id == family_id,
                       MemoryEvent.status == "accepted")
               .update({"status": "superseded", "superseded_by": fresh.id,
                        "reviewed_at": now, "reviewed_by": reviewer_id},
                       synchronize_session=False))
    if claimed != 1:
        db.rollback()
        raise ValueError("这条记忆刚被纠正或状态已变化，请刷新后再试")

    promoted = (db.query(MemoryEvent)
                .filter(MemoryEvent.id == fresh.id, MemoryEvent.status == "pending")
                .update({"status": "accepted", "reviewed_at": now, "reviewed_by": reviewer_id},
                        synchronize_session=False))
    if promoted != 1:
        db.rollback()
        raise ValueError("新记忆没能生效，已回滚，旧记忆保持原样")

    # 审计和「旧作废 + 新生效」同一个事务提交：审计写不进去，两条都不生效
    # target_id 记**被纠正的那条**（旧记忆）；新记忆可通过 superseded_by 找到
    _audit_memory_change(db, family_id=family_id, child_id=old.child_id,
                         actor_user_id=reviewer_id, action="correct_memory",
                         target_id=memory_id, basis=basis)
    db.refresh(fresh)
    db.refresh(old)
    return fresh, old

def _check_basic_rules(content: str, quote: str) -> tuple:
    """所有记忆内容都要过的基础规则：长度、敏感信息、评价标签。

    模型提案还要额外过「原文子串」等规则；人工纠正不需要伪造引用，
    但不能因为是人写的就绕开隐私与反标签原则。
    """
    if not content or len(content) > MAX_CONTENT:
        return False, f"长度要在 1–{MAX_CONTENT} 字之间"
    if _has_pii(content) or _has_pii(quote):
        return False, "含敏感信息"
    hit = [w for w in LABEL_WORDS if w in content]
    if hit:
        return False, f"含评价标签（{hit[0]}）"
    return True, ""
