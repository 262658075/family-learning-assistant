"""摸底试卷：出题提示词、解析、渲染。

三件事在这里定死，其它地方不再重复：
1. **出题口径**——只考该年级的关键知识（课本主干、常见题型），不出竞赛题、不超纲；
2. **答案只给家长**——`answer` 存在库里、进下载文件，**永不进孩子的提示词**；
3. **结构化**——模型必须吐 JSON，解析失败就是失败，不许猜。
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from html import escape as _escape

from app.ai.base import AIError, ChatMessage
from app.ai.stages import stage_for_grade

SUBJECTS = ("数学", "语文", "英语", "综合")
LEVELS = ("基础", "中档", "提高")
CN_ORDER = ("一", "二", "三")

DEFAULT_ITEM_COUNT = 12
MAX_ITEM_COUNT = 20
MIN_ACCEPTABLE_ITEMS = 3


def normalise_subject(text: str | None) -> str:
    """科目：允许常见四门，也允许家长自己填（比如「科学」）。"""
    subject = (text or "").strip()
    if not subject:
        return "综合"
    if len(subject) > 20:
        raise ValueError("科目最多 20 个字")
    return subject


def clamp_item_count(value: int | None) -> int:
    if value is None:
        return DEFAULT_ITEM_COUNT
    return max(MIN_ACCEPTABLE_ITEMS, min(MAX_ITEM_COUNT, int(value)))


def level_split(item_count: int) -> dict[str, int]:
    """基础 : 中档 : 提高 ≈ 4 : 4 : 2，至少各 1 题（题目太少时按题数实算）。"""
    if item_count < 3:
        return {"基础": item_count, "中档": 0, "提高": 0}
    base = max(1, round(item_count * 0.4))
    mid = max(1, round(item_count * 0.4))
    high = item_count - base - mid
    if high < 1:                       # 题数少时把中档让一题出来
        mid = max(1, mid - 1)
        high = item_count - base - mid
    return {"基础": base, "中档": mid, "提高": high}


SYSTEM_PROMPT = """你是一位在小学/中学带班的老师，现在要给一位家长出一份**摸底试卷**。

## 只做一件事

按给定的年级和科目，出一份能看出「这个年级的关键知识掌握到哪一步」的卷子。

**出题口径（必须守）**
- 只考**这个年级课本的主干知识**、常见题型。**不超纲**，不出竞赛题、不出奥数技巧题。
- 每题**只考一个知识点**，题干一句话说清，不要长材料、不要多问套在一道题里。
- **不要**依赖外部图片、听力、课外读物、课文原文背诵才能做——家长打印出来就能做。
- 全卷**不许出现孩子的名字、学校名、住址**等个人信息。
- 题面不要写「你很聪明」「别紧张」这类话，就是卷子。

**难度分布**按给定的题数严格执行，别挪量。

**每道题都要给这几样东西**
- `kind`：答题方式，只能是「选择 / 判断 / 填空 / 计算 / 简答」之一。
  - 选择、判断：必须给 `options`（判断题给「√」「×」两个选项），`key` 只写选项字母或√/×；
  - 填空、计算：`key` 写**最终答案本身**（如 `208`、`3/4`、`1.5 千米`），不要写思路；
  - 简答：`key` 写参考答案，`rubric` 给 2~4 个**评分点**（孩子答到哪几条算对）。
- `answer`：正确答案 + **一句话思路**（家长看得懂的那种，例：「208。先算 26×8=48，再算 2×8=16 进位。」）
- `hint`：孩子卡住时，助理能给的一句**方向性提示**。**不许含最终答案**，连「大概是七十多」这种暗示也不许。
- `point`：知识点名，4~10 个字（例：两位数乘一位数、分数的初步认识、古诗默写）。
- `key`：**标准答案**（判题程序拿它比对，所以只写答案本身，简短、无解释、无单位以外的废话）。

**评分点怎么写（`rubric`）**
- 只有简答题、以及「过程也要看」的计算题需要；其它题写 `[]` 也行。
- 每个评分点是一句话，说清「做到这一点算对」，例：「先通分，公分母正确」「约分到最简」。
- 不写「酌情给分」这种没法执行的话。

**题型**按科目选：数学多计算与应用，语文多字词/句子/阅读片段，英语多词形/时态/句型（不出听力）。选择、填空、判断、计算、简答混着出。

