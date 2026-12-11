"""语音转文字（孩子不会打字时用）。

默认用 **faster-whisper 本地转写**：录音上传到家庭服务器，在本机转写；
不写入业务数据库，也不发给 AI 模型供应商或浏览器语音识别服务。
**首次使用需要联网下载模型文件**（之后离线可用）。

依赖与模型是两件事：
- Python 依赖：`pip install -r requirements-asr.txt`（或手动 `pip install faster-whisper`）；
- 模型文件：默认落在 `~/.cache/huggingface`；容器里把该目录挂成持久卷，重建容器就不用重下。

模型大小不写死：`base` 实际下载体积取决于模型仓库与转换格式，以缓存目录实际占用为准。
换模型：在 compose 的 api 服务里设 `ASR_MODEL_SIZE: small`，再重启（`-e` 只对一次性命令生效，不改常驻容器）。
"""
import os
import threading

_ASR_MODEL = None
_LOAD_LOCK = threading.Lock()
# 同时只跑一段转写：家庭小机器扛不住并发 CPU 推理
_ASR_SEM = threading.Semaphore(1)


def try_acquire() -> bool:
    return _ASR_SEM.acquire(blocking=False)


def release() -> None:
    _ASR_SEM.release()


class ASRError(RuntimeError):
    """语音识别不可用（未装依赖 / 模型加载失败）。"""


class ASRDependencyError(ASRError):
    """转写/探测所需的运行环境缺失（如 PyAV），属于服务端问题，不是用户文件问题。"""


def _load_model():
    global _ASR_MODEL
    if _ASR_MODEL is not None:
        return _ASR_MODEL
    with _LOAD_LOCK:                       # 首次并发请求只加载一次
        if _ASR_MODEL is not None:
            return _ASR_MODEL
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:         # pragma: no cover - 环境相关
            raise ASRError(
                "服务器还没装语音识别（faster-whisper）。在容器里执行："
                "docker compose exec -T api pip install -r requirements-asr.txt") from exc
        size = os.environ.get("ASR_MODEL_SIZE", "base")
        try:
            _ASR_MODEL = WhisperModel(size, device="cpu", compute_type="int8")
        except Exception as exc:           # noqa: BLE001
            raise ASRError(f"语音模型加载失败：{exc}") from exc
    return _ASR_MODEL


def probe(path: str) -> bool:
    """真实解码**一帧**：能打开、有音频流、且能解出帧才算音频（不信 Content-Type）。

    - 文件打不开 / 没有音频流 / 解码失败 → False（调用方回 422）
    - 解码库本身缺失 → 抛 ASRDependencyError（调用方回 503，别报成“格式不对”）
    """
    try:
        import av
    except ImportError as exc:             # pragma: no cover - 环境相关
        raise ASRDependencyError("音频解码库缺失（PyAV）") from exc
    try:
        with av.open(path) as container:
            stream = next((s for s in container.streams if s.type == "audio"), None)
            if stream is None:
                return False
            for _frame in container.decode(stream):   # 只解一帧，不整段解码
                return True
            return False
    except Exception:                      # noqa: BLE001 打不开/坏数据都算不是音频
        return False


def _provider() -> str:
    """`volc` 走火山流式识别（云端），`local` 走本地 whisper。默认 local。"""
    return (os.environ.get("ASR_PROVIDER", "local") or "local").strip().lower()


def transcribe(path: str, language: str = "zh") -> str:
    """转写音频。云端优先（配了的话），失败自动回落本地 whisper。"""
    if _provider() == "volc":
        try:
            from app.ai import asr_volc

            if asr_volc.available():
                return asr_volc.transcribe(path, language=language)
        except Exception as exc:                  # noqa: BLE001
            import logging
            logging.getLogger(__name__).warning("火山转写失败，回落本地：%s", exc)
    return _transcribe_local(path, language=language)


def _transcribe_local(path: str, language: str = "zh") -> str:
    """把一段音频转成文字。失败抛 ASRError（调用方转成 503）。

    这是**同步、CPU 密集**的调用，接口层必须放进线程池，别阻塞事件循环。
    """
    model = _load_model()
    try:
        segments, _info = model.transcribe(
            path,
            language=language,
            vad_filter=True,
            beam_size=1,          # CPU 上 beam=1 比 5 快 2~3 倍，中文准确率差别很小
            # whisper 对中文常输出繁体；用简体提示词把它拉回简体
            initial_prompt="以下是普通话的句子，请用简体中文输出。",
        )
        return "".join(seg.text for seg in segments).strip()
    except Exception as exc:               # noqa: BLE001
        raise ASRError(f"语音转写失败：{exc}") from exc
