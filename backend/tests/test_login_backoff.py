"""登录失败退避 + 密码长度策略（12-07 主人拍板）。

- 退避：**只拖慢、不锁定**。同一 IP 在 10 分钟内失败超过 5 次后才开始要等（429 + Retry-After）。
- 密码长度：孩子账号 6 位，成年人 / 家庭后台 12 位。
"""
import time

import pytest

from app.core import login_backoff
from tests.conftest import auth, register

PWD = "LocalOnly-ChangeThis123!"


# ---------- 退避 ----------

def test_first_five_failures_are_free(client):
    """前 5 次失败照常 401，不等待 —— 家里老人输错密码不该被拖。"""
    register(client, email="backoff-free@example.com")
    for _ in range(5):
        r = client.post("/api/v1/auth/login", json={
            "email": "backoff-free@example.com", "password": "wrong"})
        assert r.status_code == 401, r.text


def test_sixth_failure_gets_429_with_retry_after(client):
    register(client, email="backoff-sixth@example.com")
    for _ in range(5):
        client.post("/api/v1/auth/login", json={
            "email": "backoff-sixth@example.com", "password": "wrong"})

    r = client.post("/api/v1/auth/login", json={
        "email": "backoff-sixth@example.com", "password": "wrong"})
    assert r.status_code == 429, r.text
    assert int(r.headers["Retry-After"]) == 2      # 2^(6-5)
    assert "等" in r.json()["detail"]


def test_delay_grows_and_is_capped(client):
    """失败越多等越久，但封顶 60 秒 —— 不至于把人彻底挡在外面。"""
    login_backoff.reset()
    for n in range(1, 12):
        login_backoff.record_failure("10.0.0.9")
    assert login_backoff.retry_after("10.0.0.9") == 60

    login_backoff.reset()
    for _ in range(7):
        login_backoff.record_failure("10.0.0.9")
    assert login_backoff.retry_after("10.0.0.9") == 8      # 2^(7-4)


def test_success_clears_counter(client):
    """成功一次就清空计数：之后又可以连错 5 次。"""
    register(client, email="backoff-clear@example.com")
    for _ in range(4):
        client.post("/api/v1/auth/login", json={
            "email": "backoff-clear@example.com", "password": "wrong"})
    # 第 5 次尝试：密码正确 → 成功并清空计数
    ok = client.post("/api/v1/auth/login", json={
        "email": "backoff-clear@example.com", "password": PWD})
    assert ok.status_code == 200, ok.text

    for _ in range(5):
        r = client.post("/api/v1/auth/login", json={
            "email": "backoff-clear@example.com", "password": "wrong"})
        assert r.status_code == 401, r.text


def test_correct_password_still_has_to_wait(client):
    """退避看的是「这个 IP 刚才试了多少次」，不是这次密码对不对 —— 否则等于没退避。"""
    register(client, email="backoff-correct@example.com")
    for _ in range(5):
        client.post("/api/v1/auth/login", json={
            "email": "backoff-correct@example.com", "password": "wrong"})

    r = client.post("/api/v1/auth/login", json={
        "email": "backoff-correct@example.com", "password": PWD})
    assert r.status_code == 429, r.text
    assert int(r.headers["Retry-After"]) == 2


def test_backoff_is_per_ip(client):
    """按 IP 记：孩子在自己设备上乱试，只拖慢他自己那台，不连累家长。"""
    register(client, email="backoff-ip@example.com")
    for _ in range(6):
        client.post("/api/v1/auth/login",
                    headers={"X-Forwarded-For": "192.168.1.66"},
                    json={"email": "backoff-ip@example.com", "password": "wrong"})

    blocked = client.post("/api/v1/auth/login",
                          headers={"X-Forwarded-For": "192.168.1.66"},
                          json={"email": "backoff-ip@example.com", "password": PWD})
    assert blocked.status_code == 429, blocked.text

    other = client.post("/api/v1/auth/login",
                        headers={"X-Forwarded-For": "192.168.1.67"},
                        json={"email": "backoff-ip@example.com", "password": PWD})
    assert other.status_code == 200, other.text


