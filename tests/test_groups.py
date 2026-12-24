import json

import pytest
from fastapi.testclient import TestClient

from airanis_store.app import create_app
from airanis_store.config import Config, Group, Space

T = "tok"


def h(user, profile=""):
    return {"Authorization": f"Bearer {T}", "X-Airanis-User": user, **({"X-Airanis-Profile": profile} if profile else {})}


@pytest.fixture
def family(tmp_path):
    cfg = Config(token=T, database_url=f"sqlite:///{tmp_path}/s.db", attachment_dir=tmp_path / "a",
                 admins=["dad"], profile_aliases={"1": "child"},
                 groups={"family": Group("family", label="The Family", members=["dad", "mum", "kid1", "kid2"])},
                 spaces={"groceries": Space("groceries", groups=["family"])})
    with TestClient(create_app(cfg, extensions=[])) as c:
        yield c


def test_group_space_and_listing(family):
    assert family.put("/entities/item/1?space=groceries", content='{"n": "eggs"}', headers=h("kid2", "1")).json()["ok"]
    assert len(family.get("/entities/item?space=groceries", headers=h("mum")).json()["items"]) == 1
    assert family.get("/entities/item?space=groceries", headers=h("neighbour")).status_code == 403
    groups = family.get("/groups", headers=h("mum")).json()["groups"]
    assert groups[0]["id"] == "group:family" and groups[0]["name"] == "The Family"
    assert [m["id"] for m in groups[0]["members"]] == ["dad", "mum", "kid1", "kid2"]
    assert family.get("/groups", headers=h("neighbour")).json()["groups"] == []


def test_share_with_the_whole_family(family):
    family.put("/entities/project/holiday", content='{"name": "Holiday"}', headers=h("dad"))
    family.put("/entities/conversation/c1", content=json.dumps({"projectId": "holiday", "messages": []}), headers=h("dad"))
    assert family.put("/shares/project/holiday/group:family", headers=h("dad")).json()["ok"]
    assert family.put("/shares/project/holiday/group:other", headers=h("dad")).status_code == 400
    for member in ("mum", "kid1"):
        ids = sorted(i["id"] for i in family.get("/shared", headers=h(member)).json()["items"])
        assert ids == ["c1", "holiday"]
    assert family.get("/shared", headers=h("dad")).json()["items"] == []        # not to the owner himself
    assert family.get("/shared", headers=h("neighbour")).json()["items"] == []
    assert family.get("/shares/mine", headers=h("dad")).json()["shares"][0]["memberName"] == "The Family"
    # A member of the group may create a conversation in it.
    assert family.put("/shared/dad/conversation/c2", content='{"projectId": "holiday", "messages": []}', headers=h("kid1")).json()["ok"]
    people = family.get("/shared/dad/conversation/c1/people", headers=h("mum")).json()["people"]
    assert [x["id"] for x in people] == ["dad", "kid1", "kid2", "mum"]
    assert family.get("/shared/dad/project/holiday/people", headers=h("neighbour")).status_code == 403
    # Mum mentions kid1 in the shared project: allowed through the group.
    body = {"projectId": "holiday", "messages": [{"role": "user", "content": "@kid1 pack", "authorId": "mum",
                                                  "mentions": ["kid1"]}]}
    assert family.put("/shared/dad/conversation/c1", content=json.dumps(body), headers=h("mum")).json()["ok"]
    assert len(family.get("/mentions", headers=h("kid1")).json()["mentions"]) == 1


def test_miniapp_for_a_group(family):
    family.put("/miniapps", json={"items": [{"id": "chores", "label": "Chores", "allowedUsers": ["group:family"]}]},
               headers=h("dad"))
    assert [a["id"] for a in family.get("/miniapps", headers=h("mum")).json()["items"]] == ["chores"]
    assert family.get("/miniapps", headers=h("neighbour")).json()["items"] == []
