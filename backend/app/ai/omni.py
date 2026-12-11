"""全模态语音对话（独立实验，2026-12-08）

**只新增，不替换**：文字聊天仍然走 DeepSeek + ASR 那条老链路，
这里是一条平行的「音频直接进模型」通道，出问题随时可以不用。

为什么要它：实测（2026-12-08）
    音频 → doubao-seed-2.0-mini（关思考）→ 文字回复   0.72 秒
    音频 → ASR（1.8s）→ DeepSeek（2.15s）           ≈ 4 秒
少一趟网络往返，省掉中间那次转写。

**关键架构约束（顾问 + 主人 2026-12-08 定）**：
语音通道和文字通道用不同模型，但**必须共享同一份对话状态和长期记忆**。
否则孩子语音里说了一件事，切到文字却完全不记得——这比快慢更值得防。

所以这个模块只负责「拿到音频 → 出文字」，
**存消息、取记忆、拼提示词全走 chat.py 现成的那套**，不另起一套。
"""
import base64
import json
import os

import httpx

from app.ai.base import AIError
from app.ai.prompts import build_system_prompt

DEFAULT_BASE = "https://ark.cn-beijing.volces.com/api/plan/v3"
DEFAULT_MODEL = "doubao-seed-2.0-mini"
MAX_AUDIO_BYTES = 8 * 1024 * 1024


def _config() -> tuple[str, str, str]:
    key = (os.environ.get("OMNI_API_KEY") or os.environ.get("ARK_API_KEY")
           or os.environ.get("VOLC_TTS_KEY") or "").strip()
    base = os.environ.get("OMNI_BASE_URL", DEFAULT_BASE).rstrip("/")
    model = os.environ.get("OMNI_MODEL", DEFAULT_MODEL).strip()
    return key, base, model


def available() -> bool:
    key, _base, _model = _config()
    return bool(key)


def _audio_format(path_or_name: str, head: bytes) -> str:
    if head[:4] == b"RIFF" and b"WAVE" in head[:20]:
        return "wav"
    if head[:3] == b"ID3" or (len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0):
        return "mp3"
    if head[:4] == b"OggS":
        return "ogg"
    if head[4:8] == b"ftyp":
        return "m4a"
    return "mp3"


async def voice_reply(
    audio: bytes,
    *,
    system_prompt: str,
    history: list[dict],
    thinking: bool = False,
    timeout: float = 30.0,
    filename: str = "voice.webm",
) -> str:
    """音频 + 历史 + 提示词 → 一句回复。

    `history` 是 [{role, content}]，**和文字聊天共用同一份**（从 messages 表来）。
    失败抛 AIError，调用方据此回退到老链路。
    """
    if not audio:
        raise AIError("没收到录音", kind="bad_request")
    if len(audio) > MAX_AUDIO_BYTES:
        raise AIError("录音太长了", kind="bad_request")

    key, base, model = _config()
    if not key:
        raise AIError("没配置全模态模型密钥", kind="config")

    fmt = _audio_format(filename, audio[:32])
    content = [
        {"type": "input_audio", "input_audio": {
            "data": base64.b64encode(audio).decode("ascii"), "format": fmt}},
        {"type": "text", "text": (
            "上面这段是孩子刚说的话。请严格按两行输出，不要别的：\n"
            "第一行以「听到：」开头，写你听到的原话（只记录，不改写、不补充）；\n"
            "第二行以「回复：」开头，写你要对孩子说的话。\n"
            "【回复必须极短】最多一两句话、总共不超过 35 个字。这是语音，说长了孩子要干等。\n"
            "别列点、别用 Markdown、别做长解释——想追问就一句话问回去。")},
    ]

    messages = [{"role": "system", "content": system_prompt}]
    for m in history[-12:]:                       # 只带最近几轮，别让请求无限长
        if m.get("role") in ("user", "assistant") and m.get("content"):
            messages.append({"role": m["role"], "content": m["content"]})
    messages.append({"role": "user", "content": content})

    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0.6,
        "max_tokens": 160,   # 语音要短：长了 TTS 合成时间翻倍（实测 300 字要 15 秒以上）
    }
    # 打招呼、闲聊不需要模型先想几百个字（实测 2.94s → 0.72s）
    if not thinking:
        payload["thinking"] = {"type": "disabled"}

    url = base + "/chat/completions"
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, json=payload, headers=headers)
    except httpx.TimeoutException:
        raise AIError("全模态模型太久没回话", kind="timeout")
    except httpx.HTTPError as exc:
        raise AIError(f"连不上全模态模型：{exc.__class__.__name__}", kind="upstream")

    if resp.status_code in (401, 403):
        raise AIError("全模态模型密钥无效", kind="config")
    if resp.status_code == 404:
        raise AIError("这个模型不在当前域的可用列表里", kind="config")
    if resp.status_code >= 400:
        detail = (resp.text or "")[:160]
        raise AIError(f"全模态模型报错（{resp.status_code}）：{detail}", kind="upstream")

    try:
        data = resp.json()
        text = (data["choices"][0]["message"].get("content") or "").strip()
    except (KeyError, IndexError, ValueError):
        raise AIError("全模态模型返回的内容看不懂", kind="bad_output")
    if not text:
        raise AIError("全模态模型没给文字", kind="bad_output")
    return parse_two_lines(text)


