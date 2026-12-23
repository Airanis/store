import json

from conftest import headers

A, B, KID = headers("alice", name="Alice"), headers("bob", name="Bob"), headers("kid", profile="1")


def test_auth_required(store):
    assert store.get("/entities/note").status_code == 401
    assert store.get("/entities/note", headers={"X-Airanis-User": "alice"}).status_code == 401
    assert store.get("/entities/note", headers={**A, "Authorization": "Bearer wrong"}).status_code == 401


def test_entities_are_per_user_and_versioned(store):
    store.put("/entities/note/n1", content=json.dumps({"t": "v2"}), headers={**A, "X-Airanis-Version": "200"})
    assert store.put("/entities/note/n1", content='{"t": "v1"}', headers={**A, "X-Airanis-Version": "100"}).json()["stale"]
    assert json.loads(store.get("/entities/note/n1", headers=A).json()["data"]) == {"t": "v2"}
    assert store.get("/entities/note/n1", headers=B).status_code == 404
    assert store.get("/entities/note", headers=B).json()["items"] == []
    store.delete("/entities/note/n1", headers={**A, "X-Airanis-Version": "300"})
    rec = store.get("/entities/note", headers=A).json()["records"][0]
    assert rec["deleted"] and rec["version"] == 300


def test_list_since_gives_only_the_changes(store):
    store.put("/entities/chat/old", content='{"updatedAt": 1}', headers=A)
    first = store.get("/entities/chat?records_only=1", headers=A).json()
    assert "items" not in first and [r["id"] for r in first["records"]] == ["old"]
    store.put("/entities/chat/new", content='{"updatedAt": 2}', headers=A)
    store.delete("/entities/chat/old", headers=A)
    later = store.get(f"/entities/chat?records_only=1&since={first['now']}", headers=A).json()
    assert {r["id"]: r["deleted"] for r in later["records"]} == {"new": False, "old": True}
    assert later["now"] >= first["now"]


def test_unversioned_writes_keep_the_newest_updatedAt(store):
    store.put("/entities/c/x", content='{"updatedAt": 20}', headers=A)
    assert store.put("/entities/c/x", content='{"updatedAt": 10}', headers=A).json().get("stale")


def test_spaces(store):
    assert store.put("/entities/item/milk?space=groceries", content='{"n": "milk"}', headers=A).json()["ok"]
    assert len(store.get("/entities/item?space=groceries", headers=B).json()["items"]) == 1
    assert len(store.get("/entities/item?space=groceries", headers=KID).json()["items"]) == 1   # by profile
    assert store.get("/entities/item?space=groceries", headers=headers("eve")).status_code == 403
    assert store.get("/entities/item", headers=A).json()["items"] == []                          # not alice's own
    assert store.get("/entities/x?space=notices", headers=headers("eve")).status_code == 200
    assert store.put("/entities/x/1?space=notices", content="{}", headers=A).status_code == 403  # read-only
    assert [s["name"] for s in store.get("/spaces", headers=KID).json()["spaces"]] == ["groceries", "notices"]
    assert store.get("/spaces", headers=KID).json()["spaces"][0]["label"] == "Groceries"


def test_attachments(store):
    r = store.put("/attachments/photo-1.jpg", content=b"\xff\xd8data", headers={**A, "Content-Type": "image/jpeg",
                                                                                "X-Airanis-Filename": "beach.jpg"})
    assert r.json() == {"ok": True, "size": 6}
    got = store.get("/attachments/photo-1.jpg", headers=A)
    assert got.content == b"\xff\xd8data" and got.headers["content-type"] == "image/jpeg"
    assert 'filename="beach.jpg"' in got.headers["content-disposition"]
    assert store.get("/attachments/photo-1.jpg", headers=B).status_code == 404
    assert store.put("/attachments/..%2Fx", content=b"x", headers=A).status_code in (400, 404)
    assert store.put("/attachments/.hidden", content=b"x", headers=A).status_code == 400
