"""Messages between the people of the store: a text and files, from one account to others (or to a group).

Each message is a document of kind "message" in the recipient's account, and a copy in the sender's (outgoing): the
apps list them like any other kind and mark them read by saving them. Files go with them: the sender uploads them to
their own attachments first, the store copies them to each recipient's.

    {id, from, fromName, to: [ids], text, files: [{id, name, type, size}], at (ms), read, outgoing}

Who may write to whom:
- each person chooses who may write to them (receive): "everyone", "groups" (people of their groups) or "nobody";
  children default to "groups";
- an administrator may forbid a person to send, and lock their choice (a child's, for instance).

    GET  /messages/contacts                  people and groups the caller may write to
    POST /messages                           {to: [user or "group:<name>"], text, files: [attachment ids]}
    GET  /messages/settings, PUT ... {receive}
    GET  /messages/admin, PUT /messages/admin/{user} {receive?, send?, locked?}   (administrators)
"""
from __future__ import annotations

import json
import shutil
import time
import uuid
from typing import Callable

from fastapi import Depends, FastAPI, HTTPException, Request
from sqlmodel import Session, select

from . import push
from .config import Config
from .models import KnownUser, StoredEntity

KIND = "message"
RULES_OWNER = "service:messages"
RECEIVE = ("everyone", "groups", "nobody")


