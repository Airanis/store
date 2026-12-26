"""HTTP API of the store. Every route needs the gateway's bearer token and the user header; the gateway is the only
client. Reads and writes are confined to the caller's own data, what was shared with them, and the shared spaces
they belong to.

    GET/PUT/DELETE /entities/{kind}[/{id}]        the caller's documents (?space=name: a shared space)
    GET/PUT/DELETE /attachments/{id}              files (?space=name as well)
    GET /users, GET /shares/mine, PUT/DELETE /shares/{kind}/{id}/{member}
    GET /shared, GET /shared/{owner}/{kind}/{id}, PUT /shared/{owner}/conversation/{id}
    GET /mentions, POST /mentions/ack
    GET /push/key, POST /push/subscribe, POST /push/unsubscribe
    GET/PUT /mcp-catalog, GET/PUT /miniapps, PUT /miniapps/{id}/visibilite
    GET /spaces                                   shared spaces the caller belongs to
    /messages…                                    messages and files between people (messages.py)
    /vault…                                       the private vault, encrypted (vault.py)
    GET/PUT /backup                               all of the caller's data, as a zip (backup.py)
    POST /crash-report                            a client's crash report, kept in a local file
"""
from __future__ import annotations

import hashlib
import hmac
import importlib
import json
import logging
import mimetypes
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import Response
from sqlmodel import Session, SQLModel, create_engine, select

from .texts import T
from . import config as config_mod
from . import chatapps, migrations, people, push, sharing
from .models import (KnownUser, McpCatalogEntry, MentionEntry, MiniAppCatalogEntry, PushSubscription, ShareEntry,
                     StoredEntity)

NOTIFICATION = "notification"   # documents shown as notifications on the owner's devices

logger = logging.getLogger("airanis.store")
_ID_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.")


@dataclass
class Caller:
    user_id: str
    profile: str
    name: str = ""


def content_disposition(filename: str) -> str:
    """attachment; filename="<ASCII>"; filename*=UTF-8''<encoded>: any name, headers stay Latin-1."""
    from urllib.parse import quote
    plain = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in filename) or "file"
    return f"attachment; filename=\"{plain}\"; filename*=UTF-8''{quote(filename, safe='')}"


def _json(value: str, default):
    try:
        out = json.loads(value) if value else default
    except ValueError:
        return default
    return out if isinstance(out, type(default)) else default


