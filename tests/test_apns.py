import base64
import json

import http_ece
import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from conftest import headers

A = headers("alice")
b64 = lambda raw: base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
raw = lambda text: base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def test_apple_carries_sealed_content_only(store, monkeypatch, tmp_path):
    from airanis_store import apns, push
    cfg = store.app.state.cfg
    server, device = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    (tmp_path / "k.p8").write_bytes(server.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    cfg.apns_key, cfg.apns_key_id, cfg.apns_team_id = str(tmp_path / "k.p8"), "KEY1", "TEAM1"
    assert store.get("/push/key", headers=A).json()["apns"] is True
    auth = b"0123456789abcdef"
    keys = {"p256dh": b64(device.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)), "auth": b64(auth)}
    for bad in ({"apns": "../x", "keys": keys}, {"apns": "ab" * 32}, {"apns": "ab" * 32, "keys": {**keys, "auth": "aa"}}, {"apns": "ab" * 32, "keys": {**keys, "p256dh": "BAAA"}}):
        assert store.post("/push/subscribe", json=bad, headers=A).status_code == 400, bad
    assert store.post("/push/subscribe", json={"apns": "ab" * 32, "keys": keys}, headers=A).json()["ok"]
    assert store.post("/push/subscribe", json={"apns": "cd" * 32, "sandbox": True, "keys": keys}, headers=A).json()["ok"]

    sent, status = [], {}

    def answer(request):
        sent.append(request)
        code, reason = status.get(request.url.host, (200, ""))
        return httpx.Response(code, json={"reason": reason})
    real = httpx.Client
    monkeypatch.setattr(apns.httpx, "Client", lambda **k: real(transport=httpx.MockTransport(answer)) if k["http2"] else None)
    push._apns.clear()
    long = {"type": "notification", "id": "n1", "title": "Médecin", "body": "é" * 3000, "tag": "notification:n1", "conversationId": "c1", "url": "https://x"}
    assert push.send(cfg, store.app.state.engine, "alice", long)
    assert {r.url.host for r in sent} == {"api.push.apple.com", "api.sandbox.push.apple.com"}
    r = next(r for r in sent if r.url.host == "api.push.apple.com")
    assert r.url.path == "/3/device/" + "ab" * 32 and r.headers["apns-topic"] == "org.airanis.app" and r.headers["apns-push-type"] == "alert"
    assert len(r.content) <= 4096 and "Médecin".encode() not in r.content and b"c1" not in r.content.split(b'"sealed"')[0]
    opened = json.loads(http_ece.decrypt(base64.b64decode(json.loads(r.content)["sealed"]), private_key=device, auth_secret=auth, version="aes128gcm"))
    assert opened["title"] == "Médecin" and opened["conversationId"] == "c1" and opened["body"].startswith("éé") and "url" not in opened
    head, claims, sig = r.headers["authorization"].removeprefix("bearer ").split(".")
    s = raw(sig)
    server.public_key().verify(encode_dss_signature(int.from_bytes(s[:32], "big"), int.from_bytes(s[32:], "big")), f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))
    assert json.loads(raw(head))["kid"] == "KEY1" and json.loads(raw(claims))["iss"] == "TEAM1"

    sent.clear()
    push.send(cfg, store.app.state.engine, "alice", {"type": "sync", "kind": "reminder", "id": "r1"})
    assert json.loads(sent[0].content) == {"aps": {"content-available": 1}} and sent[0].headers["apns-push-type"] == "background"

    status |= {"api.push.apple.com": (410, "Unregistered"), "api.sandbox.push.apple.com": (400, "BadDeviceToken")}
    assert not push.send(cfg, store.app.state.engine, "alice", long)
    sent.clear()
    push.send(cfg, store.app.state.engine, "alice", long)
    assert sent == []                                      # both forgotten


def test_the_real_client_speaks_http2():
    assert httpx.Client(http2=True)
