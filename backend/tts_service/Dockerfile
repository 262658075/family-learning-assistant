# 本地 TTS 服务（MeloTTS 主力 / Piper 回退）
#
# **2026-12-09 改造**：主力换成 MeloTTS——走 sherpa-onnx 的 ONNX 版本，只吃
# onnnxruntime，**不带 PyTorch**，也不初始化日语分词器（之前容器 500 的根因
# 是 unidic 的 mecabrc，ONNX 版没有这层）。Piper 仍编进镜像：`TTS_ENGINE=piper`
# 一键回退，`POST /tts` 整段模式也照旧可用。
#
# 模型文件由 build context 带进来（voices/ 目录），构建时不需要联网。
#   voices/zh_CN-huayan-medium.onnx   Piper（60MB，回退用）
#   voices/melo/                      MeloTTS zh_en（183MB，主力）

FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
    PIP_TRUSTED_HOST=pypi.tuna.tsinghua.edu.cn \
    TTS_ENGINE=melo \
    PIPER_MODEL=/srv/voices/zh_CN-huayan-medium.onnx \
    MELO_MODEL_DIR=/srv/voices/melo \
    TTS_MAX_CHARS=300

WORKDIR /srv

# sherpa-onnx 的 onnxruntime 需要 libgomp（slim 镜像默认没有）
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY voices/ ./voices/
COPY engines.py splitter.py server.py ./

EXPOSE 8100
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8100/health', timeout=4).status==200 else 1)"

CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8100", "--workers", "1"]
