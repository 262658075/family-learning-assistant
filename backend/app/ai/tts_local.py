"""本地 TTS 客户端（MeloTTS 容器，2026-12-08）

**为什么加它**：云端 TTS 不管多短都要 2–3 秒（实测 6 字 2.77s / 35 字 3.33s），
这是网络往返 + 合成启动的固定成本，压不下去。本地 MeloTTS 在 i7-10700 上
中文约 90ms——省的是整整两秒。

**默认关，开了才用**：`LOCAL_TTS_URL` 没配就走云端。
容器没起来 / 报错 / 超时，一律**静默回退云端**——孩子不该因为本地服务挂了就没声音。
"""
import logging
import os

import httpx

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 8.0    # 本地合成正常 <1s；超过这个说明它卡住了，赶紧回退
TASK_TIMEOUT = 5.0       # 建任务只是切段，不该慢
SEGMENT_TIMEOUT = float(os.environ.get("LOCAL_TTS_SEG_TIMEOUT", "25"))


def _base() -> str:
    return (os.environ.get("LOCAL_TTS_URL") or "").rstrip("/")


def default_speed() -> float:
    """给孩子的默认语速。MeloTTS speed=1.0 是 4.95 字/秒（比小雅快），
    0.75 大约 3.7 字/秒，接近讲题该有的慢速。走环境变量，随时能改。"""
    try:
        v = float(os.environ.get("LOCAL_TTS_SPEED", "0.75"))
    except ValueError:
        return 0.75
    return v if 0.5 <= v <= 2.0 else 0.75


def _synth_timeout(text: str) -> float:
    """整段合成要多久，超时就得给多久——不然长句会被误判成「本地挂了」跳云端换音色。

    Melo RTF ≈0.38、0.75 语速下约 3.7 字/秒 → 每秒音频约 0.4 秒合成。
    """
    chars = len(text or "")
    return max(DEFAULT_TIMEOUT, min(30.0, 3.0 + chars * 0.11))


def available() -> bool:
    return bool(_base())


async def synthesize(text: str, *, timeout: float | None = None) -> bytes | None:
    """合成一段音频；不可用或失败返回 None（调用方据此回退云端）。"""
    base = _base()
    if not base or not (text or "").strip():
        return None
    if timeout is None:
        timeout = _synth_timeout(text)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(f"{base}/tts", json={"text": text.strip(),
                                                          "speed": default_speed()})
    except httpx.TimeoutException:
        logger.warning("本地 TTS 超时，回退云端")
        return None
    except httpx.HTTPError as exc:
        logger.warning("本地 TTS 连不上（%s），回退云端", exc.__class__.__name__)
        return None

    if resp.status_code != 200:
        logger.warning("本地 TTS 返回 %s，回退云端", resp.status_code)
        return None
    data = resp.content
    if not data or len(data) < 128:
        logger.warning("本地 TTS 返回的内容太小（%s 字节），当成失败", len(data))
        return None
    return data


async def warmup() -> bool:
    """容器起好后主动预热一次，免得孩子第一句话等模型加载。"""
    base = _base()
    if not base:
        return False
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(f"{base}/warmup")
        return resp.status_code == 200
    except httpx.HTTPError:
        return False


async def health() -> dict:
    base = _base()
    if not base:
        return {"available": False, "reason": "没配 LOCAL_TTS_URL"}
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{base}/health")
        return {"available": resp.status_code == 200, **(resp.json() if resp.status_code == 200 else {})}
    except (httpx.HTTPError, ValueError) as exc:
        return {"available": False, "reason": exc.__class__.__name__}


def synthesize_sync(text: str, *, timeout: float | None = None) -> tuple[bytes, str] | None:
    """同步版：给 `tts.synthesize()`（同步）用。返回 (音频, 格式)。

    失败返回 None，调用方接着走云端——本地挂了不该让孩子没声音。
    """
    base = _base()
    if not base or not (text or "").strip():
        return None
    if timeout is None:
        timeout = _synth_timeout(text)
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(f"{base}/tts", json={"text": text.strip(),
                                                   "speed": default_speed()})
    except httpx.TimeoutException:
        logger.warning("本地 TTS 超时，回退云端")
        return None
    except httpx.HTTPError as exc:
        logger.warning("本地 TTS 连不上（%s），回退云端", exc.__class__.__name__)
        return None

    if resp.status_code != 200:
        logger.warning("本地 TTS 返回 %s，回退云端", resp.status_code)
        return None
    data = resp.content
    if not data or len(data) < 128:
        logger.warning("本地 TTS 内容太小（%s 字节），当成失败", len(data))
        return None
    # 按 content-type 认格式：MeloTTS 出 wav，将来换模型出 mp3 也认得
    ctype = (resp.headers.get("content-type") or "").lower()
    fmt = "wav" if "wav" in ctype else "mp3"
    return data, fmt


# ---------------------------------------------------------------------------
# 分段合成（2026-12-09）
#   POST /tasks 只切段不合成 → 首段请求最早发出；GET 每段单独取；DELETE 取消。
#   本地服务不可用时全部返回 None/False，调用方回退整段或浏览器朗读。
# ---------------------------------------------------------------------------
async def create_task(text: str, *, speed: float | None = None,
                      session_id: str | None = None) -> dict | None:
    """建一个朗读任务，返回切好的段落表；不可用/失败返回 None。"""
    base = _base()
    if not base or not (text or "").strip():
        return None
    payload: dict = {"text": text.strip()}
    payload["speed"] = float(speed) if speed else default_speed()
    if session_id:
        payload["session_id"] = session_id
    try:
        async with httpx.AsyncClient(timeout=TASK_TIMEOUT) as client:
            resp = await client.post(f"{base}/tasks", json=payload)
    except (httpx.TimeoutException, httpx.HTTPError) as exc:
        logger.warning("本地 TTS 建任务失败（%s），回退整段", exc.__class__.__name__)
        return None
    if resp.status_code != 200:
        logger.warning("本地 TTS 建任务返回 %s，回退整段", resp.status_code)
        return None
    try:
        meta = resp.json()
    except ValueError:
        return None
    if not meta.get("task_id") or not meta.get("segments"):
        return None
    return meta


async def fetch_segment(task_id: str, index: int, *, timeout: float | None = None) -> bytes | None:
    """取第 index 段音频（wav）。任务被取消时服务端回 409，这里返回 None。"""
    base = _base()
    if not base or not task_id:
        return None
    try:
        async with httpx.AsyncClient(timeout=timeout or SEGMENT_TIMEOUT) as client:
            resp = await client.get(f"{base}/tasks/{task_id}/segments/{index}")
    except (httpx.TimeoutException, httpx.HTTPError) as exc:
        logger.warning("取第 %d 段失败（%s）", index, exc.__class__.__name__)
        return None
    if resp.status_code != 200:
        logger.info("第 %d 段返回 %s（可能已取消）", index, resp.status_code)
        return None
    data = resp.content
    if not data or len(data) < 128:
        return None
    return data


async def cancel_task(task_id: str) -> bool:
    """取消任务：服务端立刻标记，后续段一律 409，旧会话不会漏音。"""
    base = _base()
    if not base or not task_id:
        return False
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.delete(f"{base}/tasks/{task_id}")
        return resp.status_code == 200
    except (httpx.TimeoutException, httpx.HTTPError):
        return False