def parse_two_lines(raw: str) -> dict:
    """把「听到：… / 回复：…」拆开。

    模型偶尔不听话（只给回复、或者两行揉成一段）。这时候**宁可把整段当回复**，
    也不要因为格式不对把话吞掉——孩子等的是回应，记忆是附产品。

    W3 引导回复是一段 JSON，可能跨多行；`回复：` 之后的全部内容都收进来，
    不能只取第一行再让校验器把残缺 JSON 判死。
    """
    said, reply = "", ""
    lines = (raw or "").splitlines()
    for index, line in enumerate(lines):
        line = line.strip()
        if line.startswith("听到：") or line.startswith("听到:"):
            said = line[3:].strip()
        elif line.startswith("回复：") or line.startswith("回复:"):
            reply = "\n".join(part for part in ([line[3:].strip()] + lines[index + 1:])
                              if part.strip()).strip()
            break
    if not reply:
        return {"said": "", "reply": (raw or "").strip()}
    return {"said": said, "reply": reply}


async def transcribe_only(
    audio: bytes,
    *,
    timeout: float = 30.0,
    filename: str = "voice.webm",
) -> str:
    """只做一次 ASR，不生成回复。

    W2-3 要求先拿到最终转写文本、由 `resolve_teaching_intent` 定教学路径，
    再让模型生成回复；旧的「一次调用同时转写+回复」做不到这一点，所以语音入口
    先走这一趟。失败抛 AIError，调用方回退到老链路。
    """
    if not audio:
        raise AIError("没收到录音", kind="bad_request")
    if len(audio) > MAX_AUDIO_BYTES:
        raise AIError("录音太长了", kind="bad_request")

    key, base, model = _config()
    if not key:
        raise AIError("没配置全模态模型密钥", kind="config")

    fmt = _audio_format(filename, audio[:32])
    content = [
        {"type": "input_audio", "input_audio": {
            "data": base64.b64encode(audio).decode("ascii"), "format": fmt}},
        {"type": "text", "text": (
            "只转写上面这段孩子说的话，不要回复、不要解释、不要补充。"
            "严格只输出一行：听到：<孩子原话>")},
    ]
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": "你是一个只做语音转写的助手，不回答孩子的问题。"},
            {"role": "user", "content": content},
        ],
        "temperature": 0.1,
        "max_tokens": 300,
        "thinking": {"type": "disabled"},
    }
    url = base + "/chat/completions"
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, json=payload, headers=headers)
    except httpx.TimeoutException:
        raise AIError("语音转写太久没回话", kind="timeout")
    except httpx.HTTPError as exc:
        raise AIError(f"连不上语音转写：{exc.__class__.__name__}", kind="upstream")

    if resp.status_code in (401, 403):
        raise AIError("全模态模型密钥无效", kind="config")
    if resp.status_code >= 400:
        detail = (resp.text or "")[:160]
        raise AIError(f"语音转写报错（{resp.status_code}）：{detail}", kind="upstream")
    try:
        data = resp.json()
        text = (data["choices"][0]["message"].get("content") or "").strip()
    except (KeyError, IndexError, ValueError):
        raise AIError("语音转写返回的内容看不懂", kind="bad_output")
    if not text:
        raise AIError("语音转写没给文字", kind="bad_output")
    if text.startswith("听到：") or text.startswith("听到:"):
        text = text[3:].strip()
    if not text:
        raise AIError("语音转写结果为空", kind="bad_output")
    return text
