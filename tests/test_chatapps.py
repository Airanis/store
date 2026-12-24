import json

from airanis_store.chatapps import merge
from test_groups import family, h  # noqa: F401 - family is a fixture

APP = "/shared/dad/conversation/c1/app"


def widget(page):
    return [{"type": "artifact", "data": {"id": page, "type": "html"}}]


def ready(c):
    for page in ("walk", "secret"):
        c.put(f"/entities/artifact/{page}", headers=h("dad"), content=json.dumps(
            {"id": page, "title": page, "type": "html", "published": {"url": "x"}, "versions": [{"n": 1, "content": "old"}, {"n": 2, "content": "new"}]}))
    c.put("/entities/conversation/c1", headers=h("dad"), content=json.dumps(
        {"id": "c1", "updatedAt": 1, "messages": [{"role": "user", "content": "a list"}, {"role": "assistant", "content": "here", "widgets": widget("walk")}]}))
    assert c.put("/shares/conversation/c1/group:family", headers=h("dad")).json()["ok"]


def test_everyone_in_it_opens_the_page_and_nothing_else(family):  # noqa: F811
    ready(family)
    got = family.get(f"{APP}/walk", headers=h("kid1", "1")).json()
    assert got["data"] == "own" and got["state"] is None
    assert [v["content"] for v in got["page"]["versions"]] == ["new"] and "published" not in got["page"]
    assert "page" not in family.get(f"{APP}/walk?known={got['version']}", headers=h("kid1", "1")).json()
    assert family.get(f"{APP}/secret", headers=h("kid1", "1")).status_code == 404
    assert family.get(f"{APP}/walk", headers=h("neighbour")).status_code == 403
    # Naming another page in someone else's answer does not open it.
    conv = json.loads(family.get("/shared/dad/conversation/c1", headers=h("mum")).json()["data"])
    conv["messages"][1]["widgets"] = widget("secret")
    family.put(f"/shared/dad/conversation/c1?base={conv['updatedAt']}", content=json.dumps(conv), headers=h("mum"))
    assert family.get(f"{APP}/secret", headers=h("mum")).status_code == 404


def test_common_state(family):  # noqa: F811
    ready(family)
    put = lambda who, base, state: family.put(f"{APP}/walk/state", json={"base": base, "state": state}, headers=h(who))
    assert put("kid1", None, {"found": {"a": True}}).status_code == 409                       # each their own
    assert family.put(APP, json={"data": "common"}, headers=h("kid1")).status_code == 403     # the owner chooses
    assert family.put(APP, json={"data": "common"}, headers=h("dad")).json() == {"data": "common"}
    put("kid1", None, {"found": {"a": True}})
    assert put("kid2", None, {"found": {"b": True}}).json()["state"] == {"found": {"a": True, "b": True}}      # at once
    assert put("kid1", {"found": {"a": True}}, {"found": {}}).json()["state"] == {"found": {"b": True}}        # unticked
    assert family.get(f"{APP}/walk", headers=h("mum")).json()["state"] == {"found": {"b": True}}
    assert put("neighbour", None, {}).status_code == 403
    assert put("mum", None, {"x": "y" * 200_001}).status_code == 413
    family.put(APP, json={"data": "own"}, headers=h("dad"))
    assert family.get(f"{APP}/walk", headers=h("mum")).json()["state"] is None
    family.delete("/shares/conversation/c1/group:family", headers=h("dad"))
    assert family.get(f"{APP}/walk", headers=h("mum")).status_code == 403


def test_erased_with_the_conversation(family):  # noqa: F811
    ready(family)
    family.put(APP, json={"data": "common"}, headers=h("dad"))
    family.put(f"{APP}/walk/state", json={"base": None, "state": {"s": 1}}, headers=h("dad"))
    family.delete("/entities/conversation/c1", headers=h("dad"))
    assert family.get("/entities/chat_app", headers=h("dad")).json()["items"] == []
    assert family.get(f"{APP}/walk", headers=h("dad")).status_code == 404


def test_merge():
    assert merge({"n": 1}, {"n": 2}, {"n": 1, "m": 3}) == {"n": 2, "m": 3}
    assert merge([1], [1, 2], [1, 3]) == [1, 2]
    assert merge(None, None, {"a": 1}) == {"a": 1}
    assert merge({"a": 1, "b": 1}, {"b": 1}, {"a": 1, "b": 2}) == {"b": 2}
