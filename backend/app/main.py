from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from app.api.v1 import (
    ai_traces,
    assessments,
    attempts,
    audit,
    auth,
    chat,
    children,
    families,
    memories,
    permissions,
)
from app.core.config import settings
from app.core.request_context import (
    client_ip_from_scope, reset_device, set_device, user_agent_from_scope,
)

UI_FILE = Path(__file__).resolve().parent / "static" / "ui.html"
CHILD_UI = Path(__file__).resolve().parent / "static" / "child.html"
PARENT_UI = Path(__file__).resolve().parent / "static" / "parent.html"
CSS_FILE = Path(__file__).resolve().parent / "static" / "companion.css"
VOICE_JS = Path(__file__).resolve().parent / "static" / "voice.js"
PLAYER_JS = Path(__file__).resolve().parent / "static" / "audio-player.js"

TAGS_METADATA = [
    {"name": "系统", "description": "健康检查，确认服务还活着。"},
    {"name": "认证", "description": "注册家长账号、登录拿令牌、查看当前登录的是谁。"},
    {"name": "家庭", "description": "查看当前家庭信息。"},
    {"name": "孩子档案", "description": "创建、列出孩子档案。一个家庭可以有多个孩子。"},
    {"name": "聊天", "description": "给孩子开一段对话、发消息、看历史。原始消息只存不改，助理回复由模型生成。"},
    {"name": "记忆", "description": "模型只能提候选，入库一律 pending；家长/监护人审核后才可信。每条记忆都带来源。"},
]

app = FastAPI(
    title="家庭学习助理 · 接口文档",
    version="0.1.1",
    description=(
        "本地原型，**不要录入真实儿童资料**。\n\n"
        "## 怎么用这一页\n"
        "1. 先在「认证」里调 `POST /api/v1/auth/register` 注册家长账号（会自动建一个家庭）。\n"
        "2. 从返回结果里复制 `access_token`（一长串字符）。\n"
        "3. 点页面右上角的 **Authorize**，把令牌整串粘进去（**不要**自己加 `Bearer` 前缀），再点弹窗里的 Authorize。\n"
        "4. 现在就能调其它接口了。\n\n"
        "## 页面上那几个英文按钮是什么意思\n"
        "| 英文 | 中文 |\n"
        "|---|---|\n"
        "| Authorize | 填令牌（登录凭证） |\n"
        "| Try it out | 试一下 / 准备填写参数 |\n"
        "| Execute | 执行（真的发请求） |\n"
        "| Cancel | 取消 |\n"
        "| Server response | 服务器返回 |\n"
        "| Response body | 返回内容 |\n"
        "| Code | 状态码（200 成功 / 401 没登录 / 403 没权限 / 409 冲突 / 422 参数不对） |\n"
    ),
    openapi_tags=TAGS_METADATA,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class DeviceContextMiddleware:
    """把客户端 IP 与 User-Agent 写进 ContextVar，供审计层读取。

    纯 ASGI 中间件（不用 BaseHTTPMiddleware）：下游应用在同一个任务里跑，
    ContextVar 一定能传下去；BaseHTTPMiddleware 会另起任务，虽然通常也能传，但没必要赌。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        tokens = set_device(client_ip_from_scope(scope), user_agent_from_scope(scope))
        try:
            await self.app(scope, receive, send)
        finally:
            reset_device(tokens)


app.add_middleware(DeviceContextMiddleware)

app.include_router(auth.router, prefix="/api/v1")
app.include_router(families.router, prefix="/api/v1")
app.include_router(children.router, prefix="/api/v1")
app.include_router(chat.router, prefix="/api/v1")
app.include_router(memories.router, prefix="/api/v1")
app.include_router(permissions.router, prefix="/api/v1")
app.include_router(audit.router, prefix="/api/v1")
app.include_router(assessments.router, prefix="/api/v1")
app.include_router(assessments.detail_router, prefix="/api/v1")
app.include_router(attempts.router, prefix="/api/v1")
app.include_router(ai_traces.router, prefix="/api/v1")


@app.get("/static/audio-player.js", include_in_schema=False)
def audio_player_js():
    """Web Audio 播放器（替掉 <audio> 元素）。

    同样用 no-cache：这个文件一旦被手机缓存住旧版，整条朗读链路会**静默失效**
    （旧版没有 beginTurn，调用直接 TypeError，被上层 catch 吞掉——表现就是「没声」）。
    """
    return FileResponse(
        PLAYER_JS,
        media_type="application/javascript; charset=utf-8",
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


@app.get("/static/voice.js", include_in_schema=False)
def voice_js():
    """伪双工语音交互模块（独立封装，不进 HTML）。"""
    return FileResponse(
        VOICE_JS,
        media_type="application/javascript; charset=utf-8",
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


@app.get("/static/companion.css", include_in_schema=False)
def companion_css():
    """三端共用的设计系统样式表。

    用 no-cache 而不是 no-store：浏览器每次都会问一句「变了没」（有 ETag，几乎不花流量），
    但保证重建容器之后手机不会一直用几个月前的旧样式 —— 离线部署的设备经常几周不更新。
    """
    return FileResponse(
        CSS_FILE,
        media_type="text/css; charset=utf-8",
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )

@app.get("/health", tags=["系统"], summary="健康检查")
def health():
    """返回服务状态。浏览器打开 http://localhost:8000/health 能看到 {"status":"ok"} 就说明服务活着。"""
    return {"status": "ok", "service": "project-companion-api"}

@app.get("/", include_in_schema=False)
def root():
    """打开根地址直接跳到中文试用台。"""
    return RedirectResponse(url="/ui")

@app.get("/ui", include_in_schema=False)
def ui():
    """全中文的试用页面：不用懂代码，点按钮就能注册、登录、建孩子档案。"""
    return FileResponse(UI_FILE, media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-store, must-revalidate"})


@app.get("/child", include_in_schema=False)
def child_ui():
    """孩子端：登录、聊天、我的记忆、隐私说明。"""
    return FileResponse(CHILD_UI, media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-store, must-revalidate"})


@app.get("/parent", include_in_schema=False)
def parent_ui():
    """家长端：孩子授权、记忆审核、成员管理。"""
    return FileResponse(PARENT_UI, media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-store, must-revalidate"})
