"""语音转文字接口：权限、格式、大小边界、并发、临时文件清理。

测试不依赖「本机有没有装 faster-whisper」——用 monkeypatch 明确模拟引擎行为。
"""
import io
import os

from tests.conftest import auth, create_child, register


def _audio(content_type="audio/webm", size=None):
    data = b"\x1aE\xdf\xa3fake" if size is None else b"x" * size
    return {"file": ("voice.webm", io.BytesIO(data), content_type)}


def test_transcribe_requires_send_message(client, db):
    """协作者没有 send_message：403，不会去调模型。"""
    token = register(client, email="voice-parent@example.com")
    child_id = create_child(client, token, "语音孩子").json()["id"]

    client.post("/api/v1/auth/register", json={
        "email": "voice-collab@example.com", "password": "LocalOnly-ChangeThis123!",
        "display_name": "协作者", "family_name": "协作者家"})
    from sqlalchemy import select
    from app.models.family import FamilyMember
    from app.models.user import User
    me = db.scalar(select(User).where(User.email == "voice-parent@example.com"))
    member = db.scalar(select(FamilyMember).where(FamilyMember.user_id == me.id))
    collab = db.scalar(select(User).where(User.email == "voice-collab@example.com"))
    db.add(FamilyMember(family_id=member.family_id, user_id=collab.id, role="collaborator"))
    db.commit()
    collab_token = client.post("/api/v1/auth/login", json={
        "email": "voice-collab@example.com",
        "password": "LocalOnly-ChangeThis123!"}).json()["access_token"]

    r = client.post(f"/api/v1/children/{child_id}/transcribe",
                    headers={"Authorization": f"Bearer {collab_token}",
                             "X-Family-Id": str(member.family_id)},
                    files=_audio())
    assert r.status_code == 403, r.text


def test_transcribe_without_engine_returns_503(client, db, monkeypatch):
    """引擎不可用时返回 503 + 提示（明确模拟，不依赖环境装没装）。"""
    from app.ai import asr as asr_mod

    monkeypatch.setattr(asr_mod, "probe", lambda path: True)

    def missing():
        raise asr_mod.ASRError("服务器还没装语音识别（faster-whisper）")

    monkeypatch.setattr(asr_mod, "_load_model", missing)
    token = register(client, email="voice-ok@example.com")
    child_id = create_child(client, token, "语音孩子2").json()["id"]

    r = client.post(f"/api/v1/children/{child_id}/transcribe",
                    headers=auth(token), files=_audio())
    assert r.status_code == 503
    assert "语音识别" in r.json()["detail"]


def test_transcribe_ok_returns_text_without_sending(client, db, monkeypatch):
    """正常转写：返回文字，但不产生聊天消息（孩子要自己确认再发）。"""
    from app.ai import asr as asr_mod
    monkeypatch.setattr(asr_mod, "probe", lambda path: True)
    monkeypatch.setattr(asr_mod, "transcribe", lambda path, language="zh": "这是转出来的字")

    token = register(client, email="voice-text@example.com")
    child_id = create_child(client, token, "语音孩子3").json()["id"]
    r = client.post(f"/api/v1/children/{child_id}/transcribe",
                    headers=auth(token), files=_audio())
    assert r.status_code == 200, r.text
    assert r.json()["text"] == "这是转出来的字"

    convs = client.get(f"/api/v1/children/{child_id}/conversations", headers=auth(token)).json()
    assert convs == []          # 没有自动发消息


def test_transcribe_rejects_oversize(client, db):
    token = register(client, email="voice-big@example.com")
    child_id = create_child(client, token, "语音孩子4").json()["id"]

    r = client.post(f"/api/v1/children/{child_id}/transcribe",
                    headers=auth(token),
                    files=_audio(size=9 * 1024 * 1024))
    assert r.status_code == 413, r.text


