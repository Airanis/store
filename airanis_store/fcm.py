"""Firebase Cloud Messaging (HTTP v1), for Android apps built with Firebase: no distributor app on the phone.

Google only carries a wake-up: the message holds a type and an identifier, never a title or a text; the app then
fetches what it needs from the store. Set [push] fcm_service_account to the service account JSON of the Firebase
project (Firebase console, Project settings, Service accounts).
"""
from __future__ import annotations

import base64
import json
import logging
import threading
import time
from pathlib import Path

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

logger = logging.getLogger("airanis.store.fcm")
SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
PREFIX = "fcm:"
KEPT = ("type", "id", "kind", "tag")          # all Google sees of a notification


class Gone(Exception):
    """The token is no longer valid (app removed, data cleared): forget the subscription."""


class Fcm:
    def __init__(self, path: str):
        self.path = Path(path) if path else None
        self._account: dict | None = None
        self._token: tuple[float, str] = (0.0, "")
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self.path and self.path.is_file())

    def account(self) -> dict:
        if self._account is None:
            self._account = json.loads(self.path.read_text())
        return self._account

    def _jwt(self, a: dict) -> str:
        def b64(raw: bytes) -> str:
            return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
        now = int(time.time())
        head = b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
        claims = b64(json.dumps({"iss": a["client_email"], "scope": SCOPE, "aud": a.get("token_uri", "https://oauth2.googleapis.com/token"),
                                 "iat": now, "exp": now + 3600}).encode())
        key = serialization.load_pem_private_key(a["private_key"].encode(), password=None)
        sig = key.sign(f"{head}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{head}.{claims}.{b64(sig)}"

    def access_token(self) -> str:
        with self._lock:
            at, token = self._token
            if token and time.time() < at:
                return token
            a = self.account()
            r = httpx.post(a.get("token_uri", "https://oauth2.googleapis.com/token"), timeout=10,
                           data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": self._jwt(a)})
            r.raise_for_status()
            j = r.json()
            self._token = (time.time() + int(j.get("expires_in", 3600)) - 300, j["access_token"])
            return self._token[1]

    def send(self, token: str, payload: dict) -> None:
        data = {k: str(payload[k]) for k in KEPT if payload.get(k)}
        body = {"message": {"token": token, "data": data, "android": {"priority": "high", "ttl": "86400s"}}}
        r = httpx.post(f"https://fcm.googleapis.com/v1/projects/{self.account()['project_id']}/messages:send", json=body,
                       headers={"Authorization": f"Bearer {self.access_token()}"}, timeout=10)
        if r.status_code == 404 or (r.status_code == 400 and "UNREGISTERED" in r.text):
            raise Gone()
        r.raise_for_status()
