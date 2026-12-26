"""The vault: each person's private files, encrypted on disk, opened with a code.

- Each account's vault has its own X25519 key pair. The PUBLIC key is enough to ADD a file: anything can be put in
  the vault (from a chat, the library, a message) without opening it, and nothing is ever written in clear.
- The PRIVATE key exists on disk only encrypted (AES-256-GCM), twice: by a key derived from the code (scrypt) and by
  the recovery key given once, at creation. Opening the vault decrypts it in memory for a session (10 minutes
  without activity, 1 hour at most); closing it, or restarting the store, forgets it.
- Each file has its own random AES key, wrapped for the public key (ephemeral X25519 + HKDF); its content and its
  card (name, type, date, source) are encrypted with it. Files on disk are named by a random id.

Limits: a short code can be guessed offline by someone who copies the disk; a long code resists. While it is open,
the server sees the content. Code AND recovery key lost: content lost.

    GET  /vault/state                    {exists, open}
    POST /vault/create {code}            -> {recovery, session}
    POST /vault/open {code | recovery}   -> {session}     (header X-Airanis-Vault: <session> afterwards)
    POST /vault/close, POST /vault/code {code}, DELETE /vault (all of it, open vault only)
    PUT  /vault/items                    a file (X-Airanis-Filename, Content-Type, X-Airanis-Source): no session needed
    POST /vault/items/from-attachment/{id}   one of the caller's attachments, put in the vault (no session needed)
    GET  /vault/items, GET/DELETE /vault/items/{id}
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Callable
from urllib.parse import unquote

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import Response

from .config import Config

HEADER = "x-airanis-vault"
IDLE, MAX_AGE = 600, 3600
SCRYPT = {"n": 2 ** 17, "r": 8, "p": 1}       # 128 MiB, about half a second per try
MIN_CODE = 4

_sessions: dict[str, dict] = {}
_lock = threading.Lock()


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def _unb64(s: str) -> bytes:
    return base64.b64decode(s)


def _scrypt(code: str, salt: bytes, p: dict) -> bytes:
    return hashlib.scrypt(code.encode(), salt=salt, n=p["n"], r=p["r"], p=p["p"], maxmem=256 * 1024 * 1024, dklen=32)


def _seal(key: bytes, data: bytes, aad: bytes = b"") -> bytes:
    nonce = os.urandom(12)
    return nonce + AESGCM(key).encrypt(nonce, data, aad)


def _open(key: bytes, blob: bytes, aad: bytes = b"") -> bytes:
    return AESGCM(key).decrypt(blob[:12], blob[12:], aad)


def _hkdf(shared: bytes) -> bytes:
    return HKDF(algorithm=SHA256(), length=32, salt=None, info=b"airanis-vault-item").derive(shared)


def _raw_priv(k: X25519PrivateKey) -> bytes:
    return k.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())


def _raw_pub(k: X25519PublicKey) -> bytes:
    return k.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def _recovery_key(recovery: str) -> bytes:
    return hashlib.sha256(("airanis-vault-recovery:" + recovery.replace("-", "").strip().upper()).encode()).digest()


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def install(app: FastAPI, cfg: Config, caller: Callable) -> Callable[[str], Path]:
    """Returns where someone's vault is kept, for the backup."""
    root = cfg.attachment_dir.parent / "vault"

    def home(owner: str) -> Path:
        return root / hashlib.sha256(owner.encode()).hexdigest()

    def key_file(owner: str) -> dict | None:
        f = home(owner) / "key.json"
        return json.loads(f.read_text()) if f.is_file() else None

    def wrap_code(priv: bytes, code: str) -> dict:
        salt = os.urandom(16)
        return {"salt": _b64(salt), **SCRYPT, "box": _b64(_seal(_scrypt(code, salt, SCRYPT), priv))}

    def new_session(owner: str, priv: X25519PrivateKey) -> str:
        token = secrets.token_urlsafe(24)
        now = time.time()
        with _lock:
            for t, s in list(_sessions.items()):
                if s["owner"] == owner or now - s["last"] > IDLE or now - s["created"] > MAX_AGE:
                    _sessions.pop(t, None)
            _sessions[token] = {"owner": owner, "priv": priv, "created": now, "last": now}
        return token

    def session(request: Request, owner: str) -> X25519PrivateKey:
        token = request.headers.get(HEADER, "")
        now = time.time()
        with _lock:
            s = _sessions.get(token)
            if not s or s["owner"] != owner or now - s["last"] > IDLE or now - s["created"] > MAX_AGE:
                _sessions.pop(token, None)
                raise HTTPException(401, "vault closed")
            s["last"] = now
            return s["priv"]

    async def body_json(request: Request) -> dict:
        try:
            data = json.loads(await request.body() or b"{}")
        except ValueError:
            raise HTTPException(400, "invalid JSON")
        return data if isinstance(data, dict) else {}

    def add(owner: str, data: bytes, card: dict) -> dict:
        k = key_file(owner)
        if k is None:
            raise HTTPException(409, "no vault yet")
        if len(data) > cfg.max_attachment_bytes:
            raise HTTPException(413, "file too large")
        item_key = os.urandom(32)
        eph = X25519PrivateKey.generate()
        shared = eph.exchange(X25519PublicKey.from_public_bytes(_unb64(k["public"])))
        ident = secrets.token_hex(12)
        card = {**card, "id": ident, "size": len(data), "at": int(time.time() * 1000)}
        d = home(owner) / "items"
        _write(d / f"{ident}.key", _raw_pub(eph.public_key()) + _seal(_hkdf(shared), item_key, ident.encode()))
        _write(d / f"{ident}.card", _seal(item_key, json.dumps(card, ensure_ascii=False).encode(), b"card" + ident.encode()))
        _write(d / f"{ident}.bin", _seal(item_key, data, b"data" + ident.encode()))
        return {"id": ident, "size": len(data)}

    def item_key(owner: str, priv: X25519PrivateKey, ident: str) -> bytes:
        if not ident.isalnum() or len(ident) > 40:
            raise HTTPException(400, "invalid id")
        f = home(owner) / "items" / f"{ident}.key"
        if not f.is_file():
            raise HTTPException(404, "no such item")
        blob = f.read_bytes()
        shared = priv.exchange(X25519PublicKey.from_public_bytes(blob[:32]))
        return _open(_hkdf(shared), blob[32:], ident.encode())

    @app.get("/vault/state")
    def state(request: Request, who=Depends(caller)):
        exists = key_file(who.user_id) is not None
        try:
            opened = exists and session(request, who.user_id) is not None
        except HTTPException:
            opened = False
        return {"exists": exists, "open": opened}

    @app.post("/vault/create")
    async def create(request: Request, who=Depends(caller)):
        code = str((await body_json(request)).get("code") or "")
        if len(code) < MIN_CODE:
            raise HTTPException(400, f"code too short ({MIN_CODE} characters at least)")
        if key_file(who.user_id) is not None:
            raise HTTPException(409, "the vault exists already")
        priv = X25519PrivateKey.generate()
        raw = _raw_priv(priv)
        recovery = "-".join(secrets.token_hex(2).upper() for _ in range(6))
        _write(home(who.user_id) / "key.json", json.dumps({
            "public": _b64(_raw_pub(priv.public_key())), "code": await asyncio.to_thread(wrap_code, raw, code),
            "recovery": _b64(_seal(_recovery_key(recovery), raw))}).encode())
        return {"recovery": recovery, "session": new_session(who.user_id, priv)}

    @app.post("/vault/open")
    async def open_vault(request: Request, who=Depends(caller)):
        body = await body_json(request)
        k = key_file(who.user_id)
        if k is None:
            raise HTTPException(404, "no vault yet")
        try:
            if body.get("recovery"):
                raw = _open(_recovery_key(str(body["recovery"])), _unb64(k["recovery"]))
            else:
                c = k["code"]   # scrypt is slow on purpose: off the event loop
                raw = _open(await asyncio.to_thread(_scrypt, str(body.get("code") or ""), _unb64(c["salt"]), c), _unb64(c["box"]))
        except (InvalidTag, ValueError, KeyError):
            await asyncio.sleep(1)
            raise HTTPException(403, "wrong code")
        return {"session": new_session(who.user_id, X25519PrivateKey.from_private_bytes(raw))}

    @app.post("/vault/close")
    def close(request: Request, who=Depends(caller)):
        with _lock:
            s = _sessions.get(request.headers.get(HEADER, ""))
            if s and s["owner"] == who.user_id:
                _sessions.pop(request.headers.get(HEADER, ""), None)
        return {"ok": True}

    @app.delete("/vault")
    def destroy(request: Request, who=Depends(caller)):
        """Deletes the whole vault, its files and its keys (the vault must be open)."""
        session(request, who.user_id)
        import shutil
        shutil.rmtree(home(who.user_id), ignore_errors=True)
        with _lock:
            for t, s in list(_sessions.items()):
                if s["owner"] == who.user_id:
                    _sessions.pop(t, None)
        return {"ok": True}

    @app.post("/vault/code")
    async def change_code(request: Request, who=Depends(caller)):
        priv = session(request, who.user_id)
        code = str((await body_json(request)).get("code") or "")
        if len(code) < MIN_CODE:
            raise HTTPException(400, f"code too short ({MIN_CODE} characters at least)")
        k = key_file(who.user_id)
        k["code"] = await asyncio.to_thread(wrap_code, _raw_priv(priv), code)
        _write(home(who.user_id) / "key.json", json.dumps(k).encode())
        return {"ok": True}

    @app.put("/vault/items")
    async def put_item(request: Request, who=Depends(caller)):
        data = await request.body()
        return add(who.user_id, data, {
            "name": unquote(request.headers.get("x-airanis-filename", "file"))[:180],
            "type": request.headers.get("content-type", "application/octet-stream")[:100],
            "source": unquote(request.headers.get("x-airanis-source", ""))[:120]})

    @app.post("/vault/items/from-attachment/{attachment_id}")
    def from_attachment(attachment_id: str, who=Depends(caller)):
        from .app import _ID_CHARS
        if not attachment_id or set(attachment_id) - _ID_CHARS or attachment_id.startswith("."):
            raise HTTPException(400, "invalid attachment id")
        src = cfg.attachment_dir / hashlib.sha256(who.user_id.encode()).hexdigest() / attachment_id
        if not src.is_file():
            raise HTTPException(404, "no such attachment")
        meta_file = src.with_name(src.name + ".json")
        meta = json.loads(meta_file.read_text()) if meta_file.exists() else {}
        return add(who.user_id, src.read_bytes(), {"name": meta.get("filename", attachment_id),
                                                   "type": meta.get("content_type", ""), "source": "attachment"})

    @app.get("/vault/items")
    def list_items(request: Request, who=Depends(caller)):
        priv = session(request, who.user_id)
        out = []
        d = home(who.user_id) / "items"
        for f in sorted(d.glob("*.card")) if d.is_dir() else []:
            ident = f.stem
            try:
                out.append(json.loads(_open(item_key(who.user_id, priv, ident), f.read_bytes(), b"card" + ident.encode())))
            except (InvalidTag, HTTPException, ValueError):
                continue
        return {"items": sorted(out, key=lambda c: -c.get("at", 0))}

    @app.get("/vault/items/{ident}")
    def get_item(ident: str, request: Request, who=Depends(caller)):
        priv = session(request, who.user_id)
        k = item_key(who.user_id, priv, ident)
        d = home(who.user_id) / "items"
        card = json.loads(_open(k, (d / f"{ident}.card").read_bytes(), b"card" + ident.encode()))
        data = _open(k, (d / f"{ident}.bin").read_bytes(), b"data" + ident.encode())
        name = str(card.get("name", "file")).replace('"', "")
        from .app import content_disposition
        return Response(data, media_type=card.get("type") or "application/octet-stream",
                        headers={"Content-Disposition": content_disposition(name), "Cache-Control": "no-store"})

    @app.delete("/vault/items/{ident}")
    def delete_item(ident: str, request: Request, who=Depends(caller)):
        session(request, who.user_id)
        if not ident.isalnum():
            raise HTTPException(400, "invalid id")
        for ext in ("key", "card", "bin"):
            (home(who.user_id) / "items" / f"{ident}.{ext}").unlink(missing_ok=True)
        return {"ok": True}

    return home
