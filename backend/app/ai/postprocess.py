"""模型输出的收尾处理。

目前只干一件事：**删掉模型自己重复两遍的话**。
2026-12-05 实测：`ark-code-latest` 偶尔会把同一段话原样输出两遍（库里存的原文就是两份），
看起来像页面卡了，其实是模型退化输出。这里在保存前就收干净。
"""
import re


def collapse_repeated_halves(text: str) -> str:
    """如果整段话正好是同一段重复两遍，只留一份。

    容差：中点在正中间 ±3 个字符内浮动（模型有时第一份末尾多个标点/空格）。
    只在两半**完全一致**时才动手——不做模糊匹配，避免误删正常的并列句。
    """
    t = text.strip()
    n = len(t)
    if n < 40:
        return t
    middle = n // 2
    for split in range(middle - 3, middle + 4):
        if split <= 0 or split >= n:
            continue
        left, right = t[:split].strip(), t[split:].strip()
        if left and left == right:
            return left
    return t


def clean_reply(text: str) -> str:
    """保存前统一走这里。以后要加别的规则（去前缀、限量）也放这儿。"""
    t = (text or "").strip()
    if not t:
        return t
    # 模型偶尔自报家门「助理：」
    t = re.sub(r"^\s*(助理|小助手|AI)\s*[：:]\s*", "", t)
    t = collapse_repeated_halves(t)
    return t.strip()