def test_transcribe_accepts_exactly_8mb(client, db, monkeypatch):
    from app.ai import asr as asr_mod
    monkeypatch.setattr(asr_mod, "probe", lambda path: True)
    monkeypatch.setattr(asr_mod, "transcribe", lambda path, language="zh": "边界")

    token = register(client, email="voice-8mb@example.com")
    child_id = create_child(client, token, "语音孩子5").json()["id"]
    r = client.post(f"/api/v1/children/{child_id}/transcribe",
                    headers=auth(token), files=_audio(size=8 * 1024 * 1024))
    assert r.status_code == 200, r.text


def test_transcribe_rejects_unknown_format(client, db):
    token = register(client, email="voice-fmt@example.com")
    child_id = create_child(client, token, "语音孩子6").json()["id"]
    r = client.post(f"/api/v1/children/{child_id}/transcribe",
                    headers=auth(token), files=_audio(content_type="application/pdf"))
    assert r.status_code == 422, r.text


def test_transcribe_rejects_missing_mime(client, db):
    """没声明 Content-Type 也必须拒（之前空值能绕过白名单）。"""
    token = register(client, email="voice-nomime@example.com")
    child_id = create_child(client, token, "语音孩子8").json()["id"]
    r = client.post(f"/api/v1/children/{child_id}/transcribe",
                    headers=auth(token),
                    files={"file": ("voice.webm", io.BytesIO(b"\x1aE\xdf\xa3"))})
    assert r.status_code == 422, r.text


def test_transcribe_rejects_non_audio_content(client, db, monkeypatch):
    """声明 audio/webm 但内容不是音频：422（格式错），不能报成 503（服务坏）。"""
    from app.ai import asr as asr_mod
    monkeypatch.setattr(asr_mod, "probe", lambda path: False)
    monkeypatch.setattr(asr_mod, "transcribe",
                        lambda path, language="zh": (_ for _ in ()).throw(AssertionError("不该走到转写")))

    token = register(client, email="voice-fake@example.com")
    child_id = create_child(client, token, "语音孩子9").json()["id"]
    r = client.post(f"/api/v1/children/{child_id}/transcribe",
                    headers=auth(token), files=_audio())
    assert r.status_code == 422, r.text


def test_transcribe_cleans_temp_file_on_failure(client, db, monkeypatch):
    """转写失败也必须删临时文件。"""
    import tempfile as tf

    from app.ai import asr as asr_mod

    created = []
    real = tf.NamedTemporaryFile

    def spy(*args, **kwargs):
        f = real(*args, **kwargs)
        created.append(f.name)
        return f

    monkeypatch.setattr(tf, "NamedTemporaryFile", spy)

    monkeypatch.setattr(asr_mod, "probe", lambda path: True)

    def boom(path, language="zh"):
        raise asr_mod.ASRError("模型炸了")

    monkeypatch.setattr(asr_mod, "transcribe", boom)

    token = register(client, email="voice-tmp@example.com")
    child_id = create_child(client, token, "语音孩子7").json()["id"]
    r = client.post(f"/api/v1/children/{child_id}/transcribe",
                    headers=auth(token), files=_audio())
    assert r.status_code == 503
    assert created, "没有创建临时文件？"
    assert all(not os.path.exists(p) for p in created)

def test_probe_rejects_text_file(tmp_path):
    """真实调用 PyAV：文本文件伪装成音频 → probe False。"""
    import pytest
    pytest.importorskip("av")          # 本机没装 PyAV 时跳过（容器里一定有）
    from app.ai import asr as asr_mod

    fake = tmp_path / "fake.webm"
    fake.write_bytes(b"this is definitely not audio")
    assert asr_mod.probe(str(fake)) is False


def test_probe_accepts_real_audio(tmp_path):
    """真实调用 PyAV：合法短音频 → probe True（解码一帧）。"""
    import pytest
    pytest.importorskip("av")
    import wave
    from app.ai import asr as asr_mod

    good = tmp_path / "ok.wav"
    w = wave.open(str(good), "wb")
    w.setnchannels(1)
    w.setsampwidth(2)
    w.setframerate(16000)
    w.writeframes(b"\x00\x00" * 8000)
    w.close()
    assert asr_mod.probe(str(good)) is True


