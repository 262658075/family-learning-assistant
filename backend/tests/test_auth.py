from sqlalchemy import func, select

from app.models.family import Family, FamilyMember
from app.models.user import User
from tests.conftest import auth, register


def test_register_creates_user_family_and_parent_membership(client, db):
    token = register(client)
    assert token

    assert db.scalar(select(func.count()).select_from(User)) == 1
    assert db.scalar(select(func.count()).select_from(Family)) == 1
    assert db.scalar(select(func.count()).select_from(FamilyMember)) == 1

    membership = db.scalars(select(FamilyMember)).one()
    assert membership.role == "parent"


def test_duplicate_email_returns_409(client):
    register(client, email="dup@example.com")
    second = client.post("/api/v1/auth/register", json={
        "email": "DUP@example.com",  # 大小写不同也算同一个
        "password": "LocalOnly-ChangeThis123!",
        "display_name": "Parent 2",
        "family_name": "Other Family",
    })
    assert second.status_code == 409


def test_login_with_wrong_password_returns_401(client):
    register(client, email="login@example.com")
    resp = client.post("/api/v1/auth/login", json={
        "email": "login@example.com",
        "password": "wrong-password-123",
    })
    assert resp.status_code == 401


def test_login_with_correct_password_returns_token(client):
    register(client, email="ok@example.com")
    resp = client.post("/api/v1/auth/login", json={
        "email": "ok@example.com",
        "password": "LocalOnly-ChangeThis123!",
    })
    assert resp.status_code == 200
    assert resp.json()["token_type"] == "bearer"


def test_disabled_user_cannot_use_token_or_login(client, db):
    token = register(client, email="off@example.com")
    user = db.scalars(select(User)).one()
    user.is_active = False
    db.commit()

    assert client.get("/api/v1/auth/me", headers=auth(token)).status_code == 401
    resp = client.post("/api/v1/auth/login", json={
        "email": "off@example.com",
        "password": "LocalOnly-ChangeThis123!",
    })
    assert resp.status_code == 401


def test_me_returns_current_user(client):
    token = register(client, email="me@example.com")
    resp = client.get("/api/v1/auth/me", headers=auth(token))
    assert resp.status_code == 200
    assert resp.json()["email"] == "me@example.com"


def test_short_password_is_rejected(client):
    resp = client.post("/api/v1/auth/register", json={
        "email": "weak@example.com",
        "password": "short",
        "display_name": "Parent",
        "family_name": "F",
    })
    assert resp.status_code == 422