def install(app: FastAPI, cfg: Config, engine, caller: Callable, attachment_path: Callable, user_name: Callable,
            write: Callable) -> None:

    def is_admin(who) -> bool:
        return cfg.is_admin(who.user_id) or who.profile == cfg.admin_profile

    def profile_of(session: Session, user_id: str) -> str:
        row = session.get(KnownUser, user_id)
        return (row.profile if row else "") or cfg.default_profile

    def rules(session: Session, user_id: str) -> dict:
        row = session.get(StoredEntity, {"user_id": RULES_OWNER, "kind": "rules", "id": user_id})
        data = json.loads(row.data_json) if row and not row.deleted and row.data_json else {}
        own = session.get(StoredEntity, {"user_id": user_id, "kind": "preference", "id": "messages"})
        mine = json.loads(own.data_json) if own and not own.deleted and own.data_json else {}
        default = "groups" if profile_of(session, user_id) == "child" else "everyone"
        receive = data.get("receive") if data.get("locked") else mine.get("receive") or data.get("receive") or default
        return {"receive": receive if receive in RECEIVE else default, "send": data.get("send", True) is not False,
                "locked": bool(data.get("locked"))}

    def share_group(a: str, b: str) -> bool:
        return bool(set(cfg.groups_of(a)) & set(cfg.groups_of(b)))

    def may_write(session: Session, sender: str, recipient: str) -> bool:
        if sender == recipient:
            return False
        r = rules(session, recipient)["receive"]
        return r == "everyone" or (r == "groups" and share_group(sender, recipient))

    def may_share(session: Session, owner: str, member: str) -> bool:
        """Whether [owner] may share with [member] (a person or "group:<name>", checked by the caller)."""
        return rules(session, owner)["send"] and (member.startswith("group:") or may_write(session, owner, member))

    app.state.may_share = may_share

    def people(session: Session) -> list[str]:
        ids = {r.user_id for r in session.exec(select(KnownUser)).all()}
        return sorted(i for i in ids if not any(i.startswith(p) for p in cfg.hidden_user_prefixes))

    @app.get("/messages/contacts")
    def contacts(who=Depends(caller)):
        with Session(engine) as session:
            if not rules(session, who.user_id)["send"]:
                return {"contacts": [], "groups": [], "can_send": False}
            out = [{"id": u, "name": user_name(session, u)} for u in people(session) if may_write(session, who.user_id, u)]
            groups = [{"id": f"group:{g.name}", "name": g.label or g.name.capitalize(),
                       "members": [m for m in g.members if may_write(session, who.user_id, m)]}
                      for g in cfg.groups.values() if who.user_id in g.members]
            return {"contacts": out, "groups": [g for g in groups if g["members"]], "can_send": True}

    @app.post("/messages")
    async def send(request: Request, who=Depends(caller)):
        try:
            body = json.loads(await request.body() or b"{}")
        except ValueError:
            raise HTTPException(400, "invalid JSON")
        text = str(body.get("text") or "").strip()[:20000]
        files = [str(f) for f in body.get("files") or []][:20]
        if not text and not files:
            raise HTTPException(400, "empty message")
        with Session(engine) as session:
            if not rules(session, who.user_id)["send"]:
                raise HTTPException(403, "this account may not send messages")
            recipients: list[str] = []
            for target in [str(t) for t in body.get("to") or []][:50]:
                if target.startswith("group:") and target[6:] in cfg.groups:
                    group = cfg.groups[target[6:]]
                    if who.user_id not in group.members:
                        raise HTTPException(403, f"not a member of {target}")
                    recipients += [m for m in group.members if m != who.user_id and may_write(session, who.user_id, m)]
                elif may_write(session, who.user_id, target):
                    recipients.append(target)
                else:
                    raise HTTPException(403, f"{user_name(session, target)} does not receive your messages")
            recipients = list(dict.fromkeys(recipients))
            if not recipients:
                raise HTTPException(400, "nobody to send to")
            sent_files = []
            for fid in files:
                src = attachment_path(who.user_id, fid)
                meta_path = src.with_name(src.name + ".json")
                if not src.is_file():
                    raise HTTPException(404, f"no such attachment: {fid}")
                meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
                sent_files.append({"id": fid, "name": meta.get("filename", fid), "type": meta.get("content_type", ""),
                                   "size": src.stat().st_size})
            now = int(time.time() * 1000)
            mid = uuid.uuid4().hex[:16]
            name = who.name or user_name(session, who.user_id)
            base = {"id": mid, "from": who.user_id, "fromName": name, "to": recipients,
                    "toNames": [user_name(session, r) for r in recipients], "text": text, "files": sent_files,
                    "at": now, "updatedAt": now}
            for r in recipients:
                for f in sent_files:
                    src = attachment_path(who.user_id, f["id"])
                    dst = attachment_path(r, f["id"])
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(src, dst)
                    if src.with_name(src.name + ".json").exists():
                        shutil.copyfile(src.with_name(src.name + ".json"), dst.with_name(dst.name + ".json"))
                write(session, r, KIND, mid, json.dumps({**base, "read": False, "outgoing": False}, ensure_ascii=False), 0)
            write(session, who.user_id, KIND, mid, json.dumps({**base, "read": True, "outgoing": True}, ensure_ascii=False), 0)
            session.commit()
        if push.enabled(cfg):
            payload = {"type": "message", "id": mid, "title": name, "body": text[:140] or ", ".join(f["name"] for f in sent_files),
                       "tag": f"message:{mid}", "url": f"{cfg.app_url}/#/messages" if cfg.app_url else ""}
            push.in_background(lambda: [push.send(cfg, engine, r, payload) for r in recipients])
        return {"ok": True, "id": mid, "recipients": len(recipients)}

    @app.get("/messages/settings")
    def get_settings(who=Depends(caller)):
        with Session(engine) as session:
            return rules(session, who.user_id)

    @app.put("/messages/settings")
    async def put_settings(request: Request, who=Depends(caller)):
        body = json.loads(await request.body() or b"{}")
        receive = body.get("receive")
        if receive not in RECEIVE:
            raise HTTPException(400, "receive: everyone, groups or nobody")
        with Session(engine) as session:
            if rules(session, who.user_id)["locked"]:
                raise HTTPException(403, "an administrator chose this setting")
            write(session, who.user_id, "preference", "messages",
                  json.dumps({"id": "messages", "receive": receive, "updatedAt": int(time.time() * 1000)}), 0)
            session.commit()
            return rules(session, who.user_id)

    @app.get("/messages/admin")
    def admin_list(who=Depends(caller)):
        if not is_admin(who):
            raise HTTPException(403, "administrators only")
        with Session(engine) as session:
            return {"users": [{"id": u, "name": user_name(session, u), "profile": profile_of(session, u),
                               **rules(session, u)} for u in people(session)]}

    @app.put("/messages/admin/{user_id}")
    async def admin_set(user_id: str, request: Request, who=Depends(caller)):
        if not is_admin(who):
            raise HTTPException(403, "administrators only")
        body = json.loads(await request.body() or b"{}")
        with Session(engine) as session:
            row = session.get(StoredEntity, {"user_id": RULES_OWNER, "kind": "rules", "id": user_id})
            data = json.loads(row.data_json) if row and not row.deleted and row.data_json else {}
            if body.get("receive") in RECEIVE:
                data["receive"] = body["receive"]
            if "send" in body:
                data["send"] = bool(body["send"])
            if "locked" in body:
                data["locked"] = bool(body["locked"])
            data["updatedAt"] = int(time.time() * 1000)
            write(session, RULES_OWNER, "rules", user_id, json.dumps(data), 0)
            session.commit()
            return {"id": user_id, **rules(session, user_id)}
