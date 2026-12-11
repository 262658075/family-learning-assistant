from app.ai.postprocess import clean_reply, collapse_repeated_halves

DOUBLED = ("天呐，九九乘法表的题我超熟的！\n"
           "不过小明你先自己在小脑袋瓜里算一算呀？\n"
           "是不是就像9堆小糖果，每堆都有9颗那么多呀？\n"
           "算完了可以说给我听听对不对哦。")
ONCE = DOUBLED


def test_collapses_exact_doubling():
    assert collapse_repeated_halves(DOUBLED + DOUBLED) == ONCE


def test_collapses_doubling_with_small_offset():
    text = DOUBLED + " " + DOUBLED  # 中间多一个空格
    assert collapse_repeated_halves(text) == ONCE


def test_keeps_normal_parallel_sentences():
    text = "我们先看看分数是什么意思。再想想两个分数怎么比较大小。"
    assert collapse_repeated_halves(text) == text


def test_keeps_short_text_untouched():
    assert collapse_repeated_halves("好的呀。") == "好的呀。"


def test_strips_role_prefix():
    assert clean_reply("助理：我们今天学什么？") == "我们今天学什么？"
    assert clean_reply("小助手: 你好") == "你好"


def test_clean_reply_handles_empty():
    assert clean_reply("") == ""
    assert clean_reply(None) == ""