def test_semaphore_released_when_tempfile_creation_fails(client, db, monkeypatch):
    """临时文件创建失败后，信号量也必须释放（否则语音功能永久 429）。"""
    import tempfile as tf

    import pytest

    from app.ai import asr as asr_mod

    token = register(client, email="voice-leak@example.com")
    child_id = create_child(client, token, "语音泄漏").json()["id"]

    real = tf.NamedTemporaryFile

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(tf, "NamedTemporaryFile", boom)
    with pytest.raises(OSError):
        client.post(f"/api/v1/children/{child_id}/transcribe",
                    headers=auth(token), files=_audio())

    # 恢复后应该还能用，而不是 429
    monkeypatch.setattr(tf, "NamedTemporaryFile", real)
    monkeypatch.setattr(asr_mod, "probe", lambda path: True)
    monkeypatch.setattr(asr_mod, "transcribe", lambda path, language="zh": "恢复了")
    r = client.post(f"/api/v1/children/{child_id}/transcribe",
                    headers=auth(token), files=_audio())
    assert r.status_code == 200, r.text
    assert r.json()["text"] == "恢复了"


def test_concurrent_transcribe_returns_429_then_recovers(client, db, monkeypatch):
    """名额被占时 429；释放后同一接口恢复正常。"""
    from app.ai import asr as asr_mod

    monkeypatch.setattr(asr_mod, "probe", lambda path: True)
    monkeypatch.setattr(asr_mod, "transcribe", lambda path, language="zh": "好了")

    token = register(client, email="voice-429@example.com")
    child_id = create_child(client, token, "语音并发").json()["id"]

    assert asr_mod.try_acquire()
    try:
        r = client.post(f"/api/v1/children/{child_id}/transcribe",
                        headers=auth(token), files=_audio())
        assert r.status_code == 429, r.text
    finally:
        asr_mod.release()

    r2 = client.post(f"/api/v1/children/{child_id}/transcribe",
                     headers=auth(token), files=_audio())
    assert r2.status_code == 200, r2.text

def test_probe_dependency_missing_returns_503(client, db, monkeypatch):
    """PyAV 缺失属于服务端问题，必须是 503，不能报成“文件格式不对”。"""
    from app.ai import asr as asr_mod

    def no_pyav(path):
        raise asr_mod.ASRDependencyError("音频解码库缺失（PyAV）")

    monkeypatch.setattr(asr_mod, "probe", no_pyav)

    token = register(client, email="voice-nopyav@example.com")
    child_id = create_child(client, token, "语音无解码库").json()["id"]
    r = client.post(f"/api/v1/children/{child_id}/transcribe",
                    headers=auth(token), files=_audio())
    assert r.status_code == 503, r.text


def test_semaphore_released_when_unlink_fails(client, db, monkeypatch):
    """清理临时文件失败（权限错）也不影响释放名额。"""
    import os

    from app.ai import asr as asr_mod

    monkeypatch.setattr(asr_mod, "probe", lambda path: True)
    monkeypatch.setattr(asr_mod, "transcribe", lambda path, language="zh": "清理失败但成功")

    real_unlink = os.unlink

    def bad_unlink(path):
        raise PermissionError("read-only file system")

    monkeypatch.setattr(os, "unlink", bad_unlink)

    token = register(client, email="voice-unlink@example.com")
    child_id = create_child(client, token, "语音清理失败").json()["id"]
    r = client.post(f"/api/v1/children/{child_id}/transcribe",
                    headers=auth(token), files=_audio())
    assert r.status_code == 200, r.text
    assert r.json()["text"] == "清理失败但成功"

    # 名额已释放：再请求一次仍然是 200 而不是 429
    monkeypatch.setattr(os, "unlink", real_unlink)
    r2 = client.post(f"/api/v1/children/{child_id}/transcribe",
                     headers=auth(token), files=_audio())
    assert r2.status_code == 200, r2.text
