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
    assert store.get("/push/key", headers=A).json() == {"publicKey": "", "fcm": False, "apns": False}       # push not configured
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


# Two people in one conversation -------------------------------------------------------------------------------------

def shared(store, *messages, at=1000):
    store.put("/entities/conversation/s1", content=json.dumps({"id": "s1", "title": "Trip", "pinned": True, "updatedAt": at,
              "messages": list(messages)}), headers=A)
    assert store.put("/shares/conversation/s1/bob", headers=A).json()["ok"]


def user(text, **more):
    return {"role": "user", "content": text, **more}


def answer(text, **more):
    return {"role": "assistant", "content": text, **more}


def read(store, headers=A):
    path = "/entities/conversation/s1" if headers is A else "/shared/alice/conversation/s1"
    return json.loads(store.get(path, headers=headers).json()["data"])


def write(store, headers, base, *messages, at=2000, **more):
    path = "/entities/conversation/s1" if headers is A else "/shared/alice/conversation/s1"
    r = store.put(f"{path}?base={base}", content=json.dumps({"id": "s1", "title": "Trip", "updatedAt": at,
                                                             "messages": list(messages), **more}), headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def test_nobody_loses_what_they_wrote_at_the_same_time(store):
    shared(store, user("hello"), answer("hi"))
    start = [user("hello"), answer("hi")]
    r = write(store, B, 1000, *start, user("train?"), answer("yes"), at=3000)
    assert r["merged"] is False and r["updatedAt"] == 3000
    # Alice wrote from the copy she had, with an earlier clock: both exchanges stay, Bob's first.
    r = write(store, A, 1000, *start, user("hotel?"), answer("two"), at=2500)
    assert r["merged"] is True and r["updatedAt"] == 3001
    texts = [m["content"] for m in read(store)["messages"]]
    assert texts == ["hello", "hi", "train?", "yes", "hotel?", "two"]
    assert [m["content"] for m in json.loads(r["data"])["messages"]] == texts
    # Sent again after a lost connection: nothing twice.
    write(store, A, 1000, *start, user("hotel?"), answer("two"), at=2600)
    assert [m["content"] for m in read(store)["messages"]] == texts


def test_a_deletion_made_on_the_current_copy_stays(store):
    shared(store, user("hello"), answer("hi"), user("oops"), answer("?"))
    write(store, A, 1000, user("hello"), answer("hi"), at=500)            # a slow clock changes nothing
    assert len(read(store)["messages"]) == 2 and read(store)["updatedAt"] == 1001


def test_messages_are_signed_by_who_writes_them(store):
    shared(store, user("hello"))
    write(store, B, 1000, user("hello"), user("I am Alice", authorId="alice", authorName="Alice"), answer("ok"))
    got = read(store)["messages"]
    assert "authorId" not in got[0] or got[0]["authorId"] == "alice"
    assert [m["authorId"] for m in got[1:]] == ["bob", "bob"] and got[1]["authorName"] == "Bob"
    # Alice cannot put words in Bob's mouth either, and Bob's own stay his in her copy.
    at = read(store)["updatedAt"]
    write(store, A, at, *got, user("sure", authorId="bob"), at=9000)
    assert [m.get("authorId") for m in read(store)["messages"]][1:] == ["bob", "bob", "alice"]


def test_a_member_does_not_change_what_is_the_owners(store):
    shared(store, user("hello"))
    write(store, B, 1000, user("hello"), user("me"), projectId="p9", pinned=False, archived=True)
    got = read(store)
    assert got["pinned"] is True and "archived" not in got and "projectId" not in got
    store.delete("/entities/conversation/s1", headers=A)
    r = store.put("/shared/alice/conversation/s1", content='{"messages": []}', headers=B)
    assert r.status_code == 404


def test_only_what_changed_is_sent(store):
    shared(store, user("hello"))
    item = store.get("/shared?metadata_only=1", headers=B).json()["items"][0]
    assert "data" not in item and item["version"]
    same = store.get(f"/shared/alice/conversation/s1?known={item['version']}", headers=B).json()
    assert same["unchanged"] is True and "data" not in same
    write(store, A, 1000, user("hello"), user("again"))
    assert "data" in store.get(f"/shared/alice/conversation/s1?known={item['version']}", headers=B).json()


def test_files_of_the_answers_are_seen_by_everyone_in_the_conversation(store):
    shared(store, user("draw"), answer("done", creations=[{"id": "k", "attachment": "f-alice"}]))
    store.put("/attachments/f-alice", content=b"cat", headers=A)
    store.put("/attachments/f-secret", content=b"secret", headers=A)
    store.put("/attachments/f-bob", content=b"dog", headers=B)
    path = "/shared/alice/conversation/s1/attachments/"
    assert store.get(path + "f-alice", headers=B).content == b"cat"
    assert store.get(path + "f-secret", headers=B).status_code == 404
    assert store.get(path + "f-alice", headers=headers("eve", name="Eve")).status_code == 403
    # A file named in a message of Bob's is looked for in Bob's account: Alice's others stay hers.
    messages = read(store)["messages"]
    write(store, B, 1000, *messages, answer("x", authorId="alice", creations=[{"attachment": "f-secret"}]),
          answer("y", creations=[{"attachment": "f-bob"}]))
    assert store.get(path + "f-secret", headers=B).status_code == 404
    assert store.get(path + "f-bob", headers=A).content == b"dog"


def test_sharing_follows_the_rules_of_messages(store):
    store.put("/entities/conversation/s1", content='{"id": "s1", "messages": []}', headers=A)
    store.put("/messages/settings", json={"receive": "nobody"}, headers=B)
    assert store.put("/shares/conversation/s1/bob", headers=A).status_code == 403
