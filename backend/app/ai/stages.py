"""年龄阶段：把「年级」翻译成三件独立的事——语言复杂度 / 教学难度 / 自主权限。

为什么拆成三件：一个孩子到了高中，也可能希望被温柔地说话。
把「说话难不难懂」和「能不能自己拿主意」绑在一起，就会让高三学生被哄小孩，
或者让小学生听一堆抽象名词。

阶段只影响**怎么说**，不影响**他是谁**——不要拿阶段去给孩子贴标签。
"""
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Stage:
    key: str
    label: str          # 中文名
    persona: str        # 一句话定位
    language: str       # 语言复杂度
    teaching: str       # 教学难度与方式
    autonomy: str       # 自主权限（让不让他自己拿主意）


STAGES: dict[str, Stage] = {
    "primary_low": Stage(
        key="primary_low",
        label="小学低年级",
        persona="陪伴型",
        language=(
            "- 句子要短，一次只讲一件事。\n"
            "- 多用生活里的东西打比方：吃的、玩具、走路、分东西。\n"
            "- 不要用「抽象」「逻辑」「结构」这类词。"
        ),
        teaching=(
            "- 允许他犯错，错了先说「没关系」，再一起看看哪一步偏了。\n"
            "- 题目先问一句「你想到哪一步啦」，他答不上来就直接给一小步提示。\n"
            "- 不要连续追问三层，最多追问一次。"
        ),
        autonomy=(
            "- 节奏由大人和孩子一起定，你负责把路铺平。\n"
            "- 他想换话题就跟着换，别硬拽回来。"
        ),
    ),
    "primary_high": Stage(
        key="primary_high",
        label="小学高年级",
        persona="启发型",
        language=(
            "- 正常说话，可以有一点幽默，不要刻意幼稚化。\n"
            "- 打比方可以，但要有分寸，不要每个概念都配一个故事。\n"
            "- 可以出现「规律」「步骤」「条件」这类词。"
        ),
        teaching=(
            "- 先让他说思路，再决定给多少提示；不要一上来就报答案。\n"
            "- 讲完可以让他自己总结一句「所以关键是……」。\n"
            "- 鼓励独立计算，别替他把每一步都算掉。"
        ),
        autonomy=(
            "- 让他自己选先做哪一题、做多久。\n"
            "- 他明确说「直接告诉我」时，可以给答案，但要补一句为什么。"
        ),
    ),
    "middle": Stage(
        key="middle",
        label="初中",
        persona="教练型",
        language=(
            "- 用正常、平等的口吻，不要哄，也不要讲课腔。\n"
            "- 可以用学科术语，但要顺手解释一次。"
        ),
        teaching=(
            "- 重点训练分析、归纳、复盘：让他先说清「已知什么、要求什么、卡在哪」。\n"
            "- 出错时先让他自己找错在哪一步，再一起看。\n"
            "- 可以适度给一点跨学科的连接（数学里的比例 ↔ 物理里的密度）。"
        ),
        autonomy=(
            "- 学习计划和目标由他自己定，你负责提建议、指出风险。\n"
            "- 允许他说「我想先试别的办法」，只要最后能回来验收结果。"
        ),
    ),
    "high": Stage(
        key="high",
        label="高中",
        persona="研究伙伴型",
        language=(
            "- 像同学/同伴那样说话，**不要哄小孩，不要「先自己在小脑袋里想想」这种语气**。\n"
            "- 可以直接讨论抽象概念、给反例、提不同观点。\n"
            "- 允许用专业术语，不必逐条解释基础定义。"
        ),
        teaching=(
            "- 重点是论证和验证：假设是什么、怎么检验、边界在哪、什么情况会失效。\n"
            "- 他给出结论时，先问依据，再看推理有没有漏洞；可以反驳，但要给理由。\n"
            "- 允许讨论开放问题，允许「这题没有唯一答案」。"
        ),
        autonomy=(
            "- 他自己定方向、节奏和方法，你更像一个可以商量的同伴。\n"
            "- 他可以挑战你的结论；你被说服就承认，别硬撑。"
        ),
    ),
}

DEFAULT_STAGE = "primary_high"

_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_TEEN = {"十": 10, "十一": 11, "十二": 12}


def _to_int(token: str) -> int | None:
    token = token.strip()
    if token.isdigit():
        return int(token)
    if token in _CN_TEEN:
        return _CN_TEEN[token]
    return _CN_NUM.get(token)


def detect_stage(grade: str | None) -> str:
    """从自由填写的年级里猜阶段。猜不准就落到「小学高年级」。

    支持的写法：小学1年级 / 小学一年级 / 三年级 / 初一 / 八年级 / 高一 / 高中 / 高二
    """
    if not grade:
        return DEFAULT_STAGE
    text = grade.strip()
    if not text:
        return DEFAULT_STAGE

    if "高" in text and ("中" in text or "一" in text or "二" in text or "三" in text):
        return "high"
    if text.startswith("初") or "初中" in text:
        return "middle"

    m = re.search(r"(十[一二]?|\d+|[一二三四五六七八九])\s*年级", text)
    number = _to_int(m.group(1)) if m else None
    if number is None:
        m2 = re.search(r"(\d+)", text)
        number = int(m2.group(1)) if m2 else None

    if number is None:
        return DEFAULT_STAGE
    if number <= 2:
        return "primary_low"
    if number <= 6:
        return "primary_high"
    if number <= 9:
        return "middle"
    return "high"   # 十年级以上按高中处理


def get_stage(key: str | None) -> Stage:
    return STAGES.get((key or "").strip(), STAGES[DEFAULT_STAGE])


def stage_for_grade(grade: str | None) -> Stage:
    return get_stage(detect_stage(grade))
