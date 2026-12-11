"""按语义 + 预估时长切分朗读文本（分段合成用）

**为什么不按字数均分**（2026-12-09 实测的教训）：
60 字按字数切 4 段时，首段只有 7 字（约 1.5 秒音频），第二段 23 字合成来不及，
播放中途出现 0.30 秒空档。要均衡的是**预估音频时长**，不是字数。

**为什么不能为了多切几段就切碎**：SlowSpeed 下会把「题目里说，」这种 4 字
引子单独成段，听起来像换气断掉。所以每段有**最短时长**，太短就跟邻段合并。

四条规则：
1. 只在标点处切：句末标点（。！？；…）优先；单句太长才退到逗号；
2. 各段预估时长尽量相等（二分「最小的最大段长」）；
3. **首段别太长**：首段越长，孩子等得越久。单句超过 5 秒就按逗号拆出首段；
4. **每段别太短**：低于 1.6 秒的段跟邻段合并，避免碎句。
不变式：`"".join(segments) == 原文`，不吞字、不重复、不乱序。
"""
from __future__ import annotations

import math
import re

HARD_END = "。！？；!?;…"
SOFT_END = "，、：,:"
CLOSERS = "”’」』）)》】\"'"
# 中文常速：MeloTTS speed=1.0 实测 4.95 字/秒（115 字 23.24 秒）
BASE_CPS = 4.95

PUNCT = r"[\s，。、；：？！…—·,.;:?!()（）\"'“”‘’\[\]【】]"


def visible_chars(text: str) -> int:
    """算字数时不计标点和空白（「字/秒」的口径跟实测一致）。"""
    return len(re.sub(PUNCT, "", text or ""))


def estimate_seconds(text: str, speed: float = 1.0) -> float:
    if speed <= 0:
        speed = 1.0
    return visible_chars(text) / (BASE_CPS * speed)


def _sentences(text: str) -> list[str]:
    """按句末标点切，句号后的引号/括号跟着前一句。"""
    out, buf = [], ""
    for ch in text:
        buf += ch
        if ch in HARD_END:
            out.append(buf)
            buf = ""
        elif ch in CLOSERS and out and not buf.strip():
            out[-1] += ch
    if buf.strip():
        out.append(buf)
    return [s for s in out if s.strip()]


def _clauses(sentence: str) -> list[str]:
    """句内退一步：按逗号/顿号切（只在句子太长时用）。"""
    out, buf = [], ""
    for ch in sentence:
        buf += ch
        if ch in SOFT_END:
            out.append(buf)
            buf = ""
    if buf.strip():
        out.append(buf)
    return [s for s in out if s.strip()]


def _merge_clauses(clauses: list[str], limit: float, speed: float, min_chars: int = 6) -> list[str]:
    """把逗号小句合成「不超过 limit 秒」的块，避免切出「题目里说，」这种引子。"""
    out, buf = [], ""
    for c in clauses:
        cand = buf + c
        if buf and (estimate_seconds(cand, speed) > limit or visible_chars(buf) < min_chars):
            # buf 太短就继续吃，够长了才在这切
            buf = cand
            continue
        if buf:
            out.append(buf)
            buf = c
        else:
            buf = c
    if buf:
        out.append(buf)
    return out or [clauses[0]] if clauses else []


def _partition(weights: list[float], k: int) -> list[list[int]]:
    """把 n 个连续块分成 k 组，最小化「最大组和」。返回每组的 [起,止) 下标。"""
    n = len(weights)
    if k <= 1 or n <= 1:
        return [[0, n]]
    if k >= n:
        return [[i, i + 1] for i in range(n)]
    pref = [0.0]
    for w in weights:
        pref.append(pref[-1] + w)
    inf = float("inf")
    dp = [[inf] * (n + 1) for _ in range(k + 1)]
    cut = [[0] * (n + 1) for _ in range(k + 1)]
    dp[0][0] = 0.0
    for j in range(1, k + 1):
        for i in range(1, n + 1):
            best, at = inf, 0
            for p in range(j - 1, i):
                val = max(dp[j - 1][p], pref[i] - pref[p])
                if val < best:
                    best, at = val, p
            dp[j][i], cut[j][i] = best, at
    groups, i = [], n
    for j in range(k, 1, -1):      # j=1 的切点恒为 0，别再塞一遍
        p = cut[j][i]
        groups.append([p, i])
        i = p
    groups.append([0, i])
    groups.sort()
    return groups


