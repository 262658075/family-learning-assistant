from app.ai.stages import detect_stage, get_stage, stage_for_grade
from app.ai.prompts import build_system_prompt


class Kid:
    preferred_language = "zh-CN"

    def __init__(self, name, grade):
        self.display_name = name
        self.grade = grade


def test_detect_primary_low():
    assert detect_stage("小学1年级") == "primary_low"
    assert detect_stage("小学一年级") == "primary_low"
    assert detect_stage("二年级") == "primary_low"


def test_detect_primary_high():
    assert detect_stage("小学四年级") == "primary_high"
    assert detect_stage("三年级") == "primary_high"
    assert detect_stage("六年级") == "primary_high"


def test_detect_middle():
    assert detect_stage("初一") == "middle"
    assert detect_stage("八年级") == "middle"
    assert detect_stage("初中二年级") == "middle"


def test_detect_high():
    assert detect_stage("高一") == "high"
    assert detect_stage("高中") == "high"
    assert detect_stage("高三") == "high"
    assert detect_stage("十年级") == "high"


def test_unknown_grade_falls_back():
    assert detect_stage(None) == "primary_high"
    assert detect_stage("") == "primary_high"
    assert detect_stage("随便写的") == "primary_high"


def test_high_school_prompt_is_not_childish():
    text = build_system_prompt(Kid("小红", "高一"))
    assert "研究伙伴型" in text
    assert "不要哄小孩" in text
    assert "先自己在小脑袋瓜里算" not in text


def test_primary_low_prompt_uses_life_examples():
    text = build_system_prompt(Kid("小明", "小学1年级"))
    assert "陪伴型" in text
    assert "生活里的东西打比方" in text


def test_stage_does_not_change_identity_rules():
    low = build_system_prompt(Kid("甲", "小学1年级"))
    high = build_system_prompt(Kid("甲", "高三"))
    for rule in ("不主动问家庭住址", "不做心理诊断", "这一段对话里真实发生的内容"):
        assert rule in low
        assert rule in high


def test_teaching_block_reaches_prompt():
    """教学难度那一档必须真的进提示词（2026-12-08 发现它被算出来却丢掉了）。"""
    low = build_system_prompt(Kid("甲", "小学1年级"))
    assert "怎么带他做题" in low
    assert "最多追问一次" in low

    high = build_system_prompt(Kid("乙", "高二"))
    assert "怎么带他做题" in high
    assert "重点是论证和验证" in high


def test_teaching_block_is_only_your_own_stage():
    low = build_system_prompt(Kid("甲", "小学1年级"))
    assert "已知什么、要求什么、卡在哪" not in low      # 初中那一档的话

    high = build_system_prompt(Kid("乙", "高二"))
    assert "最多追问一次" not in high                    # 小学低年级那一档的话


def test_stage_is_starting_point_not_label():
    """四档都要带上「按实际认知水平调、别贴标签」这段。"""
    for grade in ("小学1年级", "小学四年级", "初二", "高三"):
        text = build_system_prompt(Kid("丙", grade))
        assert "这一档只是起点" in text
        assert "最多上下调一档" in text
        assert "绝不要说" in text
