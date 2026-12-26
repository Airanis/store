import io
import json
import zipfile

from conftest import headers


def put(store, user, kind, ident, data, version=0):
    h = headers(user) | ({"X-Airanis-Version": str(version)} if version else {})
    assert store.put(f"/entities/{kind}/{ident}", content=json.dumps(data), headers=h).status_code == 200


def get(store, user, kind, ident):
    r = store.get(f"/entities/{kind}/{ident}", headers=headers(user))
    return None if r.status_code == 404 or r.json()["deleted"] else json.loads(r.json()["data"])


def made(store, user="bob"):
    r = store.get("/backup", headers=headers(user))
    assert r.status_code == 200
    return r.content


def test_only_the_callers_data(store):
    put(store, "bob", "note", "n1", {"text": "mine"})
    put(store, "carol", "note", "n2", {"text": "hers"})
    put(store, "bob", "device", "d1", {"name": "phone"})
    store.put("/attachments/f1", content=b"file", headers=headers("bob") | {"X-Airanis-Filename": "a%20b.txt"})
    store.put("/attachments/f2", content=b"hers", headers=headers("carol"))
    z = zipfile.ZipFile(io.BytesIO(made(store)))
    text = z.read("entities.ndjson").decode()
    assert "mine" in text and "hers" not in text and "phone" not in text
    assert sorted(n for n in z.namelist() if n.startswith("att")) == ["attachments/f1", "attachments/f1.json"]


def test_brings_back_what_is_missing_and_nothing_older(store):
    put(store, "bob", "note", "gone", {"text": "deleted since"}, 1000)
    put(store, "bob", "note", "changed", {"text": "old"}, 1000)
    store.put("/attachments/f1", content=b"file", headers=headers("bob") | {"X-Airanis-Filename": "a.txt"})
    kept = made(store)
    store.delete("/entities/note/gone", headers=headers("bob"))
    put(store, "bob", "note", "changed", {"text": "new"}, 2000)
    put(store, "bob", "note", "later", {"text": "written since"})
    store.delete("/attachments/f1", headers=headers("bob"))
    r = store.put("/backup", content=kept, headers=headers("bob")).json()
    assert r == {"restored": 1, "kept": 1, "files": 1, "vault": "none"}
    assert [get(store, "bob", "note", i)["text"] for i in ("gone", "changed", "later")] == ["deleted since", "new", "written since"]
    f = store.get("/attachments/f1", headers=headers("bob"))
    assert f.content == b"file" and "a.txt" in f.headers["content-disposition"]
    # What came back is newer than its deletion, for the devices that sync.
    assert store.get("/entities/note/gone", headers=headers("bob")).json()["version"] > 1000
    assert store.put("/backup", content=kept, headers=headers("bob")).json()["restored"] == 0


def test_into_another_account(store):
    put(store, "bob", "note", "n1", {"text": "moved"})
    store.put("/backup", content=made(store), headers=headers("dora"))
    assert get(store, "dora", "note", "n1") == {"text": "moved"} and get(store, "bob", "note", "n1") == {"text": "moved"}


def test_the_vault_stays_closed_and_comes_back(store):
    h = headers("bob")
    opened = store.post("/vault/create", json={"code": "2468"}, headers=h).json()["session"]
    ident = store.put("/vault/items", content=b"secret text", headers=h | {"X-Airanis-Filename": "s.txt"}).json()["id"]
    kept = made(store)
    assert b"secret text" not in kept and b"s.txt" not in kept
    assert store.delete("/vault", headers=h | {"X-Airanis-Vault": opened}).status_code == 200
    assert store.put("/backup", content=kept, headers=h).json()["vault"] == "restored"
    again = store.post("/vault/open", json={"code": "2468"}, headers=h).json()["session"]
    assert store.get(f"/vault/items/{ident}", headers=h | {"X-Airanis-Vault": again}).content == b"secret text"
    # Another vault was made meanwhile: never mixed with this one.
    store.delete("/vault", headers=h | {"X-Airanis-Vault": again})
    store.post("/vault/create", json={"code": "1357"}, headers=h)
    assert store.put("/backup", content=kept, headers=h).json()["vault"] == "another"
    assert store.post("/vault/open", json={"code": "1357"}, headers=h).status_code == 200


def test_refused_whole(store):
    put(store, "bob", "note", "n1", {"text": "here"})
    kept = made(store)

    def changed(files):
        out = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(kept)) as src, zipfile.ZipFile(out, "w") as z:
            for n in src.namelist():
                if n not in files:
                    z.writestr(n, src.read(n))
            for n, d in files.items():
                z.writestr(n, d)
        return out.getvalue()
    good = json.dumps(["note", "x", 1, "{}"]) + "\n"
    for bad in (b"nothing", kept[:-30], changed({"attachments/../../evil": b"x"}), changed({"vault/a/b": b"x"}), changed({"other/x": b"x"}),
                changed({"about.json": b'{"format": 99}'}), changed({"entities.ndjson": good + "[1]\n"}),
                changed({"entities.ndjson": good + json.dumps(["note", "y", 1, "{broken"]) + "\n"})):
        assert store.put("/backup", content=bad, headers=headers("dora")).status_code == 400
    assert store.get("/entities/note", headers=headers("dora")).json()["records"] == []


def test_needs_the_gateway(store):
    assert store.get("/backup").status_code == 401 and store.put("/backup", content=b"").status_code == 401


def test_an_assistant_is_shared_only_with_apps_that_know_them(store):
    put(store, "alice", "assistant", "chef", {"name": "Chef", "instructions": "cook"})
    assert store.put("/shares/assistant/chef/bob", headers=headers("alice"), json={}).status_code == 200
    assert store.get("/shared", headers=headers("bob")).json()["items"] == []
    got = store.get("/shared?kinds=conversation,project,assistant", headers=headers("bob")).json()["items"]
    assert [(i["kind"], i["id"], i["owner"]) for i in got] == [("assistant", "chef", "alice")]
    assert "cook" in store.get("/shared/alice/assistant/chef", headers=headers("bob")).text
    assert store.get("/shared/alice/assistant/chef", headers=headers("carol")).status_code in (403, 404)


def test_a_past_reminder_does_not_ring(store):
    put(store, "bob", "reminder", "over", {"text": "a", "at": 1000})
    put(store, "bob", "reminder", "next", {"text": "b", "at": 99999999999999})
    store.put("/backup", content=made(store), headers=headers("dora"))
    assert get(store, "dora", "reminder", "over") is None and get(store, "dora", "reminder", "next")
