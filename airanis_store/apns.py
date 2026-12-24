"""Apple Push Notification service, for the iOS app.

Apple only accepts the key of the team that signed the app: [push] apns_key, apns_key_id, apns_team_id and apns_topic are
those of whoever builds it with a paid developer account. Apple carries a wake-up and sealed content: title and text are
encrypted for the device (the Web Push scheme, RFC 8291), with keys the app made and gave at registration, and opened there
by the app's notification extension.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path

import http_ece
import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

PREFIX = "apns:"
SANDBOX = PREFIX + "sandbox:"             # an app signed for development
HOSTS = {False: "https://api.push.apple.com", True: "https://api.sandbox.push.apple.com"}
KEPT = ("type", "id", "title", "body", "tag", "owner", "conversationId")


class Gone(Exception):
    """The token is no longer valid (app removed): forget the subscription."""


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _raw(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def valid(sub: dict) -> bool:
    keys = sub.get("keys")
    if not re.fullmatch(r"[0-9a-f]{32,400}", str(sub["apns"])) or not isinstance(keys, dict):
        return False
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), _raw(str(keys.get("p256dh") or "")))
        return len(_raw(str(keys.get("auth") or ""))) == 16
    except ValueError:
        return False


def endpoint(sub: dict) -> str:
    return (SANDBOX if sub.get("sandbox") is True else PREFIX) + sub["apns"]


def seal(p256dh: str, auth: str, payload: dict) -> str:
    """The payload for this device only. Apple takes 4 KB in all: a long text is cut."""
    kept = {k: str(payload[k]) for k in KEPT if payload.get(k)}
    while len(raw := json.dumps(kept, ensure_ascii=False).encode()) > 2600 and kept.get("body"):
        kept["body"] = kept["body"][:len(kept["body"]) * 3 // 4]
    return base64.b64encode(http_ece.encrypt(raw, salt=os.urandom(16), private_key=ec.generate_private_key(ec.SECP256R1()),
                                             dh=_raw(p256dh), auth_secret=_raw(auth), version="aes128gcm")).decode()


class Apns:
    def __init__(self, key: str, key_id: str, team_id: str, topic: str):
        self.path, self.key_id, self.team_id, self.topic = Path(key), key_id, team_id, topic
        self._token: tuple[float, str] = (0.0, "")
        self._clients: dict[bool, httpx.Client] = {}
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self.path.is_file()

    def token(self) -> str:
        """Signed once for 50 minutes: Apple refuses one older than an hour, or renewed too often."""
        with self._lock:
            until, token = self._token
            if token and time.time() < until:
                return token
            key = serialization.load_pem_private_key(self.path.read_bytes(), password=None)
            head = _b64(json.dumps({"alg": "ES256", "kid": self.key_id}).encode())
            claims = _b64(json.dumps({"iss": self.team_id, "iat": int(time.time())}).encode())
            r, s = decode_dss_signature(key.sign(f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256())))
            token = f"{head}.{claims}.{_b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"
            self._token = (time.time() + 3000, token)
            return token

    def _post(self, sandbox: bool, path: str, body: dict, headers: dict) -> httpx.Response:
        with self._lock:                                  # Apple speaks HTTP/2 only, and wants the connection kept
            client = self._clients.get(sandbox) or self._clients.setdefault(sandbox, httpx.Client(http2=True, timeout=10))
        return client.post(HOSTS[sandbox] + path, json=body, headers=headers)

    def send(self, to: str, p256dh: str, auth: str, payload: dict) -> None:
        sandbox = to.startswith(SANDBOX)
        headers = {"authorization": f"bearer {self.token()}", "apns-topic": self.topic, "apns-expiration": str(int(time.time()) + 86400)}
        if payload.get("type") == "sync":
            body = {"aps": {"content-available": 1}}
            headers |= {"apns-push-type": "background", "apns-priority": "5"}
        else:
            # Shown as it is, in the device's language, when the extension cannot open the sealed part.
            body = {"aps": {"alert": {"loc-key": "push_new"}, "sound": "default", "mutable-content": 1}, "sealed": seal(p256dh, auth, payload)}
            headers |= {"apns-push-type": "alert", "apns-priority": "10",
                        "apns-collapse-id": hashlib.sha256(str(payload.get("tag") or payload.get("id")).encode()).hexdigest()[:32]}
        r = self._post(sandbox, "/3/device/" + to.removeprefix(SANDBOX).removeprefix(PREFIX), body, headers)
        if r.status_code == 410 or (r.status_code == 400 and "BadDeviceToken" in r.text):
            raise Gone()
        r.raise_for_status()
