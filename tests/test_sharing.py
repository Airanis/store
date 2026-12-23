import json

from conftest import headers

A, B = headers("alice", name="Alice"), headers("bob", name="Bob")


def test_share_project_gives_its_conversations_and_mentions(store):
    store.put("/entities/project/p1", content='{"name": "Trip"}', headers=A)
    store.put("/entities/conversation/c1", content=json.dumps({"projectId": "p1", "messages": []}), headers=A)
    assert store.get("/shared/alice/conversation/c1", headers=B).status_code == 403
    store.put("/shares/project/p1/bob", headers=A)
    kinds = sorted((i["kind"], i["id"]) for i in store.get("/shared", headers=B).json()["items"])
    assert kinds == [("conversation", "c1"), ("project", "p1")]
    assert {u["id"] for u in store.get("/users", headers=A).json()["users"]} == {"bob"}
    assert store.get("/shares/mine", headers=A).json()["shares"][0]["memberName"] == "Bob"
    # Bob writes in the shared conversation and mentions Alice.
    body = {"projectId": "p1", "title": "Trip", "messages": [
        {"role": "user", "content": "@Alice train or car?", "authorId": "bob", "mentions": ["alice", "eve"]}]}
    r = store.put("/shared/alice/conversation/c1", content=json.dumps(body), headers=B)
    assert r.json().get("ok"), r.text
    mentions = store.get("/mentions", headers=A).json()["mentions"]
    assert len(mentions) == 1 and mentions[0]["excerpt"].startswith("@Alice")   # eve has no access: ignored
    store.post("/mentions/ack", json={"items": [{"owner": "alice", "conversationId": "c1", "messageIndex": 0}]}, headers=A)
    assert store.get("/mentions", headers=A).json()["mentions"] == []
    # Bob may create a conversation in the shared project, not elsewhere.
    assert store.put("/shared/alice/conversation/c2", content='{"projectId": "p1"}', headers=B).json()["ok"]
    assert store.put("/shared/alice/conversation/c3", content='{"projectId": "other"}', headers=B).status_code == 403
    store.delete("/shares/project/p1/bob", headers=A)
    assert store.get("/shared", headers=B).json()["items"] == []


def test_push_subscriptions(store):
    assert store.get("/push/key", headers=A).json() == {"publicKey": "", "fcm": False}       # push not configured
    sub = {"endpoint": "https://push.example.org/abc", "keys": {"p256dh": "k", "auth": "a"}}
    assert store.post("/push/subscribe", json=sub, headers=A).json()["ok"]
    assert store.post("/push/subscribe", json={**sub, "endpoint": "http://lan/x"}, headers=A).status_code == 400
    assert store.post("/push/unsubscribe", json={"endpoint": sub["endpoint"]}, headers=A).json()["ok"]


def test_users_keep_the_profile_the_gateway_gave(store):
    store.get("/entities/task", headers=headers("kid", profile="1", name="Kid"))      # alias 1 = child
    store.get("/entities/task", headers=headers("kid"))                               # harness, no profile
    users = {u["id"]: u for u in store.get("/users", headers=headers("service:scheduler")).json()["users"]}
    assert users["kid"]["profile"] == "child"
    store.get("/entities/task", headers=headers("kid", profile="user"))
    users = {u["id"]: u for u in store.get("/users", headers=headers("service:scheduler")).json()["users"]}
    assert users["kid"]["profile"] == "user"


def test_notification_and_sync_documents_are_pushed(store, monkeypatch):
    from airanis_store import push
    sent = []
    monkeypatch.setattr(push, "enabled", lambda cfg: True)
    monkeypatch.setattr(push, "in_background", lambda fn: fn())
    monkeypatch.setattr(push, "send", lambda cfg, engine, user, payload: sent.append((user, payload)) or True)
    store.put("/entities/notification/n1", content=json.dumps({"title": "Done", "body": "Report ready", "conversationId": "c9"}), headers=A)
    store.put("/entities/reminder/r1", content=json.dumps({"text": "Call", "at": 1}), headers=A)
    store.put("/entities/task/t1", content=json.dumps({"title": "x"}), headers=A)              # not pushed
    store.put("/entities/notification/n1", content=json.dumps({"title": "Done", "shown": True}), headers=A)   # seen: not again
    assert [(u, p["type"]) for u, p in sent] == [("alice", "notification"), ("alice", "sync")]
    assert sent[0][1]["conversationId"] == "c9" and sent[1][1]["kind"] == "reminder"


def test_fcm_carries_no_content(store, monkeypatch, tmp_path):
    import json as _json

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    from airanis_store import fcm, push
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    account = tmp_path / "sa.json"
    account.write_text(_json.dumps({"project_id": "p", "client_email": "x@p.iam", "private_key": key}))
    store.app.state.cfg.fcm_service_account = str(account)
    assert store.get("/push/key", headers=A).json()["fcm"] is True
    assert store.post("/push/subscribe", json={"fcm": "tok:EN_1"}, headers=A).json()["ok"]
    assert store.post("/push/subscribe", json={"fcm": "bad token!"}, headers=A).status_code == 400
    calls = []

    class R:
        def __init__(self, status, j=None):
            self.status_code, self._j, self.text = status, j or {}, ""

        def json(self):
            return self._j

        def raise_for_status(self):
            pass

    def post(url, **kw):
        calls.append((url, kw))
        return R(200, {"access_token": "at", "expires_in": 3600}) if "oauth2" in url or "token" in url else R(200)
    monkeypatch.setattr(fcm.httpx, "post", post)
    assert push.send(store.app.state.cfg, store.app.state.engine, "alice", {"type": "message", "id": "m1", "title": "Bob", "body": "secret"})
    sent = calls[-1][1]["json"]["message"]
    assert sent["token"] == "tok:EN_1" and sent["data"] == {"type": "message", "id": "m1"}
