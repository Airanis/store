import json

import pytest
from fastapi.testclient import TestClient

from airanis_store.app import create_app
from airanis_store.config import Config, Group

T = "tok"


def h(user, profile="", **extra):
    return {"Authorization": f"Bearer {T}", "X-Airanis-User": user, **({"X-Airanis-Profile": profile} if profile else {}), **extra}


@pytest.fixture
def family(tmp_path):
    cfg = Config(token=T, database_url=f"sqlite:///{tmp_path}/s.db", attachment_dir=tmp_path / "a", admins=["dad"],
                 groups={"family": Group("family", members=["dad", "mum", "kid"])})
    with TestClient(create_app(cfg, extensions=[])) as c:
        for who, profile in (("dad", "admin"), ("mum", "user"), ("kid", "child"), ("stranger", "user")):
            c.get("/entities/x", headers=h(who, profile))          # the store learns them
        yield c


def test_messages_with_files_and_rules(family):
    assert family.put("/attachments/f1", content=b"hello", headers=h("mum", "user", **{"X-Airanis-Filename": "note.txt"})).json()["ok"]
    r = family.post("/messages", json={"to": ["kid"], "text": "Dinner at 7", "files": ["f1"]}, headers=h("mum", "user"))
    assert r.json()["recipients"] == 1
    got = [json.loads(i) for i in family.get("/entities/message", headers=h("kid", "child")).json()["items"]]
    assert got[0]["text"] == "Dinner at 7" and got[0]["from"] == "mum" and not got[0]["read"]
    assert got[0]["files"][0]["name"] == "note.txt"
    assert family.get("/attachments/f1", headers=h("kid", "child")).content == b"hello"
    mine = [json.loads(i) for i in family.get("/entities/message", headers=h("mum", "user")).json()["items"]]
    assert mine[0]["outgoing"]
    # A child receives from their groups only; a stranger cannot write to them.
    assert family.post("/messages", json={"to": ["kid"], "text": "hi"}, headers=h("stranger", "user")).status_code == 403
    assert "kid" not in [c["id"] for c in family.get("/messages/contacts", headers=h("stranger", "user")).json()["contacts"]]
    # Group: every member but the sender.
    assert family.post("/messages", json={"to": ["group:family"], "text": "All"}, headers=h("dad", "admin")).json()["recipients"] == 2
    # Nobody writes to mum once she says so; the admin forbids the kid to send.
    family.put("/messages/settings", json={"receive": "nobody"}, headers=h("mum", "user"))
    assert family.post("/messages", json={"to": ["mum"], "text": "?"}, headers=h("dad", "admin")).status_code == 403
    family.put("/messages/admin/kid", json={"send": False, "locked": True}, headers=h("dad", "admin"))
    assert family.post("/messages", json={"to": ["dad"], "text": "x"}, headers=h("kid", "child")).status_code == 403
    assert family.put("/messages/settings", json={"receive": "everyone"}, headers=h("kid", "child")).status_code == 403
    assert family.put("/messages/admin/kid", json={"send": True}, headers=h("mum", "user")).status_code == 403


def test_vault(family):
    me = h("mum", "user")
    assert family.get("/vault/state", headers=me).json() == {"exists": False, "open": False}
    assert family.put("/vault/items", content=b"x", headers=me).status_code == 409
    created = family.post("/vault/create", json={"code": "1234abcd"}, headers=me).json()
    recovery, session = created["recovery"], created["session"]
    # Adding needs no session; reading does.
    family.put("/vault/items", content=b"secret bytes", headers={**me, "X-Airanis-Filename": "a.txt", "Content-Type": "text/plain"})
    family.put("/attachments/f2", content=b"from chat", headers={**me, "X-Airanis-Filename": "b.jpg"})
    family.post("/vault/items/from-attachment/f2", headers=me)
    assert family.get("/vault/items", headers=me).status_code == 401
    items = family.get("/vault/items", headers={**me, "X-Airanis-Vault": session}).json()["items"]
    assert sorted(i["name"] for i in items) == ["a.txt", "b.jpg"]
    a = next(i for i in items if i["name"] == "a.txt")
    assert family.get(f"/vault/items/{a['id']}", headers={**me, "X-Airanis-Vault": session}).content == b"secret bytes"
    # Another person's session opens nothing of mine.
    other = family.post("/vault/create", json={"code": "9999zzzz"}, headers=h("dad", "admin")).json()["session"]
    assert family.get("/vault/items", headers={**me, "X-Airanis-Vault": other}).status_code == 401
    family.post("/vault/close", headers={**me, "X-Airanis-Vault": session})
    assert family.post("/vault/open", json={"code": "wrong"}, headers=me).status_code == 403
    again = family.post("/vault/open", json={"recovery": recovery.lower()}, headers=me).json()["session"]
    assert family.delete(f"/vault/items/{a['id']}", headers={**me, "X-Airanis-Vault": again}).json()["ok"]
    assert len(family.get("/vault/items", headers={**me, "X-Airanis-Vault": again}).json()["items"]) == 1
    # Nothing in clear on disk.
    from pathlib import Path
    root = Path(family.app.state.cfg.attachment_dir).parent / "vault"
    assert not any(b"secret bytes" in f.read_bytes() for f in root.rglob("*") if f.is_file())


def test_vault_can_be_deleted(family):
    me = h("kid", "child")
    session = family.post("/vault/create", json={"code": "abcdef"}, headers=me).json()["session"]
    assert family.delete("/vault", headers=me).status_code == 401
    assert family.delete("/vault", headers={**me, "X-Airanis-Vault": session}).json()["ok"]
    assert family.get("/vault/state", headers=me).json() == {"exists": False, "open": False}
