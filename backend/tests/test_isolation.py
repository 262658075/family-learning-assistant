"""家庭隔离 —— 第一里程碑的验收核心。

每个用例都问同一个问题：能不能读到不该读的东西。
"""
from sqlalchemy import select

from app.models.family import Family, FamilyMember
from app.models.user import User
from tests.conftest import auth, create_child, register


def _family_id_of(db, email):
    user = db.scalars(select(User).filter(User.email == email)).one()
    return db.scalars(
        select(FamilyMember).filter(FamilyMember.user_id == user.id)
    ).one().family_id


def test_families_cannot_see_each_others_children(client, db):
    token_a = register(client, email="a@example.com", family_name="Family A")
    token_b = register(client, email="b@example.com", family_name="Family B")

    assert create_child(client, token_a, "A1").status_code == 201
    assert create_child(client, token_a, "A2").status_code == 201
    assert create_child(client, token_b, "B1").status_code == 201

    names_a = [c["display_name"] for c in client.get("/api/v1/children", headers=auth(token_a)).json()]
    names_b = [c["display_name"] for c in client.get("/api/v1/children", headers=auth(token_b)).json()]

    assert names_a == ["A1", "A2"]
    assert names_b == ["B1"]


def test_cannot_switch_into_another_family_by_header(client, db):
    token_a = register(client, email="a2@example.com", family_name="Family A2")
    register(client, email="b2@example.com", family_name="Family B2")
    family_a = _family_id_of(db, "a2@example.com")

    resp = client.get("/api/v1/children", headers={
        **auth(token_a), "X-Family-Id": str(family_a),
    })
    assert resp.status_code == 200

    family_b = _family_id_of(db, "b2@example.com")
    resp = client.get("/api/v1/children", headers={
        **auth(token_a), "X-Family-Id": str(family_b),
    })
    assert resp.status_code == 403


def test_no_token_and_bad_token_are_401(client):
    assert client.get("/api/v1/children").status_code == 401
    assert client.get("/api/v1/children", headers={"Authorization": "Bearer not.a.jwt"}).status_code == 401
    assert client.get("/api/v1/children", headers={"Authorization": "Basic abc"}).status_code == 401


def test_multi_family_user_must_specify_family(client, db):
    token = register(client, email="multi@example.com", family_name="Home")
    user = db.scalars(select(User).filter(User.email == "multi@example.com")).one()

    other = Family(name="Second Home")
    db.add(other)
    db.flush()
    db.add(FamilyMember(family_id=other.id, user_id=user.id, role="collaborator"))
    db.commit()

    # 属于多个家庭又没指定 → 明确报错，而不是默默取最早那个
    assert client.get("/api/v1/children", headers=auth(token)).status_code == 400

    resp = client.get("/api/v1/children", headers={
        **auth(token), "X-Family-Id": str(other.id),
    })
    assert resp.status_code == 200


def test_collaborator_cannot_create_child(client, db):
    token = register(client, email="collab@example.com", family_name="Home")
    user = db.scalars(select(User).filter(User.email == "collab@example.com")).one()

    other = Family(name="Other Home")
    db.add(other)
    db.flush()
    db.add(FamilyMember(family_id=other.id, user_id=user.id, role="collaborator"))
    db.commit()

    resp = create_child(client, token, "Not Allowed", family_id=other.id)
    assert resp.status_code == 403


def test_deactivated_child_is_hidden_from_list(client, db):
    token = register(client, email="hide@example.com")
    created = create_child(client, token, "Hidden")
    assert created.status_code == 201
    child_id = created.json()["id"]

    from app.models.child import ChildProfile
    import uuid
    child = db.get(ChildProfile, uuid.UUID(child_id))
    child.is_active = False
    db.commit()

    assert client.get("/api/v1/children", headers=auth(token)).json() == []
