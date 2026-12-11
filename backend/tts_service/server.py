"""本地 TTS 服务（MeloTTS / Piper，2026-12-09 改造为分段合成）

**为什么改**：整段合成 115 字要 8.7 秒才出声（MeloTTS 实测），孩子等不起。
按语义+预估时长切段后，首段 1.4~1.6 秒就能开口，后面各段在播放的同时顺序合成。

**一个模型实例、顺序合成**（不并行）：
  两个实例并行只快 1.33 倍，却要多驻留一份 183MB 模型（实测），不值得。

**接口**
    POST   /tts                        {"text","speed"}          → audio/wav（整段，回退用）
    POST   /tasks                      {"text","speed","session_id"}
                                       → {"task_id","segments":[...]}（切好段，不合成）
    GET    /tasks/{task_id}/segments/{i}                          → audio/wav（第 i 段）
    DELETE /tasks/{task_id}                                       → 取消（旧会话不再出声）
    GET    /health · POST /warmup

**回退**：`TTS_ENGINE=piper` 一键换回 Piper；`POST /tts` 整段模式不受分段影响。
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from dataclasses import dataclass, field

from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field

from engines import EngineError, build_engine
from splitter import estimate_seconds, split_text, visible_chars

app = FastAPI(title="pc-local-tts")

MAX_CHARS = int(os.environ.get("TTS_MAX_CHARS", "300"))
MAX_SEGMENTS = int(os.environ.get("TTS_SEG_MAX", "6"))
SEG_TARGET_SEC = float(os.environ.get("TTS_SEG_TARGET_SEC", "4.0"))
SEG_MIN_FIRST_SEC = float(os.environ.get("TTS_SEG_MIN_FIRST_SEC", "2.0"))
DEFAULT_SPEED = float(os.environ.get("TTS_SPEED", "1.0"))
TASK_TTL = float(os.environ.get("TTS_TASK_TTL_SEC", "180"))
MAX_TASKS = int(os.environ.get("TTS_MAX_TASKS", "8"))

_engine = build_engine()
_synth_lock = threading.Lock()          # 单实例顺序合成：同一时刻只跑一个推理
_tasks_lock = threading.Lock()
_tasks: dict[str, "Task"] = {}


@dataclass
class Task:
    id: str
    session_id: str
    text: str
    speed: float
    segments: list[str]
    created: float = field(default_factory=time.time)
    cancelled: bool = False
    audio: dict[int, bytes] = field(default_factory=dict)   # 合成过的段缓在内存里


class SpeakRequest(BaseModel):
    text: str = Field(..., min_length=1)
    speed: float = Field(1.0, ge=0.5, le=2.0)


class TaskRequest(BaseModel):
    text: str = Field(..., min_length=1)
    speed: float = Field(1.0, ge=0.5, le=2.0)
    session_id: str = ""
    max_segments: int | None = Field(None, ge=1, le=12)


def _prune() -> None:
    with _tasks_lock:
        now = time.time()
        dead = [k for k, t in _tasks.items() if t.cancelled or now - t.created > TASK_TTL]
        for k in dead:
            _tasks.pop(k, None)
        while len(_tasks) > MAX_TASKS:
            oldest = min(_tasks.items(), key=lambda kv: kv[1].created)[0]
            _tasks.pop(oldest, None)


def _get_task(task_id: str) -> Task:
    with _tasks_lock:
        task = _tasks.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在或已过期")
    if task.cancelled:
        raise HTTPException(status_code=409, detail="任务已取消")
    return task


def _synth(text: str, speed: float) -> bytes:
    """单实例顺序合成 + 取消感知。"""
    try:
        with _synth_lock:
            return _engine.synthesize(text, speed)
    except EngineError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"合成失败：{exc.__class__.__name__}: {exc}") from exc


@app.get("/health")
def health():
    return {
        "ok": True,
        "loaded": _engine_is_loaded(),
        "engine": _engine.name,
        "model": _engine.model,
        "sample_rate": (getattr(_engine, "sample_rate", None) if _engine_is_loaded() else None),
        "segments": {"max": MAX_SEGMENTS, "target_sec": SEG_TARGET_SEC,
                     "min_first_sec": SEG_MIN_FIRST_SEC},
        "task_mode": True,
    }


def _engine_is_loaded() -> bool:
    return getattr(_engine, "_voice", None) is not None or getattr(_engine, "_tts", None) is not None


@app.post("/warmup")
def warmup():
    try:
        _engine.load()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"{exc.__class__.__name__}: {exc}") from exc
    # 真跑一句：把分词器/查表这些一次性初始化也做掉
    try:
        _synth("你好。", DEFAULT_SPEED)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"预热失败：{exc}") from exc
    return {"ok": True, "loaded": True, "engine": _engine.name}


@app.post("/tts")
def tts(req: SpeakRequest):
    """整段合成（回退模式，也让老调用方继续工作）。"""
    text = (req.text or "").strip()
    if not text:
        raise HTTPException(status_code=422, detail="没有文字")
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS]
    data = _synth(text, req.speed)
    if len(data) < 128:
        raise HTTPException(status_code=500, detail="合成出来是空的")
    return Response(content=data, media_type="audio/wav")


@app.post("/tasks")
def create_task(req: TaskRequest):
    """切好段，先不合成：让第一段请求最早到、最早出声。"""
    text = (req.text or "").strip()
    if not text:
        raise HTTPException(status_code=422, detail="没有文字")
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS]
    _prune()

    segs = split_text(
        text,
        speed=req.speed,
        max_segments=min(req.max_segments or MAX_SEGMENTS, MAX_SEGMENTS),
        target_seconds=SEG_TARGET_SEC,
        min_first_seconds=SEG_MIN_FIRST_SEC,
    )
    if not segs:
        raise HTTPException(status_code=422, detail="切不出段落")

    task_id = uuid.uuid4().hex
    task = Task(id=task_id, session_id=req.session_id, text=text, speed=req.speed, segments=segs)
    with _tasks_lock:
        _tasks[task_id] = task

    return {
        "task_id": task_id,
        "engine": _engine.name,
        "speed": req.speed,
        "total_chars": visible_chars(text),
        "segments": [
            {"index": i, "text": s, "chars": visible_chars(s),
             "est_seconds": round(estimate_seconds(s, req.speed), 2)}
            for i, s in enumerate(segs)
        ],
    }


@app.get("/tasks/{task_id}/segments/{index}")
def get_segment(task_id: str, index: int):
    task = _get_task(task_id)
    if index < 0 or index >= len(task.segments):
        raise HTTPException(status_code=404, detail="段落下标越界")
    cached = task.audio.get(index)
    if cached is None:
        cached = _synth(task.segments[index], task.speed)
        # 合成完再查一次取消：旧任务算回来了也不许出声
        if task.cancelled:
            raise HTTPException(status_code=409, detail="任务已取消")
        task.audio[index] = cached
    return Response(
        content=cached,
        media_type="audio/wav",
        headers={"Cache-Control": "no-store", "X-Task-Id": task.id, "X-Segment-Index": str(index)},
    )


@app.delete("/tasks/{task_id}")
def cancel_task(task_id: str):
    with _tasks_lock:
        task = _tasks.get(task_id)
        if task is None:
            return {"ok": True, "cancelled": False, "reason": "任务不存在（可能已过期）"}
        task.cancelled = True
        task.audio.clear()
    return {"ok": True, "cancelled": True}
