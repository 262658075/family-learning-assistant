"""请求设备信息的上下文（给审计用）。

为什么要有这个：单家庭部署下全家共用一个后台密码，审计里的 `actor_user_id` 永远是同一个
家庭管理员，「谁读了孩子的聊天」会退化成「后台读的」。补救不是给家长分等级，而是**记设备**：
`client_ip` + `user_agent`，做到「不分人、但分设备」。

用 ContextVar 而不是给每个 `log_access` 调用点加参数：审计调用散在 chat / memories /
permissions 多个模块，还有后台任务，挨个改既容易漏、也会把 HTTP 细节漏进 service 层。
中间件在请求进来时写一次，service 层用 `current_device()` 读，调用点零改动。

**已知边界（要写进交付说明）**：`client_ip` 取 `X-Forwarded-For` 的第一跳。Caddy 会自动加这个头，
所以局域网里能拿到手机/电脑的真实 IP；但客户端自己也能伪造它 —— 它是**可追溯性**证据，
不是身份认证。别拿它当访问控制用。
"""
from contextvars import ContextVar

_client_ip: ContextVar[str | None] = ContextVar("pc_client_ip", default=None)
_user_agent: ContextVar[str | None] = ContextVar("pc_user_agent", default=None)

# 审计列宽：IP 留 64（IPv6 最长 45），UA 留 500（够放手机型号 + 浏览器版本）
MAX_IP_LEN = 64
MAX_UA_LEN = 500


def set_device(ip: str | None, user_agent: str | None):
    """在请求入口调用。返回 token，交给 reset_device 还原。"""
    return (_client_ip.set(ip[:MAX_IP_LEN] if ip else None),
            _user_agent.set(user_agent[:MAX_UA_LEN] if user_agent else None))


def reset_device(tokens) -> None:
    ip_token, ua_token = tokens
    _client_ip.reset(ip_token)
    _user_agent.reset(ua_token)


def current_device() -> tuple[str | None, str | None]:
    """(client_ip, user_agent)。没有请求上下文（后台任务、脚本直调）时是 (None, None)。"""
    return _client_ip.get(), _user_agent.get()


def client_ip_from_scope(scope) -> str | None:
    """从 ASGI scope 取客户端 IP：优先 X-Forwarded-For 第一跳，否则用直连地址。"""
    for name, value in scope.get("headers") or []:
        if name == b"x-forwarded-for":
            first = value.decode("latin-1").split(",")[0].strip()
            if first:
                return first
    client = scope.get("client")
    return client[0] if client else None


def user_agent_from_scope(scope) -> str | None:
    for name, value in scope.get("headers") or []:
        if name == b"user-agent":
            return value.decode("latin-1")
    return None
