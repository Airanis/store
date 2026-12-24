"""The app attached to a shared conversation: everyone in it opens the page, whoever's account holds it.

A page keeps what one does in it (boxes ticked…). Shared, its owner chooses: each person their own ("own", the default:
the apps keep it in each account, as for a page of one's own) or the same for everyone ("common", kept here). Two
people changing the common state at once lose nothing: a client sends what it started from (base), and only what it
changed is put into the state (merge).

Kept as the "chat_app" document of the conversation's owner: {id: the conversation's, data, states: {page: state}}.

    GET /shared/{owner}/conversation/{id}/app                 {data: "own" | "common"}
    PUT /shared/{owner}/conversation/{id}/app  {data}         its owner only
    GET /shared/{owner}/conversation/{id}/app/{page}?known=   {data, version, page (unless version is known), state}
    PUT /shared/{owner}/conversation/{id}/app/{page}/state  {base, state}  -> {state}     common only
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable

from fastapi import Body, Depends, FastAPI, HTTPException
from sqlmodel import Session

from . import sharing
from .models import StoredEntity

KIND = "chat_app"
MAX_STATE = 200_000
MAX_PAGES = 20
_NONE = object()


def merge(base: Any, mine: Any, stored: Any) -> Any:
    """What [mine] changed since [base], put into [stored]; key by key in objects, the rest as a whole."""
    if mine == base:
        return stored
    if isinstance(mine, dict) and isinstance(stored, dict):
        before = base if isinstance(base, dict) else {}
        out = {}
        for key in [*stored, *(k for k in mine if k not in stored)]:
            value = merge(before.get(key, _NONE), mine.get(key, _NONE), stored.get(key, _NONE))
            if value is not _NONE:
                out[key] = value
        return out
    return mine


def install(app: FastAPI, engine, caller: Callable, can_access: Callable) -> None:
    lock = threading.Lock()

    def conversation(session: Session, who, owner: str, ident: str) -> dict:
        if who.user_id != owner and not can_access(session, who.user_id, owner, "conversation", ident):
            raise HTTPException(403, "not shared with you")
        row = session.get(StoredEntity, {"user_id": owner, "kind": "conversation", "id": ident})
        if not row or row.deleted:
            raise HTTPException(404, "no such conversation")
        return json.loads(row.data_json)

    def kept(session: Session, owner: str, ident: str) -> dict:
        row = session.get(StoredEntity, {"user_id": owner, "kind": KIND, "id": ident})
        data = json.loads(row.data_json) if row and not row.deleted else {}
        return {"id": ident, "data": "common" if data.get("data") == "common" else "own", "states": data.get("states") or {}}

    def keep(session: Session, owner: str, ident: str, data: dict) -> None:
        now = int(time.time() * 1000)
        row = session.get(StoredEntity, {"user_id": owner, "kind": KIND, "id": ident}) or StoredEntity(user_id=owner, kind=KIND, id=ident, data_json="{}")
        row.data_json = json.dumps({**data, "updatedAt": now}, ensure_ascii=False)
        row.logical_version, row.updated_at, row.deleted = now, time.time(), False
        session.add(row)
        session.commit()

    def page_of(session: Session, owner: str, ident: str, conv: dict, page: str) -> StoredEntity:
        account = sharing.account_of(conv, sharing.PAGE + page, owner)
        # Its author must still be in the conversation.
        if account is None or (account != owner and not can_access(session, account, owner, "conversation", ident)):
            raise HTTPException(404, "no such page")
        row = session.get(StoredEntity, {"user_id": account, "kind": "artifact", "id": page})
        if not row or row.deleted:
            raise HTTPException(404, "no such page")
        return row

    @app.get("/shared/{owner}/conversation/{ident}/app")
    def how(owner: str, ident: str, who=Depends(caller)):
        with Session(engine) as session:
            conversation(session, who, owner, ident)
            return {"data": kept(session, owner, ident)["data"]}

    @app.put("/shared/{owner}/conversation/{ident}/app")
    def choose(owner: str, ident: str, body: dict = Body(...), who=Depends(caller)):
        if who.user_id != owner:
            raise HTTPException(403, "the owner of the conversation chooses")
        if body.get("data") not in ("own", "common"):
            raise HTTPException(400, "data: own or common")
        with lock, Session(engine) as session:
            conversation(session, who, owner, ident)
            keep(session, owner, ident, {**kept(session, owner, ident), "data": body["data"]})
        return {"data": body["data"]}

    @app.get("/shared/{owner}/conversation/{ident}/app/{page}")
    def read(owner: str, ident: str, page: str, known: int = 0, who=Depends(caller)):
        with Session(engine) as session:
            row = page_of(session, owner, ident, conversation(session, who, owner, ident), page)
            now = kept(session, owner, ident)
            out = {"data": now["data"], "version": row.logical_version, "state": now["states"].get(page) if now["data"] == "common" else None}
            if known != row.logical_version:
                data = json.loads(row.data_json)
                # What it shows, no more: earlier versions and where it is published are its author's.
                out["page"] = {k: data.get(k) for k in ("id", "title", "type", "updatedAt")} | {"versions": (data.get("versions") or [])[-1:]}
            return out

    @app.put("/shared/{owner}/conversation/{ident}/app/{page}/state")
    def write(owner: str, ident: str, page: str, body: dict = Body(...), who=Depends(caller)):
        with lock, Session(engine) as session:
            page_of(session, owner, ident, conversation(session, who, owner, ident), page)
            now = kept(session, owner, ident)
            if now["data"] != "common":
                raise HTTPException(409, "each person keeps their own")
            state = merge(body.get("base"), body.get("state"), now["states"].get(page))
            if len(json.dumps(state, ensure_ascii=False)) > MAX_STATE:
                raise HTTPException(413, "too much to keep")
            states = {**{k: v for k, v in now["states"].items() if k != page}, page: state}
            keep(session, owner, ident, {**now, "states": dict(list(states.items())[-MAX_PAGES:])})
        return {"state": state}
