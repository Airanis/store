import json

from fastapi.testclient import TestClient

from airanis_store.app import create_app
from airanis_store.config import Config, Group
from test_groups import T, family, h  # noqa: F401 - family is a fixture


def test_people_devices_and_profiles(family):  # noqa: F811
    family.get("/groups", headers={**h("kid1", "1"), "X-Airanis-User-Name": "Zo%C3%A9"})
    family.put("/entities/device/d1", content=json.dumps({"id": "d1", "name": "Kitchen tablet", "seenAt": 5, "updatedAt": 5}), headers=h("kid1", "1"))
    family.get("/groups", headers=h("neighbour"))
    got = family.get("/admin/people", headers=h("dad")).json()
    who = {p["id"]: p for p in got["people"]}
    assert who["kid1"]["name"] == "Zoé" and who["kid1"]["profile"] == "child" and who["kid1"]["groups"] == ["family"]
    assert who["kid1"]["devices"] == [{"id": "d1", "name": "Kitchen tablet", "seenAt": 5}]
    assert who["dad"]["profile"] == "admin" and "neighbour" in who and who["mum"]["lastSeen"] == 0
    assert got["groups"][0]["fromFile"] is True


def test_only_administrators(family):  # noqa: F811
    family.get("/groups", headers=h("neighbour"))
    for who in (h("mum"), h("kid1", "1")):
        assert family.get("/admin/people", headers=who).status_code == 403
        assert family.post("/admin/groups", json={"label": "X"}, headers=who).status_code == 403
        assert family.put("/admin/groups/family", json={"label": "X"}, headers=who).status_code == 403
        assert family.put("/admin/groups/family/members/neighbour", headers=who).status_code == 403
        assert family.delete("/admin/groups/family/members/mum", headers=who).status_code == 403
        assert family.delete("/admin/groups/family", headers=who).status_code == 403


def test_group_made_shared_with_changed_and_deleted(family):  # noqa: F811
    d = h("dad")
    family.get("/groups", headers=h("neighbour"))
    made = family.post("/admin/groups", json={"label": "Équipe rando", "members": ["dad", "mum"]}, headers=d).json()
    assert made["name"] == "equipe-rando" and made["fromFile"] is False
    assert family.post("/admin/groups", json={"label": "équipe Rando"}, headers=d).status_code == 409
    assert family.post("/admin/groups", json={"label": "Other", "members": ["nobody"]}, headers=d).status_code == 400
    family.put("/entities/project/p", content='{"name": "Hike"}', headers=d)
    assert family.put("/shares/project/p/group:equipe-rando", headers=d).json()["ok"]
    seen = lambda who: [i["id"] for i in family.get("/shared", headers=h(who)).json()["items"]]
    assert seen("mum") == ["p"] and seen("neighbour") == []
    assert family.put("/admin/groups/equipe-rando/members/neighbour", headers=d).json()["members"] == ["dad", "mum", "neighbour"]
    assert seen("neighbour") == ["p"]
    family.delete("/admin/groups/equipe-rando/members/mum", headers=d)
    assert seen("mum") == []                                                    # at once
    assert family.put("/admin/groups/equipe-rando", json={"label": "Hikers"}, headers=d).json()["label"] == "Hikers"
    assert family.get("/shares/mine", headers=d).json()["shares"][0]["memberName"] == "Hikers"
    assert family.delete("/admin/groups/equipe-rando", headers=d).json()["ok"]
    assert seen("neighbour") == []
    family.post("/admin/groups", json={"label": "Équipe rando", "members": ["neighbour"]}, headers=d)
    assert seen("neighbour") == []                                              # nothing inherited from the old one
    assert family.delete("/admin/groups/family", headers=d).status_code == 409


def test_changes_outlive_a_restart(tmp_path):
    def start():
        return TestClient(create_app(Config(token=T, database_url=f"sqlite:///{tmp_path}/s.db", attachment_dir=tmp_path / "a",
                                            admins=["dad"], groups={"family": Group("family", members=["dad", "mum"])}), extensions=[]))
    with start() as c:
        c.delete("/admin/groups/family/members/mum", headers=h("dad"))
        c.post("/admin/groups", json={"label": "Friends", "members": ["dad"]}, headers=h("dad"))
    with start() as c:
        groups = {g["name"]: g for g in c.get("/admin/people", headers=h("dad")).json()["groups"]}
        assert groups["family"]["members"] == ["dad"] and groups["family"]["fromFile"] and groups["friends"]["members"] == ["dad"]


def test_cut_off_nothing_runs_for_them(family, monkeypatch):  # noqa: F811
    d = h("dad")
    family.get("/groups", headers=h("neighbour"))
    ids = lambda: [u["id"] for u in family.get("/users", headers=d).json()["users"]]
    assert "neighbour" in ids()
    assert family.put("/admin/people/neighbour/access", json={"cut": True}, headers=h("mum")).status_code == 403
    assert family.put("/admin/people/dad/access", json={"cut": True}, headers=d).status_code == 400
    assert family.put("/admin/people/neighbour/access", json={"cut": True}, headers=d).json()["ok"]
    assert "neighbour" not in ids()                                             # the list the harness runs tasks from
    family.get("/groups", headers=h("neighbour"))                               # seen again: still cut
    assert {p["id"]: p["cut"] for p in family.get("/admin/people", headers=d).json()["people"]}["neighbour"] is True
    family.put("/admin/people/neighbour/access", json={"cut": False}, headers=d)
    assert "neighbour" in ids()