def create_app(cfg: config_mod.Config | None = None, extensions: list[str] | None = None) -> FastAPI:
    cfg = cfg or config_mod.load()
    T.configure(cfg.lang or None, cfg.texts_dirs or None)
    if cfg.database_url.startswith("sqlite:///"):
        Path(cfg.database_url[len("sqlite:///"):]).parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(cfg.database_url, pool_pre_ping=True)
    app = FastAPI(title="Airanis Store")
    app.state.cfg, app.state.engine = cfg, engine
    h = cfg.headers
    known_seen: dict[str, float] = {}
    known_profile: dict[str, str] = {}

    # Extensions add routes and migrations: a module with setup(app), named in AIRANIS_STORE_EXTENSIONS.
    names = extensions if extensions is not None else \
        [n.strip() for n in os.environ.get("AIRANIS_STORE_EXTENSIONS", "").split(",") if n.strip()]
    for path in filter(None, os.environ.get("AIRANIS_STORE_EXTENSIONS_PATH", "").split(os.pathsep)):
        sys.path.insert(0, path)
    modules = [importlib.import_module(name) for name in names]

    SQLModel.metadata.create_all(engine)
    migrations.run(engine)

    # Identity -------------------------------------------------------------------------------------------------

    def caller(request: Request) -> Caller:
        if not cfg.token:
            raise HTTPException(503, "store token not configured")
        auth = request.headers.get("authorization", "")
        user_id = request.headers.get(h.user, "")
        if not hmac.compare_digest(auth.encode(), f"Bearer {cfg.token}".encode()) or not user_id or len(user_id) > 200:
            raise HTTPException(401, "invalid gateway authentication")
        raw = request.headers.get(h.profile, "")
        profile = cfg.admin_profile if cfg.is_admin(user_id) else (cfg.profile_aliases.get(raw, raw) or cfg.default_profile)
        name = unquote(request.headers.get(h.user_name, ""))[:120]
        # Only a request that states the profile (the gateway's) records it; the harness acting for a user does not.
        _remember(user_id, name, profile if raw or cfg.is_admin(user_id) else "")
        return Caller(user_id, profile, name)

    def _remember(user_id: str, name: str, profile: str = "") -> None:
        if any(user_id.startswith(p) for p in cfg.hidden_user_prefixes):
            return
        if time.time() - known_seen.get(user_id, 0) < 3600 and known_profile.get(user_id, profile) == profile:
            return
        known_seen[user_id] = time.time()
        if profile:
            known_profile[user_id] = profile
        with Session(engine) as session:
            row = session.get(KnownUser, user_id) or KnownUser(user_id=user_id)
            row.display_name = name or row.display_name
            row.profile = profile or row.profile
            row.last_seen = time.time()
            session.add(row)
            session.commit()

    def in_space(who: Caller, s) -> bool:
        return "*" in s.members or who.user_id in s.members or who.profile in s.profiles \
            or bool(set(s.groups) & set(cfg.groups_of(who.user_id)))

    def owner_for(who: Caller, space: str, write: bool) -> str:
        """Account the request acts on: the caller's own, or a shared space they belong to."""
        if not space:
            return who.user_id
        s = cfg.spaces.get(space)
        if s is None or not in_space(who, s):
            raise HTTPException(403, "not a member of this space")
        if write and s.read_only:
            raise HTTPException(403, "this space is read-only")
        return f"space:{space}"

    def admin(who: Caller = Depends(caller)) -> Caller:
        if not cfg.is_admin(who.user_id):
            raise HTTPException(403, "administrators only")
        return who

    def version_of(request: Request) -> int:
        try:
            return int(request.headers.get(h.version, "0") or 0)
        except ValueError:
            raise HTTPException(400, "invalid version header")

    def user_name(session: Session, user_id: str) -> str:
        if user_id.startswith("group:") and user_id[6:] in cfg.groups:
            group = cfg.groups[user_id[6:]]
            return group.label or group.name.capitalize()
        row = session.get(KnownUser, user_id)
        return row.display_name if row and row.display_name else user_id.split(":", 1)[-1].capitalize()

    # Entities ---------------------------------------------------------------------------------------------------

    @app.get("/health")
    def health():
        return {"ok": True, "version": os.environ.get("AIRANIS_VERSION", "")}

    @app.get("/entities/{kind}")
    def list_entities(kind: str, metadata_only: bool = False, space: str = "", since: float = 0,
                      records_only: bool = False, who: Caller = Depends(caller)):
        """`since` (the `now` of an earlier answer): only what changed from then on, deletions included, so a
        client syncs hundreds of conversations without downloading them all each time. `records_only` leaves out
        `items`, which repeats every document."""
        owner = owner_for(who, space, write=False)
        now = time.time()
        with Session(engine) as session:
            query = select(StoredEntity).where(StoredEntity.kind == kind, StoredEntity.user_id == owner)
            if since > 0:
                query = query.where(StoredEntity.updated_at >= since)
            rows = session.exec(query).all()
            answer = {"now": now,
                      "records": [{"id": r.id, "data": None if metadata_only or r.deleted else r.data_json,
                                   "version": r.logical_version, "deleted": r.deleted} for r in rows]}
            if not records_only:
                answer["items"] = [] if metadata_only else [r.data_json for r in rows if not r.deleted]
            return answer

    @app.get("/entities/{kind}/{entity_id}")
    def get_entity(kind: str, entity_id: str, space: str = "", known: int = 0, who: Caller = Depends(caller)):
        """`known`: the version the client has; the document is left out when it is still that one."""
        owner = owner_for(who, space, write=False)
        with Session(engine) as session:
            row = session.get(StoredEntity, {"user_id": owner, "kind": kind, "id": entity_id})
            if row is None:
                raise HTTPException(404, "unknown entity")
            if known and known == row.logical_version:
                return {"id": row.id, "version": row.logical_version, "deleted": row.deleted, "unchanged": True}
            return {"id": row.id, "data": None if row.deleted else row.data_json,
                    "version": row.logical_version, "deleted": row.deleted}

    def _write(session: Session, owner: str, kind: str, entity_id: str, body: str, version: int,
               deleted: bool = False) -> dict | None:
        """Upsert unless the stored version is newer. Returns the "stale" answer when the write is refused."""
        existing = session.get(StoredEntity, {"user_id": owner, "kind": kind, "id": entity_id})
        if existing:
            if version and existing.logical_version and version < existing.logical_version:
                return {"ok": True, "stale": True, "version": existing.logical_version}
            if not version and not deleted:
                # Clients without versions send their own updatedAt: never let an older copy win.
                incoming = _json(body, {}).get("updatedAt", 0)
                previous = _json(existing.data_json, {}).get("updatedAt", 0)
                try:
                    if incoming and previous and float(incoming) < float(previous):
                        return {"ok": True, "stale": True}
                except (TypeError, ValueError):
                    pass
            existing.data_json, existing.deleted = ("{}" if deleted else body), deleted
            existing.updated_at = time.time()
            existing.logical_version = version or int(time.time() * 1000)
            session.add(existing)
        else:
            session.add(StoredEntity(user_id=owner, kind=kind, id=entity_id, data_json="{}" if deleted else body,
                                     logical_version=version or int(time.time() * 1000), deleted=deleted))
        return None

    def is_shared(session: Session, owner: str, conversation_id: str, project_id: str) -> bool:
        return session.exec(select(ShareEntry).where(
            ShareEntry.owner_id == owner,
            ((ShareEntry.kind == "conversation") & (ShareEntry.entity_id == conversation_id))
            | ((ShareEntry.kind == "project") & (ShareEntry.entity_id == project_id)))).first() is not None

    def write_shared(session: Session, owner: str, entity_id: str, incoming: dict, base: float, who: Caller) -> dict:
        """Writes a conversation several people write in (sharing.py). The answer holds the `updatedAt` kept, the
        client's next `base`, and the document (`data`) when someone else had written meanwhile."""
        row = session.get(StoredEntity, {"user_id": owner, "kind": "conversation", "id": entity_id},
                          with_for_update=True, populate_existing=True)
        stored = _json(row.data_json, {}) if row and not row.deleted else {}
        if stored and who.user_id != owner:
            for key in sharing.OWNER_FIELDS:
                incoming.pop(key, None)
                if key in stored:
                    incoming[key] = stored[key]
            incoming["title"] = stored.get("title") or incoming.get("title") or ""
        sharing.stamp(stored, incoming, owner, who.user_id, who.name or user_name(session, who.user_id))

        def moment(data: dict) -> float:
            value = data.get("updatedAt")
            return value if isinstance(value, (int, float)) else 0
        merged = bool(stored) and moment(stored) != base
        if merged:
            incoming = sharing.merge(stored, incoming, owner)
        # Later than the stored copy whatever the clock of the client says.
        at = incoming["updatedAt"] = max(moment(incoming), moment(stored) + 1 if stored else 0) or int(time.time() * 1000)
        body = json.dumps(incoming, ensure_ascii=False)
        version = max(int(time.time() * 1000), row.logical_version + 1 if row else 0)
        _write(session, owner, "conversation", entity_id, body, version)
        mentions = record_mentions(session, owner, entity_id, body, who.user_id)
        session.commit()
        push_mentions(mentions)
        return {"ok": True, "updatedAt": at, "version": version, "merged": merged, **({"data": body} if merged else {})}

    @app.put("/entities/{kind}/{entity_id}")
    async def save_entity(kind: str, entity_id: str, request: Request, space: str = "", base: float | None = None,
                          who: Caller = Depends(caller)):
        owner = owner_for(who, space, write=True)
        body = (await request.body()).decode("utf-8")
        with Session(engine) as session:
            if kind == "conversation" and not space and base is not None:
                incoming = _json(body, {})
                if incoming and is_shared(session, owner, entity_id, str(incoming.get("projectId") or "")):
                    return write_shared(session, owner, entity_id, incoming, base, who)
            stale = _write(session, owner, kind, entity_id, body, version_of(request))
            if stale:
                return stale
            mentions = record_mentions(session, owner, entity_id, body, who.user_id) if kind == "conversation" else []
            session.commit()
        push_mentions(mentions)
        push_entity(owner, kind, entity_id, body)
        return {"ok": True}

    @app.delete("/entities/{kind}/{entity_id}")
    def delete_entity(kind: str, entity_id: str, request: Request, space: str = "", who: Caller = Depends(caller)):
        owner = owner_for(who, space, write=True)
        with Session(engine) as session:
            stale = _write(session, owner, kind, entity_id, "{}", version_of(request), deleted=True)
            if stale:
                return stale
            if kind == "conversation" and session.get(StoredEntity, {"user_id": owner, "kind": chatapps.KIND, "id": entity_id}):
                _write(session, owner, chatapps.KIND, entity_id, "{}", 0, deleted=True)     # what was done in its app goes too
            session.commit()
        return {"ok": True}

    @app.get("/spaces")
    def my_spaces(who: Caller = Depends(caller)):
        return {"spaces": [{"name": s.name, "label": s.label or s.name.capitalize(), "readOnly": s.read_only}
                           for s in cfg.spaces.values() if in_space(who, s)]}

    @app.get("/groups")
    def my_groups(who: Caller = Depends(caller)):
        """Groups of the caller (their family…), with members, to share with all of them at once."""
        with Session(engine) as session:
            return {"groups": [{"id": f"group:{g.name}", "name": g.label or g.name.capitalize(),
                                "members": [{"id": m, "name": user_name(session, m)} for m in g.members]}
                               for g in cfg.groups.values() if who.user_id in g.members]}

    # Attachments ------------------------------------------------------------------------------------------------

    def attachment_path(owner: str, attachment_id: str) -> Path:
        if not attachment_id or len(attachment_id) > 180 or set(attachment_id) - _ID_CHARS or attachment_id.startswith("."):
            raise HTTPException(400, "invalid attachment id")
        return cfg.attachment_dir / hashlib.sha256(owner.encode()).hexdigest() / attachment_id

    @app.put("/attachments/{attachment_id}")
    async def put_attachment(attachment_id: str, request: Request, space: str = "", who: Caller = Depends(caller)):
        body = await request.body()
        if len(body) > cfg.max_attachment_bytes:
            raise HTTPException(413, "attachment too large")
        target = attachment_path(owner_for(who, space, write=True), attachment_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_bytes(body)
        tmp.replace(target)
        target.with_name(target.name + ".json").write_text(json.dumps({
            "filename": unquote(request.headers.get(h.filename, "attachment"))[:180],   # percent-encoded UTF-8
            "content_type": request.headers.get("content-type", "application/octet-stream"),
            "sha256": hashlib.sha256(body).hexdigest()}), encoding="utf-8")
        return {"ok": True, "size": len(body)}

    @app.get("/attachments/{attachment_id}")
    def get_attachment(attachment_id: str, space: str = "", who: Caller = Depends(caller)):
        return send_attachment(owner_for(who, space, write=False), attachment_id)

    def send_attachment(owner: str, attachment_id: str) -> Response:
        target = attachment_path(owner, attachment_id)
        if not target.is_file():
            raise HTTPException(404, "no such attachment")
        meta = _json(target.with_name(target.name + ".json").read_text(encoding="utf-8")
                     if target.with_name(target.name + ".json").exists() else "", {})
        filename = str(meta.get("filename", "attachment")).replace('"', "")
        media = meta.get("content_type") or mimetypes.guess_type(filename)[0] or "application/octet-stream"
        return Response(target.read_bytes(), media_type=media,
                        headers={"Content-Disposition": content_disposition(filename)})

    @app.delete("/attachments/{attachment_id}")
    def delete_attachment(attachment_id: str, space: str = "", who: Caller = Depends(caller)):
        target = attachment_path(owner_for(who, space, write=True), attachment_id)
        target.unlink(missing_ok=True)
        target.with_name(target.name + ".json").unlink(missing_ok=True)
        return {"ok": True}

    # Sharing and mentions ---------------------------------------------------------------------------------------

    def shared_with(session: Session, member: str, owner: str, kind: str, entity_id: str) -> bool:
        """Shared with the user directly or with one of their groups."""
        return any(session.get(ShareEntry, {"owner_id": owner, "kind": kind, "entity_id": entity_id, "member_id": p})
                   for p in cfg.principals(member))

    def member_can_access(session: Session, member: str, owner: str, kind: str, entity_id: str) -> bool:
        if shared_with(session, member, owner, kind, entity_id):
            return True
        if kind != "conversation":
            return False
        row = session.get(StoredEntity, {"user_id": owner, "kind": "conversation", "id": entity_id})
        project_id = _json(row.data_json, {}).get("projectId") if row and not row.deleted else None
        return bool(project_id) and shared_with(session, member, owner, "project", project_id)

    def expand(principal: str) -> set[str]:
        if principal.startswith("group:") and principal[6:] in cfg.groups:
            return set(cfg.groups[principal[6:]].members)
        return {principal}

    def members_of(session: Session, owner: str, kind: str, entity_id: str) -> set[str]:
        return {m for r in session.exec(select(ShareEntry).where(
            ShareEntry.owner_id == owner, ShareEntry.kind == kind, ShareEntry.entity_id == entity_id)).all()
            for m in expand(r.member_id)}

    def record_mentions(session: Session, owner: str, conversation_id: str, body: str, author: str) -> list[dict]:
        """Mentions carried by the messages (field `mentions`, set by the client), for people with access only."""
        data = _json(body, {})
        allowed = {owner} | members_of(session, owner, "conversation", conversation_id) \
            | members_of(session, owner, "project", str(data.get("projectId") or ""))
        created = []
        for index, message in enumerate(data.get("messages") or []):
            if not isinstance(message, dict) or message.get("role") != "user":
                continue
            writer = message.get("authorId") or author
            for mentioned in message.get("mentions") or []:
                if not isinstance(mentioned, str) or mentioned == writer or mentioned not in allowed:
                    continue
                key = {"owner_id": owner, "conversation_id": conversation_id, "message_index": index, "user_id": mentioned}
                if session.get(MentionEntry, key):
                    continue
                entry = MentionEntry(**key, author_name=str(message.get("authorName") or "")[:120],
                                     title=str(data.get("title") or "")[:200], excerpt=str(message.get("content") or "")[:300])
                session.add(entry)
                created.append(dict(key, author_name=entry.author_name, excerpt=entry.excerpt))
        return created

    def push_entity(owner: str, kind: str, entity_id: str, body: str) -> None:
        """A "notification" document is shown on the owner's devices (written by the harness: a scheduled task or an
        action finished…); a write of a kind in [push] sync_kinds (reminders) tells the apps to sync it now."""
        if not push.enabled(cfg) or (kind != NOTIFICATION and kind not in cfg.push_sync_kinds):
            return
        if kind == NOTIFICATION:
            data = _json(body, {})
            if not isinstance(data, dict) or data.get("shown") or data.get("deleted"):
                return
            payload = {"type": "notification", "id": entity_id, "title": str(data.get("title") or "")[:120],
                       "body": str(data.get("body") or "")[:300], "tag": f"notification:{entity_id}",
                       "conversationId": str(data.get("conversationId") or ""),
                       "url": f"{cfg.app_url}/#/chat/{data['conversationId']}" if cfg.app_url and data.get("conversationId") else ""}
        else:
            payload = {"type": "sync", "kind": kind, "id": entity_id}
        push.in_background(lambda: push.send(cfg, engine, owner, payload))

    def push_mentions(mentions: list[dict]) -> None:
        if not mentions or not push.enabled(cfg):
            return

        def run():
            for m in mentions:
                url = f"{cfg.app_url}/#/chat/{m['conversation_id']}?message={m['message_index']}" if cfg.app_url else ""
                if url and m["owner_id"] != m["user_id"]:
                    url += f"&sharedOwner={m['owner_id']}"
                payload = {"type": "mention", "title": m.get("author_name") or "Mention", "body": m.get("excerpt", ""),
                           "tag": f"{m['owner_id']}:{m['conversation_id']}:{m['message_index']}", "url": url,
                           "owner": m["owner_id"], "conversationId": m["conversation_id"]}
                if push.send(cfg, engine, m["user_id"], payload):
                    with Session(engine) as session:
                        row = session.get(MentionEntry, {k: m[k] for k in ("owner_id", "conversation_id", "message_index", "user_id")})
                        if row:
                            row.pushed = True
                            session.add(row)
                            session.commit()
        push.in_background(run)

    @app.get("/users")
    def list_users(who: Caller = Depends(caller)):
        with Session(engine) as session:
            ids = set(session.exec(select(StoredEntity.user_id).distinct()).all())
            known = {r.user_id: r for r in session.exec(select(KnownUser)).all()}
            ids |= set(known)
            return {"users": [{"id": uid, "name": user_name(session, uid),
                               "profile": known[uid].profile if uid in known else ""} for uid in sorted(ids)
                              # Cut off: nobody to share with, and the harness, which reads this list, runs nothing for them.
                              if uid != who.user_id and not (uid in known and known[uid].cut) and not any(uid.startswith(p) for p in cfg.hidden_user_prefixes)]}

    @app.get("/shares/mine")
    def my_shares(who: Caller = Depends(caller)):
        with Session(engine) as session:
            rows = session.exec(select(ShareEntry).where(ShareEntry.owner_id == who.user_id)).all()
            return {"shares": [{"kind": r.kind, "id": r.entity_id, "member": r.member_id,
                                "memberName": user_name(session, r.member_id)} for r in rows]}

    @app.put("/shares/{kind}/{entity_id}/{member_id}")
    def add_share(kind: str, entity_id: str, member_id: str, who: Caller = Depends(caller)):
        if kind not in cfg.shareable_kinds or member_id == who.user_id:
            raise HTTPException(400, "invalid share")
        if member_id.startswith("group:") and member_id[6:] not in cfg.groups_of(who.user_id):
            raise HTTPException(400, "you can only share with a group you belong to")
        with Session(engine) as session:
            # The same rules as messages (messages.py): what is shared can be written in, and notifies.
            if not app.state.may_share(session, who.user_id, member_id):
                raise HTTPException(403, f"{user_name(session, member_id)} cannot be shared with")
            owned = session.get(StoredEntity, {"user_id": who.user_id, "kind": kind, "id": entity_id})
            if not owned or owned.deleted:
                raise HTTPException(404, "no such item")
            key = {"owner_id": who.user_id, "kind": kind, "entity_id": entity_id, "member_id": member_id}
            if not session.get(ShareEntry, key):
                session.add(ShareEntry(**key))
                session.commit()
        return {"ok": True}

    @app.delete("/shares/{kind}/{entity_id}/{member_id}")
    def remove_share(kind: str, entity_id: str, member_id: str, who: Caller = Depends(caller)):
        with Session(engine) as session:
            row = session.get(ShareEntry, {"owner_id": who.user_id, "kind": kind, "entity_id": entity_id, "member_id": member_id})
            if row:
                session.delete(row)
                session.commit()
        return {"ok": True}

    @app.get("/shared")
    def shared_with_me(metadata_only: bool = False, kinds: str = "conversation,project", who: Caller = Depends(caller)):
        """`metadata_only`: ids and versions, so a client downloads only what changed (GET /shared/{owner}/…). `kinds`:
        those the client knows; an app older than a kind never receives it."""
        out, seen, wanted = [], set(), set(kinds.split(","))
        with Session(engine) as session:
            for share in session.exec(select(ShareEntry).where(ShareEntry.member_id.in_(cfg.principals(who.user_id)))).all():
                if share.owner_id == who.user_id or share.kind not in wanted:   # shared with a group the owner belongs to
                    continue
                owner_name = user_name(session, share.owner_id)
                row = session.get(StoredEntity, {"user_id": share.owner_id, "kind": share.kind, "id": share.entity_id})
                if not row or row.deleted or (share.owner_id, share.kind, row.id) in seen:
                    continue
                out.append({"kind": share.kind, "id": row.id, "owner": share.owner_id, "ownerName": owner_name,
                            "data": row.data_json, "version": row.logical_version})
                seen.add((share.owner_id, share.kind, row.id))
                if share.kind != "project":
                    continue
                for conv in session.exec(select(StoredEntity).where(
                        StoredEntity.user_id == share.owner_id, StoredEntity.kind == "conversation",
                        StoredEntity.deleted == False)).all():  # noqa: E712
                    if _json(conv.data_json, {}).get("projectId") == share.entity_id \
                            and (share.owner_id, "conversation", conv.id) not in seen:
                        seen.add((share.owner_id, "conversation", conv.id))
                        out.append({"kind": "conversation", "id": conv.id, "owner": share.owner_id,
                                    "ownerName": owner_name, "data": conv.data_json, "version": conv.logical_version,
                                    "viaProject": share.entity_id})
        if metadata_only:
            for item in out:
                del item["data"]
        return {"items": out}

    @app.get("/shared/{owner_id}/conversation/{entity_id}/attachments/{attachment_id}")
    def get_shared_attachment(owner_id: str, entity_id: str, attachment_id: str, who: Caller = Depends(caller)):
        """A file an answer of the conversation shows, for everyone in it, whoever's account holds it."""
        with Session(engine) as session:
            if who.user_id != owner_id and not member_can_access(session, who.user_id, owner_id, "conversation", entity_id):
                raise HTTPException(403, "not shared with you")
            row = session.get(StoredEntity, {"user_id": owner_id, "kind": "conversation", "id": entity_id})
            account = sharing.account_of(_json(row.data_json, {}), attachment_id, owner_id) if row and not row.deleted else None
            # Its author must still be in the conversation.
            if account is None or (account != owner_id
                                   and not member_can_access(session, account, owner_id, "conversation", entity_id)):
                raise HTTPException(404, "no such attachment")
        return send_attachment(account, attachment_id)

    chatapps.install(app, engine, caller, member_can_access)

    @app.get("/shared/{owner_id}/{kind}/{entity_id}/people")
    def people_of(owner_id: str, kind: str, entity_id: str, who: Caller = Depends(caller)):
        """Everyone in a shared conversation or project, its owner first: whom the caller may mention there."""
        with Session(engine) as session:
            if who.user_id != owner_id and not member_can_access(session, who.user_id, owner_id, kind, entity_id):
                raise HTTPException(403, "not shared with you")
            row = session.get(StoredEntity, {"user_id": owner_id, "kind": kind, "id": entity_id})
            if not row or row.deleted:
                raise HTTPException(404, "no such item")
            project_id = _json(row.data_json, {}).get("projectId") if kind == "conversation" else None
            ids = members_of(session, owner_id, kind, entity_id)
            if project_id:
                ids |= members_of(session, owner_id, "project", project_id)
            names = {i: user_name(session, i) for i in ids - {owner_id}}
            return {"people": [{"id": owner_id, "name": user_name(session, owner_id)},
                               *({"id": i, "name": n} for i, n in sorted(names.items(), key=lambda x: x[1].lower()))]}

    @app.get("/shared/{owner_id}/{kind}/{entity_id}")
    def get_shared(owner_id: str, kind: str, entity_id: str, known: int = 0, who: Caller = Depends(caller)):
        with Session(engine) as session:
            if not member_can_access(session, who.user_id, owner_id, kind, entity_id):
                raise HTTPException(403, "not shared with you")
            row = session.get(StoredEntity, {"user_id": owner_id, "kind": kind, "id": entity_id})
            if not row or row.deleted:
                raise HTTPException(404, "no such item")
            if known and known == row.logical_version:
                return {"id": row.id, "version": row.logical_version, "unchanged": True}
            return {"id": row.id, "data": row.data_json, "version": row.logical_version}

    @app.put("/shared/{owner_id}/conversation/{entity_id}")
    async def save_shared_conversation(owner_id: str, entity_id: str, request: Request, base: float | None = None,
                                       who: Caller = Depends(caller)):
        """A member writes in a shared conversation, or creates one in a project shared with them. `base`: see
        write_shared; without it (an older client) what others wrote meanwhile is kept too."""
        try:
            incoming = json.loads((await request.body()).decode("utf-8"))
        except ValueError:
            raise HTTPException(400, "invalid JSON")
        if not isinstance(incoming, dict):
            raise HTTPException(400, "invalid JSON")
        with Session(engine) as session:
            existing = session.get(StoredEntity, {"user_id": owner_id, "kind": "conversation", "id": entity_id})
            if existing and existing.deleted:
                raise HTTPException(404, "no such item")          # erased by its owner: never brought back by a member
            if existing:
                if not member_can_access(session, who.user_id, owner_id, "conversation", entity_id):
                    raise HTTPException(403, "not shared with you")
            else:
                project_id = incoming.get("projectId")
                if not isinstance(project_id, str) or not shared_with(session, who.user_id, owner_id, "project", project_id):
                    raise HTTPException(403, "you can only create conversations in projects shared with you")
            return write_shared(session, owner_id, entity_id, incoming, -1 if base is None else base, who)

    @app.get("/mentions")
    def my_mentions(who: Caller = Depends(caller)):
        with Session(engine) as session:
            rows = session.exec(select(MentionEntry).where(MentionEntry.user_id == who.user_id,
                                                           MentionEntry.acked == False)).all()  # noqa: E712
            return {"mentions": [{"owner": r.owner_id, "conversationId": r.conversation_id,
                                  "messageIndex": r.message_index, "authorName": r.author_name, "title": r.title,
                                  "excerpt": r.excerpt, "createdAt": r.created_at,
                                  "ownerName": user_name(session, r.owner_id), "pushed": r.pushed} for r in rows]}

    @app.post("/mentions/ack")
    async def ack_mentions(request: Request, who: Caller = Depends(caller)):
        payload = _json((await request.body()).decode("utf-8"), {})
        with Session(engine) as session:
            for item in payload.get("items") or []:
                try:
                    index = int(item.get("messageIndex", -1))
                except (TypeError, ValueError, AttributeError):
                    continue
                row = session.get(MentionEntry, {"owner_id": item.get("owner"), "conversation_id": item.get("conversationId"),
                                                 "message_index": index, "user_id": who.user_id})
                if row:
                    row.acked = True
                    session.add(row)
            session.commit()
        return {"ok": True}

    # Push -------------------------------------------------------------------------------------------------------

    @app.get("/push/key")
    def push_key(who: Caller = Depends(caller)):
        return {"publicKey": cfg.vapid_public_key if push.web_push(cfg) else "", "fcm": push.firebase(cfg) is not None,
                "apns": push.apple(cfg) is not None}

    @app.post("/push/subscribe")
    async def push_subscribe(request: Request, who: Caller = Depends(caller)):
        sub = _json((await request.body()).decode("utf-8"), {})
        if sub.get("fcm"):                                        # an app built with Firebase: its token
            token = str(sub["fcm"])
            if len(token) > 4096 or not re.fullmatch(r"[\w:\-.]+", token):
                raise HTTPException(400, "invalid subscription")
            sub = {"endpoint": push.fcm.PREFIX + token, "keys": {"p256dh": "-", "auth": "-"}}
        elif sub.get("apns"):                                     # the iOS app: Apple's token, and the keys that seal
            if not push.apns.valid(sub):
                raise HTTPException(400, "invalid subscription")
            sub["endpoint"] = push.apns.endpoint(sub)
        endpoint, keys = str(sub.get("endpoint") or ""), sub.get("keys") or {}
        if not (endpoint.startswith((push.fcm.PREFIX, push.apns.PREFIX)) or push.endpoint_ok(cfg, endpoint)) or not keys.get("p256dh") or not keys.get("auth"):
            raise HTTPException(400, "invalid subscription")
        with Session(engine) as session:
            row = session.get(PushSubscription, endpoint) or PushSubscription(endpoint=endpoint, user_id=who.user_id,
                                                                               p256dh="", auth="")
            row.user_id, row.p256dh, row.auth = who.user_id, str(keys["p256dh"]), str(keys["auth"])
            session.add(row)
            session.commit()
        return {"ok": True}

    @app.post("/push/unsubscribe")
    async def push_unsubscribe(request: Request, who: Caller = Depends(caller)):
        endpoint = str(_json((await request.body()).decode("utf-8"), {}).get("endpoint") or "")
        with Session(engine) as session:
            row = session.get(PushSubscription, endpoint)
            if row and row.user_id == who.user_id:
                session.delete(row)
                session.commit()
        return {"ok": True}

    # Catalogs ---------------------------------------------------------------------------------------------------

    @app.get("/mcp-catalog")
    def get_mcp_catalog(who: Caller = Depends(caller)):
        with Session(engine) as session:
            rows = session.exec(select(McpCatalogEntry).order_by(McpCatalogEntry.group)).all()
            return {"items": [{"group": r.group, "label": r.label, "adminOnly": r.admin_only, "enabled": r.enabled,
                               "description": r.description, "icon": r.icon,
                               "settings": _json(r.settings_json, []), "actions": _json(r.actions_json, [])}
                              for r in rows]}   # all rows: clients and the harness enforce adminOnly

    @app.put("/mcp-catalog")
    async def put_mcp_catalog(request: Request, who: Caller = Depends(admin)):
        items = _json((await request.body()).decode("utf-8"), {}).get("items") or []
        with Session(engine) as session:
            for item in items:
                group = str(item.get("group", "")).strip() if isinstance(item, dict) else ""
                if not group:
                    continue
                row = session.get(McpCatalogEntry, group) or McpCatalogEntry(group=group)
                row.label = str(item.get("label", group))[:200]
                row.admin_only = bool(item.get("adminOnly", False))
                row.enabled = bool(item.get("enabled", True))
                row.description = str(item.get("description", ""))[:2000]
                row.icon = str(item.get("icon", ""))[:100]
                row.settings_json = json.dumps(item.get("settings") if isinstance(item.get("settings"), list) else [],
                                               ensure_ascii=False)
                row.actions_json = json.dumps(item.get("actions") if isinstance(item.get("actions"), list) else [],
                                              ensure_ascii=False)
                row.updated_at = time.time()
                session.add(row)
            session.commit()
        return {"ok": True}

    def app_locks(row: MiniAppCatalogEntry) -> dict[str, str]:
        """Profiles that can never see the mini-app, with the reason."""
        allowed = set(_json(row.allowed_profiles_json, []))
        locks = {}
        for p in cfg.profiles:
            if p == cfg.admin_profile:
                continue
            if row.admin_only:
                locks[p] = "administrators only"
            elif allowed and p not in allowed:
                locks[p] = "not available for this profile"
        return locks

    def app_visibility(row: MiniAppCatalogEntry) -> dict[str, bool]:
        saved = _json(row.visibilite_json, {})
        allowed = set(_json(row.allowed_profiles_json, []))
        vis = {p: bool(saved.get(p, p == cfg.admin_profile or (not row.admin_only and (not allowed or p in allowed))))
               for p in cfg.profiles}
        for p in app_locks(row):
            vis[p] = False
        return vis

    def app_json(r: MiniAppCatalogEntry, manage: bool = False) -> dict:
        item = {"id": r.app_id, "label": r.label, "icon": r.icon, "enabled": r.enabled, "adminOnly": r.admin_only,
                "description": r.description, "config": _json(r.config_json, {})}
        if manage:
            item.update(visibilite=app_visibility(r), verrous=app_locks(r),
                        allowedProfiles=_json(r.allowed_profiles_json, []), allowedUsers=_json(r.allowed_users_json, []))
        return item

    @app.get("/miniapps")
    def get_miniapps(gestion: bool = False, who: Caller = Depends(caller)):
        """Mini-apps visible to the caller; gestion=1 (administrators): all of them, with their visibility."""
        with Session(engine) as session:
            rows = session.exec(select(MiniAppCatalogEntry).order_by(MiniAppCatalogEntry.app_id)).all()
        if gestion and cfg.is_admin(who.user_id):
            return {"items": [app_json(r, manage=True) for r in rows]}
        visible = []
        for r in rows:
            users = _json(r.allowed_users_json, [])
            if r.enabled and app_visibility(r).get(who.profile, False) \
                    and (not users or cfg.principals(who.user_id) & set(users) or cfg.is_admin(who.user_id)):
                visible.append(app_json(r))
        return {"items": visible}

    @app.put("/miniapps/{app_id}/visibilite")
    async def put_miniapp_visibility(app_id: str, request: Request, who: Caller = Depends(admin)):
        """{"profil": "<profile>", "visible": bool}; a locked profile is refused."""
        payload = _json((await request.body()).decode("utf-8"), {})
        profile = str(payload.get("profil", ""))
        if profile not in cfg.profiles:
            raise HTTPException(400, "unknown profile")
        with Session(engine) as session:
            row = session.get(MiniAppCatalogEntry, app_id)
            if row is None:
                raise HTTPException(404, "unknown mini-app")
            visible = bool(payload.get("visible"))
            if visible and profile in app_locks(row):
                raise HTTPException(400, app_locks(row)[profile])
            vis = app_visibility(row)
            vis[profile] = visible
            row.visibilite_json, row.updated_at = json.dumps(vis), time.time()
            session.add(row)
            session.commit()
            session.refresh(row)
            return {"ok": True, "item": app_json(row, manage=True)}

    @app.put("/miniapps")
    async def put_miniapps(request: Request, who: Caller = Depends(admin)):
        items = _json((await request.body()).decode("utf-8"), {}).get("items") or []
        with Session(engine) as session:
            for item in items:
                app_id = str(item.get("id", "")).strip() if isinstance(item, dict) else ""
                if not app_id:
                    continue
                row = session.get(MiniAppCatalogEntry, app_id) or MiniAppCatalogEntry(app_id=app_id)
                row.label = str(item.get("label", app_id))[:200]
                row.icon = str(item.get("icon", ""))[:100]
                row.enabled = bool(item.get("enabled", True))
                row.admin_only = bool(item.get("adminOnly", False))
                row.description = str(item.get("description", ""))[:2000]
                row.config_json = json.dumps(item.get("config") if isinstance(item.get("config"), dict) else {},
                                             ensure_ascii=False)
                for key, column in (("allowedProfiles", "allowed_profiles_json"), ("allowedUsers", "allowed_users_json")):
                    if isinstance(item.get(key), list):
                        setattr(row, column, json.dumps([str(v) for v in item[key]]))
                row.updated_at = time.time()
                session.add(row)
            session.commit()
        return {"ok": True}

    # Crash reports ----------------------------------------------------------------------------------------------

    @app.post("/crash-report")
    async def crash_report(request: Request, who: Caller = Depends(caller)):
        body = (await request.body())[:2 * 1024 * 1024]
        cfg.crash_dir.mkdir(parents=True, exist_ok=True)
        safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in who.user_id)[:80]
        name = f"{safe}-{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000}.txt"
        (cfg.crash_dir / name).write_bytes(body)
        return {"ok": True, "name": name}

    app.state.caller, app.state.owner_for, app.state.attachment_path = caller, owner_for, attachment_path
    if cfg.email.enabled:
        from . import mail
        mail.install(app, cfg, engine, caller, attachment_path)
    from . import backup, messages, vault
    messages.install(app, cfg, engine, caller, attachment_path, user_name, _write)
    vault_home = vault.install(app, cfg, caller)
    backup.install(app, cfg, engine, caller, attachment_path, vault_home)
    people.install(app, cfg, engine, caller, user_name)
    for module in modules:
        module.setup(app)
    if modules:
        migrations.run(engine)   # migrations registered by extensions
    return app
