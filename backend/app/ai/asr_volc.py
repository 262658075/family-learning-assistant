"""火山「豆包语音」录音文件识别（AUC）。

**2026-12-07 实测可用的那条路**（局域网部署也能用）：

    POST https://openspeech.bytedance.com/api/v3/auc/bigmodel/submit   ← 提交任务
    POST https://openspeech.bytedance.com/api/v3/auc/bigmodel/query    ← 轮询结果

关键三条（错一条就 401 / 400）：
1. Header 必须有 **`X-Api-App-Id`**（控制台的 appid，如 7172644959）
2. Header `Authorization: Bearer <key>` + `X-Api-Resource-Id: volc.seedasr.auc`
3. 音频可以 **base64 直接塞 `audio.data`**——不需要公网 URL（这点很重要：
   官方示例只给了 `audio.url`，但我们局域网部署根本没有公网地址）

对外只暴露 `transcribe(path) -> str`，和本地 whisper 签名一致，调用方不用改。
"""
import base64
import json
import os
import time
import urllib.error
import urllib.request
import uuid

DEFAULT_HOST = "https://openspeech.bytedance.com"
RESOURCE_ID = "volc.seedasr.auc"
MAX_BYTES = 8 * 1024 * 1024        # 太大就别硬塞了，交给上层回落本地
POLL_TIMES = 15
POLL_INTERVAL = 1.2


class ASRError(RuntimeError):
    """识别不可用（未配置 / 连不上 / 服务端报错）。"""


def _config():
    key = os.environ.get("ASR_VOLC_KEY", "").strip() or os.environ.get("VOLC_TTS_KEY", "").strip()
    appid = os.environ.get("ASR_VOLC_APP_ID", "").strip()
    host = os.environ.get("ASR_VOLC_HOST", DEFAULT_HOST).rstrip("/")
    return key, appid, host


def available() -> bool:
    key, appid, _host = _config()
    return bool(key) and bool(appid)


def _guess_format(path: str, head: bytes) -> str:
    """按文件头判断格式——AUC 靠这个字段解码，猜错就全错。"""
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    if head[:4] == b"RIFF" and b"WAVE" in head[:20]:
        return "wav"
    if head[:3] == b"ID3" or (head[0] == 0xFF and head[1] & 0xE0 == 0xE0):
        return "mp3"
    if head[:4] == b"OggS":
        return "ogg"
    if head[4:8] == b"ftyp":
        return "m4a"
    if head[:4] == b"\x1aE\xdf\xa3":
        return "webm"
    if head[0:1] == b"\x1a":
        return "webm"
    if ext in ("mp3", "wav", "ogg", "m4a", "webm", "aac", "flac"):
        return ext
    return "mp3"


def _to_audio_bytes(path: str) -> tuple[bytes, str]:
    """**原样**读文件字节（不重编码）。

    2026-12-07 实测：自己重采样成 wav 会掉音质，把「十七」听成「时期」；
    直接传原始 mp3 就完全正确。所以这里只判断格式，不动数据。
    """
    try:
        data = open(path, "rb").read()
    except OSError as exc:
        raise ASRError(f"读不了音频文件：{exc}") from exc
    if not data:
        raise ASRError("音频文件是空的")
    if len(data) > MAX_BYTES:
        raise ASRError("录音太长了，先用本地识别")
    return data, _guess_format(path, data[:32])


def _call(path: str, body: dict, request_id: str, seq: str) -> tuple[int, dict, str]:
    key, appid, host = _config()
    req = urllib.request.Request(host + path,
                                 data=json.dumps(body).encode("utf-8"), method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("X-Api-App-Id", appid)
    req.add_header("Authorization", "Bearer " + key)
    req.add_header("X-Api-Resource-Id", RESOURCE_ID)
    req.add_header("X-Api-Request-Id", request_id)
    req.add_header("X-Api-Sequence", seq)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, dict(resp.headers), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read().decode("utf-8", "replace")
    except urllib.error.URLError as exc:
        raise ASRError(f"连不上语音识别服务：{exc.reason}") from exc


def _status(headers: dict) -> tuple[str, str]:
    norm = {k.lower(): v for k, v in headers.items()}
    return norm.get("x-api-status-code", ""), norm.get("x-api-message", "")


def transcribe(path: str, language: str = "zh") -> str:
    """转写一段录音。失败抛 ASRError（上层会回落本地 whisper）。"""
    if not available():
        raise ASRError("没配置火山语音识别（需要 ASR_VOLC_APP_ID 和 ASR_VOLC_KEY）")

    audio, fmt = _to_audio_bytes(path)
    payload = {
        "user": {"uid": "companion"},
        "audio": {
            "data": base64.b64encode(audio).decode("ascii"),
            "format": fmt,
            "codec": "raw",
            "rate": 16000,
            "bits": 16,
            "channel": 1,
        },
        "request": {
            "model_name": "bigmodel",
            "enable_itn": True,          # 「三十二」→「32」
            "enable_punc": True,
            "enable_ddc": False,
            "enable_speaker_info": False,
            "enable_channel_split": False,
            "show_utterances": False,
            "vad_segment": False,
            "sensitive_words_filter": "",
        },
    }

    request_id = str(uuid.uuid4())
    status, headers, body = _call("/api/v3/auc/bigmodel/submit", payload, request_id, "-1")
    code, message = _status(headers)
    if status >= 400 or (code and code != "20000000"):
        detail = body[:200] if body.strip() not in ("{}", "") else message
        raise ASRError(f"提交识别任务失败（{code or status}）：{detail}")

    for _ in range(POLL_TIMES):
        time.sleep(POLL_INTERVAL)
        status, headers, body = _call("/api/v3/auc/bigmodel/query", {}, request_id, "0")
        code, message = _status(headers)
        if code and code not in ("20000000", "20000001", "20000002"):
            raise ASRError(f"查询识别结果失败（{code}）：{message}")
        if not body or body.strip() == "{}":
            continue
        try:
            data = json.loads(body)
        except ValueError:
            continue
        result = data.get("result") or {}
        text = (result.get("text") or "").strip()
        if not text:
            for utt in (result.get("utterances") or []):
                text += (utt.get("text") or "")
            text = text.strip()
        if text:
            return text

    raise ASRError("识别超时，没拿到文字")