## 输出格式（硬要求）

**只输出一个 JSON 对象**，不要解释、不要 Markdown、不要代码块包裹：

```
{"title": "小学四年级数学摸底卷", "items": [
  {"no": 1, "level": "基础", "kind": "计算", "type": "竖式计算", "point": "两位数乘一位数",
   "stem": "26 × 8 = ____", "options": [], "key": "208",
   "answer": "208。26×8=208，注意进位。", "hint": "先算个位，再看进位", "rubric": []},
  {"no": 2, "level": "基础", "kind": "选择", "type": "选择题", "point": "分数的意义",
   "stem": "下面哪个分数最大？", "options": ["A. 1/2", "B. 1/3", "C. 1/4"],
   "key": "A", "answer": "A。分子相同，分母越小分数越大。", "hint": "先想想分母表示什么", "rubric": []}
]}
```

- `items` 里每题必须有 `kind`、`stem`、`key`、`answer`、`hint`、`point`；`options` 没有就写 `[]`。
- `title` 用「年级 + 科目 + 摸底卷」的形式，例如「小学四年级数学摸底卷」。
"""


TARGETS = ("formal", "practice", "retest")
TARGET_LABELS = {"formal": "正式摸底", "practice": "随堂练习", "retest": "阶段复测"}


def build_messages(
    *, grade: str | None, subject: str, item_count: int, focus: str | None = None,
    textbook: str | None = None, scope: str | None = None, target: str = "formal",
) -> list[ChatMessage]:
    stage = stage_for_grade(grade)
    split = level_split(item_count)
    order = f"基础 {split['基础']} 题、中档 {split['中档']} 题、提高 {split['提高']} 题"
    user = (
        f"年级：{grade or '没填（按小学高年级处理）'}\n"
        f"学段：{stage.label}（{stage.persona}）\n"
        f"科目：{subject}\n"
        f"考核目标：{TARGET_LABELS.get(target, '正式摸底')}\n"
        f"题数：{item_count} 题，难度分布：{order}\n"
    )
    if textbook:
        user += f"教材版本：{textbook}\n"
    if scope:
        user += f"知识范围（只考这些）：{scope}\n"
    elif textbook:
        user += "知识范围：按这个年级、这个教材到期末为止学过的主干内容\n"
    if focus:
        user += f"家长希望重点覆盖：{focus}\n"
    user += (
        "请按上面的格式输出 JSON。"
        "题目范围必须以「知识范围」为准：没写到的内容不许出，也不许往前超一册。"
    )
    return [ChatMessage(role="system", content=SYSTEM_PROMPT),
            ChatMessage(role="user", content=user)]


_FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)
_ITEM_START = re.compile(r'\{[^{}]*?"stem"', re.S)


KINDS = ("选择", "判断", "填空", "计算", "简答")


def _infer_kind(raw_kind: str, options: list[str], type_text: str) -> str:
    if raw_kind in KINDS:
        return raw_kind
    if "判断" in type_text:
        return "判断"
    if options:
        return "选择"
    if "计算" in type_text or "竖式" in type_text:
        return "计算"
    if "简答" in type_text or "解答" in type_text or "应用" in type_text or "阅读" in type_text:
        return "简答"
    return "填空"


def _clean_items(raw_items: list, *, limit: int) -> list[dict]:
    items: list[dict] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        stem = str(item.get("stem") or "").strip()
        if not stem:
            continue
        level = str(item.get("level") or "中档").strip()
        if level not in LEVELS:
            level = "中档"
        options = item.get("options")
        if not isinstance(options, list):
            options = []
        options = [str(o).strip() for o in options if str(o).strip()][:6]
        type_text = str(item.get("type") or "题").strip()[:20]
        kind = _infer_kind(str(item.get("kind") or "").strip(), options, type_text)
        rubric = item.get("rubric")
        if not isinstance(rubric, list):
            rubric = []
        rubric = [str(point).strip()[:80] for point in rubric if str(point).strip()][:4]
        key = str(item.get("key") or "").strip()[:200]
        items.append({
            "no": len(items) + 1,
            "level": level,
            "kind": kind,
            "type": type_text,
            "point": str(item.get("point") or "").strip()[:40],
            "stem": stem[:2000],
            "options": options,
            "key": key,
            "answer": str(item.get("answer") or "").strip()[:2000],
            "hint": str(item.get("hint") or "").strip()[:500],
            "rubric": rubric,
        })
    return items[:limit]


def _salvage_objects(text: str) -> list[dict]:
    """整体 JSON 坏了（被截断/里面有没转义的换行）时，逐个救回题目对象。

    从每个「含 stem 的 {」开始往后括号配对；配不上的（正好被截断的那道）直接放弃。
    只救完整对象——半道题不如没有，题干断在半句会误导孩子。
    """
    found: list[dict] = []
    for match in _ITEM_START.finditer(text):
        start = match.start()
        depth, in_string, escaped = 0, False, False
        for index in range(start, len(text)):
            ch = text[index]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        found.append(json.loads(text[start:index + 1], strict=False))
                    except json.JSONDecodeError:
                        pass
                    break
        if len(found) >= MAX_ITEM_COUNT:
            break
    return found


def parse_result(raw: str, *, item_count: int) -> tuple[str, list[dict]]:
    """把模型吐的东西解析成 (title, items)。解析不了就抛 AIError，不猜、不凑。"""
    text = (raw or "").strip()
    if not text:
        raise AIError(
            "模型这次一个字都没输出（多半是输出被长度上限截断），请重试；"
            "连续两次都这样，就把题数调小一点", kind="upstream")
    text = _FENCE.sub("", text)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise AIError("模型没有按要求输出 JSON，试卷没生成成功", kind="upstream")

    data = None
    try:
        # strict=False：允许字符串里带真实换行（模型写多行题干时很常见）
        data = json.loads(text[start:end + 1], strict=False)
    except json.JSONDecodeError:
        data = None

    if isinstance(data, dict):
        title = str(data.get("title") or "").strip()[:120]
        raw_items = data.get("items")
        items = _clean_items(raw_items if isinstance(raw_items, list) else [], limit=item_count)
        if len(items) >= MIN_ACCEPTABLE_ITEMS:
            return title or f"{item_count} 题摸底卷", items

    # 整体解析没成（典型的被截断）：逐题救
    salvaged = _clean_items(_salvage_objects(text), limit=item_count)
    if len(salvaged) < MIN_ACCEPTABLE_ITEMS:
        raise AIError(
            f"模型只给出 {len(salvaged)} 道可用的题（至少 {MIN_ACCEPTABLE_ITEMS} 道），请重试",
            kind="upstream")

    title_match = re.search(r'"title"\s*:\s*"([^"]{1,120})"', text)
    title = title_match.group(1).strip() if title_match else f"{item_count} 题摸底卷"
    return title, salvaged


# ---------------------------------------------------------------- 出题自检
SELF_CHECK_PROMPT = """你是一位带过这个年级的教研员，现在**只做一件事**：审一份刚生成的摸底试卷。

逐题检查四件事，不要改题、不要重出：
1. `in_scope`：这道题是否**真的在**给定的年级、教材版本、知识范围内。超纲（学过没学过都要判断）、用到课外知识、依赖听力/图片，都算 false。
2. `answer_ok`：题目标注的标准答案 `key` 是否正确；题干和选项本身有没有硬错误（如选项两个都对、条件自相矛盾）。有错 = false。
3. `unique_answer`：这道题是否**只有一个正确答案**（答案唯一）。如果存在多种合理表达/多个正确选项，写 false。
4. `rubric_ok`：简答题/需要过程的计算题，评分点是否说得清、可执行。客观题写 true。

**不要替孩子做题，不要输出新题目，不要解释题目。**

## 输出格式（硬要求）
只输出一个 JSON 对象：

```
{"items": [{"no": 1, "in_scope": true, "answer_ok": true, "unique_answer": true, "rubric_ok": true, "issue": ""}]}
```

- 每题一条，`no` 与题目编号一致，一项都不能漏。
- `issue` 只在有 false 时写一句原因（≤40 字）；全 true 就写空字符串。
"""

_CHECK_START = re.compile(r'\{[^{}]*?"in_scope"', re.S)
_CHECK_FLAGS = ("in_scope", "answer_ok", "unique_answer", "rubric_ok")


def _truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "1", "是", "yes")


def build_selfcheck_messages(
    items: list[dict], *, grade: str | None, subject: str,
    textbook: str | None = None, scope: str | None = None,
) -> list[ChatMessage]:
    lines = [
        f"年级：{grade or '没填'}",
        f"科目：{subject}",
        f"教材版本：{textbook or '没填（按通用课本主干）'}",
        f"知识范围：{scope or '该年级到当前进度为止的主干内容'}",
        "",
        "下面是待审的题目（`key` 是模型标注的标准答案）：",
    ]
    for item in items:
        lines.append(json.dumps({
            "no": item["no"], "level": item["level"], "kind": item["kind"],
            "type": item["type"], "point": item["point"], "stem": item["stem"],
            "options": item["options"], "key": item["key"],
            "answer": item["answer"], "rubric": item["rubric"],
        }, ensure_ascii=False))
    lines.append("")
    lines.append("请逐题审，只输出 JSON。")
    return [ChatMessage(role="system", content=SELF_CHECK_PROMPT),
            ChatMessage(role="user", content="\n".join(lines))]


def _salvage_check_objects(text: str, wanted: int) -> list[dict]:
    found: list[dict] = []
    for match in _CHECK_START.finditer(text):
        start = match.start()
        depth, in_string, escaped = 0, False, False
        for index in range(start, len(text)):
            ch = text[index]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        found.append(json.loads(text[start:index + 1], strict=False))
                    except json.JSONDecodeError:
                        pass
                    break
            if len(found) >= wanted:
                break
        if len(found) >= wanted:
            break
    return found


def parse_selfcheck(raw: str, items: list[dict]) -> tuple[list[dict], dict]:
    """把自检结论变成（留下来的题，自检记录）。

    判不了的题**不丢**（模型自检本身也会错），但判「超纲/答案错」的题必须丢——
    这两类留下来会直接污染后面的诊断。丢完重新编号，保证孩子的题号是连续的。
    """
    text = (raw or "").strip()
    text = _FENCE.sub("", text)
    checks: list[dict] = []
    if text:
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            try:
                data = json.loads(text[start:end + 1], strict=False)
                if isinstance(data, dict) and isinstance(data.get("items"), list):
                    checks = [c for c in data["items"] if isinstance(c, dict)]
            except json.JSONDecodeError:
                checks = []
        if not checks:
            checks = _salvage_check_objects(text, len(items))

    by_no = {}
    for check in checks:
        try:
            by_no[int(check.get("no"))] = check
        except (TypeError, ValueError):
            continue

    kept: list[dict] = []
    dropped: list[dict] = []
    flagged: list[dict] = []
    for item in items:
        check = by_no.get(item["no"])
        if check is None:
            # 没审到：保留，但记一笔（自检不全不等于题差）
            kept.append(item)
            continue
        if not _truthy(check.get("in_scope", True)) or not _truthy(check.get("answer_ok", True)):
            reason = str(check.get("issue") or "").strip()[:60]
            if not _truthy(check.get("in_scope", True)):
                reason = reason or "超出这次的知识范围"
            else:
                reason = reason or "题面或标准答案有错"
            dropped.append({"no": item["no"], "stem": item["stem"][:40], "reason": reason})
            continue
        if not _truthy(check.get("unique_answer", True)):
            # 多解不丢：判卷时按评分点判，判不准就标待确认
            item = dict(item, open_ended=True)
            flagged.append({"no": item["no"], "reason": str(check.get("issue") or "答案不唯一").strip()[:60]})
        elif item["kind"] in ("简答", "计算") and not _truthy(check.get("rubric_ok", True)):
            item = dict(item, open_ended=True)
            flagged.append({"no": item["no"], "reason": "评分点说不清，判卷时会宽松处理"})
        kept.append(item)

    for position, item in enumerate(kept, start=1):
        item["no"] = position
    record = {
        "checked": len(checks),
        "dropped": dropped,
        "flagged": flagged,
        "kept": len(kept),
    }
    return kept, record


def renumber(items: list[dict]) -> list[dict]:
    for position, item in enumerate(items, start=1):
        item["no"] = position
    return items


HTML_TEMPLATE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
  @page {{ size: A4; margin: 16mm 14mm; }}
  body {{ font-family: "Noto Serif SC", "Source Han Serif SC", "SimSun", serif;
         color: #1b1b1b; font-size: 12.5pt; line-height: 1.9; margin: 0 auto;
         padding: 18px 16px 40px; max-width: 760px; }}
  h1 {{ font-size: 19pt; text-align: center; margin: 0 0 6px; letter-spacing: 1px; }}
  .meta {{ text-align: center; font-size: 10.5pt; color: #555; margin-bottom: 10px; }}
  .fills {{ display: flex; flex-wrap: wrap; gap: 8px 26px; font-size: 11pt;
            border-top: 1px solid #ddd; border-bottom: 1px solid #ddd;
            padding: 8px 2px; margin: 12px 0 16px; }}
  .tip {{ font-size: 10pt; color: #666; background: #f6f4ef; border-left: 3px solid #cbbfa5;
          padding: 8px 12px; margin-bottom: 18px; line-height: 1.7; }}
  .part {{ margin: 22px 0 8px; font-size: 13pt; border-bottom: 2px solid #333;
           padding-bottom: 4px; }}
  .q {{ margin: 16px 0 20px; page-break-inside: avoid; }}
  .q .no {{ font-weight: 700; margin-right: 6px; }}
  .q .tag {{ font-size: 9.5pt; color: #777; margin-left: 6px; }}
  .q .stem {{ white-space: pre-wrap; }}
  .q .opts {{ margin: 4px 0 0 22px; color: #333; }}
  .q .blank {{ border-bottom: 1px solid #999; height: 22px; margin: 10px 0 0 22px; }}
  .q .blank-note {{ font-size: 9pt; color: #888; margin-left: 22px; }}
  .answers {{ page-break-before: always; border-top: 2px dashed #bbb; padding-top: 14px; }}
  .answers h2 {{ font-size: 13pt; margin: 0 0 4px; }}
  .answers .warn {{ color: #a33; font-size: 10.5pt; margin-bottom: 12px; }}
  .answers .a {{ margin: 10px 0; font-size: 11pt; line-height: 1.8; }}
  .answers .a b {{ color: #14532d; }}
  .notes {{ margin-top: 22px; font-size: 10.5pt; color: #444; border-top: 1px solid #ddd;
            padding-top: 10px; }}
  .notes li {{ margin: 4px 0; }}
  .foot {{ margin-top: 26px; font-size: 9pt; color: #999; text-align: center; }}
</style>
</head>
<body>
<h1>{title}</h1>
<div class="meta">孩子：{child_name}　科目：{subject}　年级：{grade}　共 {total} 题（基础 {c0} / 中档 {c1} / 提高 {c2}）</div>
<div class="fills"><span>姓名：＿＿＿＿＿＿＿</span><span>日期：＿＿＿＿＿＿＿</span><span>用时：＿＿＿＿ 分钟</span></div>
<div class="tip">这是<b>摸底</b>，不是考试：看得出他在哪、帮他补哪，不排名、不打分。建议一次 10~15 分钟，做不完就停；
卡住的题先别给答案，让他自己走一遍。答案在后面几页，<b>提前别让孩子看到</b>。</div>
{parts}
<section class="answers">
<h2>答案与思路</h2>
<div class="warn">这一页是给家长核对和讲思路用的，<b>先别让孩子看</b>。</div>
{answers}
</section>
<section class="notes">
<b>给家长的几句话</b>
<ul>
<li>做错的题别急着讲：先问一句「你当时是怎么想的」。</li>
<li>同一处卡两次，就留到明天再做一次，比连着讲三遍管用。</li>
<li>想让孩子自己跟着走，在「孩子端」跟助理说「我做一下摸底卷」——它会一题一题带，不会直接报答案。</li>
<li>这份文件只给你；孩子端不提供下载。</li>
</ul>
</section>
<div class="foot">出卷时间 {when}　·　家庭学习助理按「{grade}」生成</div>
</body>
</html>
"""


def render_html(
    *, title: str, child_name: str, grade: str | None, subject: str, items: list[dict],
    created_at: datetime | None = None,
) -> str:
    """打印版（A4）：下载下来双击就能在浏览器里打开、直接打印，不用装 Markdown 阅读器。

    安全上一切走 html.escape：题干/答案都是模型生成的文本，不能当标记用。
    """
    when = (created_at or datetime.now()).strftime("%Y-%m-%d %H:%M")
    total = len(items)
    counts = [sum(1 for i in items if i["level"] == level) for level in LEVELS]

    parts: list[str] = []
    for index, level in enumerate(LEVELS):
        group = [i for i in items if i["level"] == level]
        if not group:
            continue
        parts.append(
            f'<div class="part">{CN_ORDER[index]}、{level}（共 {len(group)} 题）</div>')
        for item in group:
            tag = item["type"] + (f" · {item['point']}" if item["point"] else "")
            opts = "".join(
                f'<div class="opts">{_escape(option)}</div>' for option in item["options"])
            parts.append(
                f'<div class="q"><div class="stem"><span class="no">{item["no"]}.</span>'
                f'<span class="tag">{_escape(tag)}</span> {_escape(item["stem"])}</div>'
                f'{opts}<div class="blank"></div>'
                f'<div class="blank-note">作答写在这里</div></div>')

    answers: list[str] = []
    for item in items:
        answer = item["answer"] or "（模型没给答案，建议自己核一遍）"
        hint = f'<br>卡住时可以给的方向：{_escape(item["hint"])}' if item["hint"] else ""
        answers.append(
            f'<div class="a">{item["no"]}. <b>{_escape(answer)}</b>{hint}</div>')

    return HTML_TEMPLATE.format(
        title=_escape(title), child_name=_escape(child_name), subject=_escape(subject),
        grade=_escape(grade or "没填年级"), when=_escape(when),
        total=total, c0=counts[0], c1=counts[1], c2=counts[2],
        parts="\n".join(parts), answers="\n".join(answers),
    )


def render_markdown(
    *, title: str, child_name: str, grade: str | None, subject: str,
    items: list[dict], created_at: datetime | None = None,
) -> str:
    """渲染成家长看/打印的 Markdown。**答案区放在最后**，并明确写「别提前给孩子看」。"""
    when = (created_at or datetime.now()).strftime("%Y-%m-%d %H:%M")
    total = len(items)
    counts = {level: sum(1 for i in items if i["level"] == level) for level in LEVELS}

    lines = [
        f"# {title}",
        "",
        f"孩子：{child_name}　年级：{grade or '没填'}　科目：{subject}",
        f"出卷时间：{when}　共 {total} 题（基础 {counts['基础']} / 中档 {counts['中档']} / 提高 {counts['提高']}）",
        "",
        "> 这份卷子是**摸底**，不是考试：看得出他在哪、帮他补哪，不排名、不打分。",
        "> 建议一次 10~15 分钟，做不完就停；卡住的题别提示答案，让他自己走一遍。",
        "> 答案和思路在这份文件最后，**提前别让孩子看到**。",
        "",
    ]

    for level in LEVELS:
        group = [i for i in items if i["level"] == level]
        if not group:
            continue
        lines.append(f"## {level}（{len(group)} 题）")
        lines.append("")
        for item in group:
            head = f"**{item['no']}.**"
            tag = f"（{item['type']}"
            if item["point"]:
                tag += f" · {item['point']}"
            tag += "）"
            lines.append(f"{head} {tag} {item['stem']}")
            for option in item["options"]:
                lines.append(f"   - {option}")
            lines.append("")
            lines.append("   作答：______________________")
            lines.append("")

    lines += [
        "---",
        "",
        "## 答案与思路（家长用，别提前给孩子看）",
        "",
    ]
    for item in items:
        answer = item["answer"] or "（模型没给答案，建议自己核一遍）"
        hint = item["hint"]
        line = f"{item['no']}. **{answer}**"
        if hint:
            line += f"　｜卡住时的提示：{hint}"
        lines.append(line)

    lines += [
        "",
        "---",
        "",
        "## 给家长的几句话",
        "",
        "- 做错的题，别急着讲：先问一句「你当时是怎么想的」。",
        "- 同一处卡两次，就把这道题留到明天再做一次，比连着讲三遍管用。",
        "- 想让孩子自己跟着走，可以在「孩子端」跟助理说「我做一下摸底卷」——"
        "它会一题一题带，不会直接把答案报出来。",
        "- 这份文件只给家长；孩子端不提供下载。",
        "",
    ]
    return "\n".join(lines) + "\n"
