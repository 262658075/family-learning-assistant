"""登录失败退避：只拖慢，不锁定。

12-07 主人拍板：**不做防爆破锁定，只加失败退避**。理由是家里就那几台设备，
锁账号会把「老人输错密码」变成「全家进不去」；退避既挡了无脑穷举，又不锁任何人。

策略（按客户端 IP 记，进程内内存）：

- 一个滑动窗口（10 分钟）内，**前 5 次失败照常 401，不等待** —— 家里老人输错密码不该被拖。
- 从**第 6 次尝试**起要等：等待秒数 = `2^(已失败次数-4)`，封顶 60 秒；
  返回 **429 + Retry-After**，而不是让服务端 sleep —— 等待的是**调用方**，不占我们的工作线程。
  （第 6 次等 2 秒、第 7 次 4 秒、第 8 次 8 秒……第 11 次起 60 秒）
- 登录成功：清空这个 IP 的计数。
- 超过窗口没再失败：计数作废。

边界（写进交付说明）：
- 计数在进程内存里，api 容器重启就清零 —— 单家庭局域网部署够用；
  要跨重启/多副本，得搬进 Redis 或数据库，那是另一件事。
- 按 IP 记：家里孩子在自己设备上乱试，只拖慢他自己那台设备，不会连累家长。
- IP 取自 `X-Forwarded-For` 第一跳，可伪造 —— 它只能「拖慢」，不能「阻止」，
  所以不影响安全性判断。
"""
import threading
import time
from collections import defaultdict

# 窗口内失败达到这个数之后，下一次尝试就要开始等（也就是前 5 次免费）
FREE_FAILURES = 5
# 滑动窗口：超过这个时间没再失败，计数作废
WINDOW_SECONDS = 600
# 单次最多让调用方等多久
MAX_DELAY_SECONDS = 60

_lock = threading.Lock()
_fails: dict[str, list[float]] = defaultdict(list)


def _prune(key: str, now: float) -> list[float]:
    hits = [t for t in _fails[key] if now - t < WINDOW_SECONDS]
    if hits:
        _fails[key] = hits
    else:
        _fails.pop(key, None)
    return hits


def retry_after(key: str | None) -> int:
    """这个 IP 现在该等几秒（0 = 不用等）。"""
    if not key:
        return 0
    now = time.monotonic()
    with _lock:
        n = len(_prune(key, now))
    if n < FREE_FAILURES:
        return 0
    return min(MAX_DELAY_SECONDS, 2 ** (n - FREE_FAILURES + 1))


def record_failure(key: str | None) -> None:
    if not key:
        return
    now = time.monotonic()
    with _lock:
        _prune(key, now)
        _fails[key].append(now)


def record_success(key: str | None) -> None:
    if not key:
        return
    with _lock:
        _fails.pop(key, None)


def reset() -> None:
    """清空全部计数（测试用；生产不调用）。"""
    with _lock:
        _fails.clear()
