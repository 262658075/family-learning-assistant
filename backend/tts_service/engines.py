"""两个本地引擎，同一个接口：`load()` / `synthesize(text, speed) -> wav bytes`

- **Piper**：线上现用（zh_CN-huayan-medium），只要 onnnxruntime，60MB，每句 0.1~0.3 秒。
- **MeloTTS**：更准（ASR 回环 CER 2.9% vs Piper 3.9%），更温柔；走 sherpa-onnx 的
  ONNX 版（**不带 PyTorch、不带 MeCab**）——之前容器里 500 的根因是它强制初始化
  日语分词器要 unidic 的 mecabrc；换成 sherpa-onnx 后这层依赖没了。

**speed 语义统一**：1.0 = 正常，越小越慢。
  - Melo：直接传 sherpa 的 `speed`（实测 0.72 → 3.82 字/秒，1.0 → 4.95 字/秒）
  - Piper：转成 `length_scale = 1/speed`（Piper 是越大越慢，方向相反）
"""
from __future__ import annotations

import array
import io
import os
import threading
import wave

DEFAULT_PIPER_MODEL = "/srv/voices/zh_CN-huayan-medium.onnx"
DEFAULT_MELO_DIR = "/srv/voices/melo"


class EngineError(RuntimeError):
    pass


def _wav_bytes(samples, sample_rate: int) -> bytes:
    arr = array.array(
        "h",
        [int(max(-1.0, min(1.0, float(s))) * 32767) for s in samples],
    )
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(arr.tobytes())
    return buf.getvalue()


class PiperEngine:
    name = "piper"

    def __init__(self, model_path: str = DEFAULT_PIPER_MODEL):
        self.model_path = model_path
        self._voice = None
        self._lock = threading.Lock()

    @property
    def model(self) -> str:
        return os.path.basename(self.model_path)

    @property
    def sample_rate(self) -> int:
        self.load()
        cfg = getattr(self._voice, "config", None)
        return int(getattr(cfg, "sample_rate", 22050) or 22050)

    def load(self):
        if self._voice is not None:
            return self._voice
        with self._lock:
            if self._voice is not None:
                return self._voice
            from piper import PiperVoice

            if not os.path.exists(self.model_path):
                raise EngineError(f"Piper 模型不在：{self.model_path}")
            self._voice = PiperVoice.load(self.model_path)
        return self._voice

    def synthesize(self, text: str, speed: float = 1.0) -> bytes:
        voice = self.load()
        from piper.voice import SynthesisConfig

        length_scale = 1.0 / speed if speed and speed > 0 else 1.0
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            voice.synthesize_wav(text, wf, syn_config=SynthesisConfig(length_scale=length_scale))
        return buf.getvalue()


class MeloEngine:
    name = "melo"

    def __init__(self, model_dir: str = DEFAULT_MELO_DIR, num_threads: int = 2):
        self.model_dir = model_dir
        self.num_threads = num_threads
        self._tts = None
        self._lock = threading.Lock()

    @property
    def model(self) -> str:
        return os.path.basename(os.path.normpath(self.model_dir))

    def load(self):
        if self._tts is not None:
            return self._tts
        with self._lock:
            if self._tts is not None:
                return self._tts
            import sherpa_onnx

            d = self.model_dir
            model = os.path.join(d, "model.onnx")
            if not os.path.exists(model):
                raise EngineError(f"MeloTTS 模型不在：{d}")
            fsts = ",".join(
                os.path.join(d, x)
                for x in ("number.fst", "date.fst", "phone.fst", "new_heteronym.fst")
                if os.path.exists(os.path.join(d, x))
            )
            cfg = sherpa_onnx.OfflineTtsConfig(
                model=sherpa_onnx.OfflineTtsModelConfig(
                    vits=sherpa_onnx.OfflineTtsVitsModelConfig(
                        model=model,
                        lexicon=os.path.join(d, "lexicon.txt"),
                        tokens=os.path.join(d, "tokens.txt"),
                        dict_dir=os.path.join(d, "dict"),
                        data_dir="",
                    ),
                    num_threads=self.num_threads,
                    provider="cpu",
                    debug=False,
                ),
                rule_fsts=fsts,
                max_num_sentences=1,
            )
            self._tts = sherpa_onnx.OfflineTts(cfg)
        return self._tts

    def synthesize(self, text: str, speed: float = 1.0) -> bytes:
        tts = self.load()
        audio = tts.generate(text, sid=0, speed=float(speed) if speed and speed > 0 else 1.0)
        sr = int(getattr(audio, "sample_rate", 44100) or 44100)
        return _wav_bytes(audio.samples, sr)


def build_engine(kind: str | None = None):
    """按 TTS_ENGINE 建引擎；认不出来就退回 piper（不许没声音）。"""
    kind = (kind or os.environ.get("TTS_ENGINE") or "piper").strip().lower()
    if kind == "melo":
        return MeloEngine(
            os.environ.get("MELO_MODEL_DIR", DEFAULT_MELO_DIR),
            num_threads=int(os.environ.get("MELO_THREADS", "2")),
        )
    if kind == "piper":
        return PiperEngine(os.environ.get("PIPER_MODEL", DEFAULT_PIPER_MODEL))
    return PiperEngine(os.environ.get("PIPER_MODEL", DEFAULT_PIPER_MODEL))
