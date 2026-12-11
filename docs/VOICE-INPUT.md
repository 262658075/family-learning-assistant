# 语音输入（孩子不会打字时用）

> 2026-12-06 加。**录音会传到家里的电脑上转写**——下面把每个环节说清楚，别用「不落库」一句话糊过去。

## 孩子怎么用

> 2026-12-10 起：孩子端只保留 **🎧 连续对话**；单独的小话筒按钮因为功能重复已移除。

1. 聊天页输入框右边有个 **🎧**；
2. 点一下开始连续对话（再点一下退出）；
3. 说完会自动转文字并发出去，回复会自动朗读；
4. 如果全模态那一路没成，会退回本地转写，文字填进输入框后自动发送；没听清就继续听。

## 数据到底怎么走（精确版）

1. 手机上录音，通过**家庭局域网**上传到家里这台电脑；
2. 在电脑上（Docker 容器里）用 **faster-whisper 本地转写**——音频**不发给 AI 模型供应商，也不发给浏览器厂商的语音识别服务**；
3. 录音**写入临时文件，转写完立即删除**；**不写入业务数据库**，聊天记录里只有你确认发送后的文字；
4. **首次使用需要联网下载模型文件**（之后离线可用）；
5. 孩子确认发送后，文字才走正常聊天接口发给火山引擎 Ark——**那一步和打字发送是一样的**。

一句话：**录音不出家门；但确认发送的文字，和打字一样会发给模型供应商。**

## 现在能不能用

- **手机**：`https://<LAN_HOST>`（装一次 Caddy 本地根证书；LAN 配置见根目录 README）；
- **电脑**：`http://127.0.0.1:8000` 也能录（本机是安全上下文）；
- 不装证书 / 用 http 打开手机端，麦克风会被浏览器拒绝，页面会提示。

## 装转写引擎（已装好）

依赖已经写进镜像（`backend/Dockerfile` 装 `requirements-asr.txt`），**不用再手动装**。换机器时 `docker compose build api` 就会带上。

```bash
# 换模型大小：改 compose 的 api.environment.ASR_MODEL_SIZE，再重建/重启
docker compose up -d api
```

## 三个真实踩过的坑（换环境会再遇到）

1. **huggingface 直连不通** → compose 已设 `HF_ENDPOINT=https://hf-mirror.com`（容器实测 hf-mirror 200、huggingface.co 不可达）；
2. **PyAV 版本**：`faster-whisper 1.2` 调用 `av.open(..., metadata_errors=...)`，而 `av 13+` 移除了这个参数 → `requirements-asr.txt` 锁 `av>=11,<13`；不锁会报 `open() got an unexpected keyword argument 'metadata_errors'`；
3. **模型缓存目录权限**：卷挂到 `/app/.cache/huggingface`，Dockerfile 里先 `mkdir + chown app:app`，否则非 root 的 app 用户写不进去（`Permission denied`）。

## 模型文件位置

`whisper_cache` 卷 → 容器内 `/app/.cache/huggingface`。实测 base 模型约 142MB；首次转写时下载，之后离线可用；重建容器不重下。

- 默认 `base`；`small` 更准也更慢更大；
- **模型实际体积不写死**，以缓存目录实际占用为准（首次下载需要网络）；
- `docker compose exec -T api -e ASR_MODEL_SIZE=small ...` 这种写法只对那一条命令生效，**不会改常驻容器**。

## 接口

`POST /api/v1/children/{child_id}/transcribe`（multipart，字段 `file`）

- 权限：需要该孩子的 `send_message`；
- 格式白名单：`audio/webm`、`audio/ogg`、`audio/mp4`、`audio/wav`、`audio/mpeg`、`audio/x-m4a`、`audio/aac`；其他返回 422；
- **同时只跑一段转写**（信号量 1），忙的时候返回 429「稍等一下」；
- Caddy 层还有 10MB 请求体上限兜底；
- 上传后会**解码一帧**做真实音频校验：不是音频 → 422；解码库缺失 → 503；
- **边界**：只解码第一帧，不代表整段音频都有效——第一帧正常、后面数据损坏的文件仍可能在转写阶段失败；这是轻量探测的取舍，不是完整音频校验；
- **分块读取**，累计超过 8MB 立即 413（不信请求头里的 size）；
- 未装引擎 503，detail 是安装命令；
- 转写放线程池跑，不阻塞其他请求；
- 返回 `{"text": "..."}`，**不自动发消息**。

## 为什么不直接用浏览器语音识别

Chrome 的 `webkitSpeechRecognition` 要求安全上下文（https 或 localhost），而且会把音频发到浏览器厂商的服务器——和「家里自己转写」的取向不一致。
