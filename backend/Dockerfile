FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

# 不以 root 运行
RUN groupadd --gid 1001 app && useradd --uid 1001 --gid app --no-create-home --shell /usr/sbin/nologin app

WORKDIR /app
COPY requirements.txt requirements-asr.txt ./
RUN pip install --no-cache-dir -r requirements.txt
# 语音识别（本地转写）；模型缓存固定到 HF_HOME，方便挂卷持久化
ENV HF_HOME=/app/.cache/huggingface
RUN pip install --no-cache-dir -r requirements-asr.txt

COPY . .
RUN mkdir -p /app/.cache/huggingface && chown -R app:app /app

USER app
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=3s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2).status == 200 else 1)"