def test_console_login_also_backs_off(client):
    """后台密码同样退避（它能看所有孩子的聊天，是更值钱的靶子）。"""
    client.post("/api/v1/auth/console/setup", json={"password": "Family-Console-2026!"})
    for _ in range(5):
        client.post("/api/v1/auth/console/login", json={"password": "wrong"})
    r = client.post("/api/v1/auth/console/login", json={"password": "wrong"})
    assert r.status_code == 429, r.text
    assert int(r.headers["Retry-After"]) == 2

    # 密码是对的也一样要等 —— 退避看的是「这个 IP 刚才试了多少次」，不是这次对不对
    good = client.post("/api/v1/auth/console/login", json={"password": "Family-Console-2026!"})
    assert good.status_code == 429, good.text


def test_window_expiry_forgets_old_failures(monkeypatch):
    """超过 10 分钟没再失败，计数作废。"""
    login_backoff.reset()
    base = time.monotonic()
    monkeypatch.setattr(login_backoff.time, "monotonic", lambda: base)
    for _ in range(8):
        login_backoff.record_failure("10.0.0.10")
    assert login_backoff.retry_after("10.0.0.10") > 0

    monkeypatch.setattr(login_backoff.time, "monotonic", lambda: base + 601)
    assert login_backoff.retry_after("10.0.0.10") == 0


# ---------- 密码长度 ----------

def _kid(client, token, name="退避孩子", email="backoff-kid@example.com", password="Kid-Password-2026!"):
    r = client.post("/api/v1/children", headers=auth(token), json={
        "display_name": name, "grade": "小学四年级", "preferred_language": "zh-CN",
        "child_email": email, "child_password": password})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_child_can_set_six_char_password(client):
    """孩子自己改密码：6 位就行。"""
    token = register(client, email="kid-pw-parent@example.com")
    _kid(client, token)
    kid_token = client.post("/api/v1/auth/login", json={
        "email": "backoff-kid@example.com", "password": "Kid-Password-2026!"}).json()["access_token"]

    r = client.post("/api/v1/auth/change-password", headers=auth(kid_token),
                    json={"old_password": "Kid-Password-2026!", "new_password": "abc123"})
    assert r.status_code == 200, r.text

    # 新密码能登录
    assert client.post("/api/v1/auth/login", json={
        "email": "backoff-kid@example.com", "password": "abc123"}).status_code == 200


def test_child_password_shorter_than_six_is_rejected(client):
    token = register(client, email="kid-pw-short@example.com")
    _kid(client, token, name="短密码孩子", email="kid-short@example.com")
    kid_token = client.post("/api/v1/auth/login", json={
        "email": "kid-short@example.com", "password": "Kid-Password-2026!"}).json()["access_token"]

    r = client.post("/api/v1/auth/change-password", headers=auth(kid_token),
                    json={"old_password": "Kid-Password-2026!", "new_password": "abc12"})
    assert r.status_code == 400, r.text
    assert "6 位" in r.json()["detail"]


def test_adult_still_needs_twelve(client):
    """家长的登录密码不能跟着降到 6 位 —— 它能看所有孩子的聊天。"""
    token = register(client, email="adult-pw@example.com")
    r = client.post("/api/v1/auth/change-password", headers=auth(token),
                    json={"old_password": PWD, "new_password": "abc123"})
    assert r.status_code == 400, r.text
    assert "12 位" in r.json()["detail"]


def test_parent_can_reset_child_password_to_six(client):
    token = register(client, email="kid-reset@example.com")
    child_id = _kid(client, token, name="重置孩子", email="kid-reset-kid@example.com")

    r = client.post(f"/api/v1/children/{child_id}/account/password", headers=auth(token),
                    json={"password": "654321"})
    assert r.status_code == 200, r.text
    assert client.post("/api/v1/auth/login", json={
        "email": "kid-reset-kid@example.com", "password": "654321"}).status_code == 200


def test_create_child_accepts_six_char_password(client):
    token = register(client, email="kid-create@example.com")
    r = client.post("/api/v1/children", headers=auth(token), json={
        "display_name": "六位孩子", "grade": "小学四年级", "preferred_language": "zh-CN",
        "child_email": "kid-six@example.com", "child_password": "123456"})
    assert r.status_code == 201, r.text
    assert client.post("/api/v1/auth/login", json={
        "email": "kid-six@example.com", "password": "123456"}).status_code == 200


def test_console_password_still_needs_twelve(client):
    r = client.post("/api/v1/auth/console/setup", json={"password": "short-12345"})
    assert r.status_code == 422, r.text