def _trim_first(sents: list[str], speed: float, max_first: float, min_first: float) -> list[str]:
    """首段超过 max_first：把跨到上限的那句按逗号切开，别让孩子干等。

    只在句内逗号处切（仍是语义边界），且切出来的首段不许短于 min_first。
    """
    acc, at = 0.0, 0
    for i, s in enumerate(sents):
        nxt = acc + estimate_seconds(s, speed)
        if nxt > max_first:
            at = i
            break
        acc = nxt
    else:
        return sents
    target = sents[at]
    clauses = _clauses(target)
    if len(clauses) < 2:
        return sents
    head, run = "", acc
    cut = -1
    for c in clauses:
        if run + estimate_seconds(c, speed) > max_first:
            break
        head += c
        run += estimate_seconds(c, speed)
        cut += 1
    if cut < 0 or run < min_first:
        return sents
    rest = target[len(head):]
    if not rest.strip():
        return sents
    return sents[:at] + [head, rest] + sents[at + 1:]


def split_text(
    text: str,
    *,
    speed: float = 1.0,
    max_segments: int = 6,
    target_seconds: float = 4.0,
    min_first_seconds: float = 2.0,
    max_first_seconds: float = 5.0,
    min_group_seconds: float = 1.6,
    max_sentence_seconds: float = 11.0,
) -> list[str]:
    """返回有序分段（至少一段）。所有段落拼接 == 原文（去掉首尾空白）。"""
    text = (text or "").strip()
    if not text:
        return []
    max_segments = max(1, int(max_segments))
    speed = speed if speed and speed > 0 else 1.0

    sents = _sentences(text)
    if not sents:
        return [text]

    # 1) 单句太长：按逗号拆开再合回「不超过 max_sentence_seconds」的块
    fixed = []
    for s in sents:
        if estimate_seconds(s, speed) > max_sentence_seconds and len(_clauses(s)) > 1:
            fixed.extend(_merge_clauses(_clauses(s), max_sentence_seconds / 2, speed))
        else:
            fixed.append(s)
    sents = fixed

    # 2) 首段太长：把跨过上限的那句按逗号收尾（孩子等的是首段，别给它 8 秒）
    for _ in range(3):
        before = len(sents)
        sents = _trim_first(sents, speed, max_first_seconds, min_first_seconds)
        if len(sents) == before:
            break

    weights = [estimate_seconds(s, speed) for s in sents]
    total = sum(weights)
    k = max(1, min(max_segments, len(sents),
                   math.ceil(total / max(target_seconds, 0.1))))

    groups = _partition(weights, k)

    # 3) 太短的段跟邻段合并（优先并给下一段，末段并给上一段）
    def group_est(g):
        return sum(weights[g[0]:g[1]])

    changed = True
    while changed and len(groups) > 1:
        changed = False
        for i, g in enumerate(groups):
            if group_est(g) >= min_group_seconds:
                continue
            if i + 1 < len(groups):
                groups[i:i + 2] = [[g[0], groups[i + 1][1]]]
            else:
                groups[i - 1:i + 1] = [[groups[i - 1][0], g[1]]]
            changed = True
            break

    # 4) 首段太短：把第二段并进来（再不行就再并一段）
    while len(groups) > 1 and group_est(groups[0]) < min_first_seconds:
        groups[0:2] = [[groups[0][0], groups[1][1]]]

    segs = []
    for a, b in groups:
        piece = "".join(sents[a:b]).strip()
        if piece:
            segs.append(piece)

    if "".join(segs) != text:      # 兜底：真拼不回原文就整段，绝不丢字
        return [text]
    return segs
