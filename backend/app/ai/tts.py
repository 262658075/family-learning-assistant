"""火山「豆包语音」合成（TTS）。

两个域，认的 key 不一样（2026-12-06 实测）：

- **plan 域**（订阅个人版专用）：`POST {base}/tts/unidirectional`
  - `ark-a09b...` 这种 key 能用；响应是**单个 JSON**，`data` 字段就是整段 base64 mp3
  - 必须带 `X-Api-Resource-Id: seed-tts-2.0`
- **标准域**（按量付费）：`https://voice.cn-beijing.volces.com/api/v3/text-to-speech/{voice}/streaming`
  - 需要豆包语音控制台的 key，响应是 JSONL 事件流

没配 key 时退回 edge-tts（免 key）；两者都不可用才报错，前端会退回浏览器朗读。
"""
import base64
import json
import os
import urllib.error
import urllib.request
import uuid

DEFAULT_BASE = "https://openspeech.bytedance.com/api/v3/plan"
DEFAULT_SPEAKER = "zh_female_xiaohe_uranus_bigtts"
DEFAULT_RESOURCE = "seed-tts-2.0"
DEFAULT_MODEL = "doubao-seed-tts-3.0"
MAX_TEXT = 120          # 单次合成上限（约一句半）：火山整段生成很慢，宁可分段合成
CACHE_DIR = os.environ.get("TTS_CACHE_DIR", "/app/.cache/tts")   # 持久卷，容器重建不丢


class TTSError(RuntimeError):
    """语音合成不可用（未配置 / 供应商报错）。"""


def _config():
    key = os.environ.get("VOLC_TTS_KEY", "").strip()
    base = os.environ.get("VOLC_TTS_BASE", DEFAULT_BASE).rstrip("/")
    speaker = os.environ.get("VOLC_TTS_VOICE", DEFAULT_SPEAKER).strip()
    resource = os.environ.get("VOLC_TTS_RESOURCE", DEFAULT_RESOURCE).strip()
    return key, base, speaker, resource


def available() -> bool:
    if _config()[0]:
        return True
    try:
        import edge_tts  # noqa: F401
        return True
    except ImportError:
        return False


def _cache_path(text: str) -> str:
    import hashlib

    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]
    return os.path.join(CACHE_DIR, digest + ".mp3")


def _save_cache(path: str, audio: bytes) -> None:
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(audio)
    except OSError:
        pass


def _synthesize_volc(text: str, key: str, base: str, speaker: str, resource: str) -> bytes:
    """火山 plan 域：一次请求返回整段 base64 mp3。"""
    payload = {"req_params": {
        "text": text,
        "speaker": speaker,
        "audio_params": {"format": "mp3", "sample_rate": 24000, "speech_rate": -10},
    }}
    req = urllib.request.Request(
        f"{base}/tts/unidirectional",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST",
    )
    req.add_header("X-Api-Key", key)
    req.add_header("X-Api-Resource-Id", resource)
    req.add_header("Content-Type", "application/json")
    req.add_header("X-Api-Request-Id", str(uuid.uuid4()))
    req.add_header("X-Control-Require-Usage-Tokens-Return", "*")

    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:200].decode("utf-8", "replace")
        raise TTSError(f"语音合成失败：HTTP {exc.code} {detail}") from exc
    except urllib.error.URLError as exc:
        raise TTSError(f"连不上语音合成服务：{exc.reason}") from exc

    # 正常是单个 JSON：{"code":0,"data":"<base64 mp3>"}
    try:
        body = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        body = None

    if isinstance(body, dict):
        if body.get("code") not in (0, None):
            raise TTSError(f"语音合成失败：{body.get('message') or body.get('code')}")
        data = body.get("data")
        if data:
            try:
                return base64.b64decode(data)
            except Exception as exc:               # noqa: BLE001
                raise TTSError(f"音频解码失败：{exc}") from exc
        if body.get("audio"):
            return base64.b64decode(body["audio"])
        raise TTSError("语音合成没有返回音频")

    # 兼容 JSONL 事件流：每行一个 {"audio": "<base64>"}
    chunks = []
    for line in raw.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("data:"):
            line = line[5:].strip()
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("audio"):
            chunks.append(event["audio"])
    if not chunks:
        raise TTSError("语音合成没有返回音频")
    return b"".join(base64.b64decode(c) for c in chunks)


def _synthesize_edge(text: str) -> bytes:
    """微软 Edge 语音：免 key；网络到不了微软会失败。"""
    import asyncio
    import tempfile

    try:
        import edge_tts
    except ImportError as exc:
        raise TTSError("没装 edge-tts") from exc

    voice = os.environ.get("EDGE_TTS_VOICE", "zh-CN-XiaoxiaoNeural")
    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as fh:
        path = fh.name
    try:
        asyncio.run(edge_tts.Communicate(text, voice).save(path))
        data = open(path, "rb").read()
        if not data:
            raise TTSError("edge-tts 没有返回音频")
        return data
    except TTSError:
        raise
    except Exception as exc:                       # noqa: BLE001
        raise TTSError(f"edge-tts 失败：{exc}") from exc
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def synthesize(text: str) -> bytes:
    """把一段文字合成 mp3 字节。失败抛 TTSError（调用方转 503）。"""
    key, base, speaker, resource = _config()
    text = (text or "").strip()
    if not text:
        raise TTSError("没有要读的文字")
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT]

    cache = _cache_path(text)
    if os.path.exists(cache):
        try:
            data = open(cache, "rb").read()
            if data:
                return data
        except OSError:
            pass

    # 本地优先（MeloTTS 中文约 90ms，云端要 2–3 秒）。
    # 没配 LOCAL_TTS_URL、容器停了、报错，一律静默回退云端。
    from app.ai import tts_local
    local = tts_local.synthesize_sync(text)
    if local is not None:
        audio, _fmt = local        # 格式交给浏览器自己认（wav/mp3 都能播）
        _save_cache(cache, audio)
        return audio

    audio = None
    if key:
        try:
            audio = _synthesize_volc(text, key, base, speaker, resource)
        except TTSError:
            audio = None       # 火山挂了再试 edge
    if audio is None:
        audio = _synthesize_edge(text)

    _save_cache(cache, audio)
    return audio
