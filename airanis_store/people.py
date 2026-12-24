"""People and groups, for administrators: who uses this store, on which devices, and the groups they share with.

The groups of store.toml are where one starts; those made or changed here are kept in the database and win over the
file's. Both live in cfg.groups, which sharing, spaces, messages and mini-apps read, so a change counts at once. A
profile (admin, user, child) comes from the sign-in, through the gateway: shown here, never changed here.

    GET    /admin/people                          {people: [{id, name, profile, lastSeen, devices: [{id, name, seenAt}],
                                                   groups: [name], cut}], groups: [{name, label, members, fromFile}]}
    POST   /admin/groups {label, members?}        a new group
    PUT    /admin/groups/{name} {label}           another label (the name, which shares use, stays)
    PUT    /admin/people/{user}/access {cut}      cuts someone off, or gives their access back (called by the gateway, which
                                                  refuses them: gateway access.py): no scheduled task, mail or notification
    DELETE /admin/groups/{name}                   and what was shared with it is no longer; not a group of the file
    PUT, DELETE /admin/groups/{name}/members/{user}
"""
from __future__ import annotations

import json
import re
import threading
import time
import unicodedata
from typing import Callable

from fastapi import Body, Depends, FastAPI, HTTPException
from sqlmodel import Session, select

from .config import Config, Group
from .models import GroupEntry, KnownUser, ShareEntry, StoredEntity

MAX_GROUPS = 100


def install(app: FastAPI, cfg: Config, engine, caller: Callable, user_name: Callable) -> None:
    from_file = set(cfg.groups)
    lock = threading.Lock()

    with Session(engine) as session:
        for row in session.exec(select(GroupEntry)).all():
            cfg.groups[row.name] = Group(row.name, row.label, json.loads(row.members_json))

    def admin(who=Depends(caller)):
        if not cfg.is_admin(who.user_id) and who.profile != cfg.admin_profile:
            raise HTTPException(403, "administrators only")
        return who

    def group_of(name: str) -> Group:
        if name not in cfg.groups:
            raise HTTPException(404, "no such group")
        return cfg.groups[name]

    def keep(session: Session, group: Group) -> None:
        row = session.get(GroupEntry, group.name) or GroupEntry(name=group.name)
        row.label, row.members_json, row.updated_at = group.label, json.dumps(group.members), time.time()
        session.add(row)
        session.commit()
        cfg.groups = {**cfg.groups, group.name: group}      # replaced, never changed in place: others are reading it

    def ids(session: Session) -> set[str]:
        found = set(session.exec(select(StoredEntity.user_id).distinct()).all())
        found |= set(session.exec(select(KnownUser.user_id)).all())
        found |= {m for g in cfg.groups.values() for m in g.members}
        return {u for u in found if not any(u.startswith(p) for p in cfg.hidden_user_prefixes)}

    def label_of(body: dict) -> str:
        label = " ".join(str(body.get("label") or "").split())[:60]
        if not label:
            raise HTTPException(400, "a group needs a name")
        return label

    def shown(g: Group) -> dict:
        return {"name": g.name, "label": g.label or g.name.capitalize(), "members": g.members, "fromFile": g.name in from_file}

    @app.get("/admin/people")
    def people(who=Depends(admin)):
        with Session(engine) as session:
            devices: dict[str, list[dict]] = {}
            for row in session.exec(select(StoredEntity).where(StoredEntity.kind == "device", StoredEntity.deleted == False)).all():  # noqa: E712
                try:
                    d = json.loads(row.data_json)
                    devices.setdefault(row.user_id, []).append(
                        {"id": row.id, "name": str(d.get("name") or "")[:60], "seenAt": int(d.get("seenAt") or 0)})
                except (ValueError, TypeError, AttributeError):
                    continue
            known = {r.user_id: r for r in session.exec(select(KnownUser)).all()}
            out = [{"id": u, "name": user_name(session, u),
                    "profile": cfg.admin_profile if cfg.is_admin(u) else known[u].profile if u in known else "",
                    "lastSeen": int(known[u].last_seen * 1000) if u in known else 0,
                    "devices": sorted(devices.get(u, []), key=lambda d: -d["seenAt"]), "groups": cfg.groups_of(u),
                    "cut": u in known and known[u].cut}
                   for u in ids(session)]
        return {"people": sorted(out, key=lambda p: p["name"].lower()), "groups": [shown(g) for g in cfg.groups.values()]}

    @app.put("/admin/people/{user_id:path}/access")
    def access(user_id: str, body: dict = Body(...), who=Depends(admin)):
        if not isinstance(body.get("cut"), bool) or user_id == who.user_id or not user_id or len(user_id) > 200:
            raise HTTPException(400, "cut: true or false, and never oneself")
        with lock, Session(engine) as session:
            row = session.get(KnownUser, user_id) or KnownUser(user_id=user_id, last_seen=0)
            row.cut = body["cut"]
            session.add(row)
            session.commit()
        return {"ok": True}

    @app.post("/admin/groups")
    def make(body: dict = Body(...), who=Depends(admin)):
        label = label_of(body)
        members = body.get("members") or []
        with lock, Session(engine) as session:
            if len(cfg.groups) >= MAX_GROUPS:
                raise HTTPException(400, "too many groups")
            if any((g.label or g.name).lower() == label.lower() for g in cfg.groups.values()):
                raise HTTPException(409, "a group already has this name")
            if not isinstance(members, list) or not {str(m) for m in members} <= ids(session):
                raise HTTPException(400, "unknown person")
            plain = unicodedata.normalize("NFKD", label).encode("ascii", "ignore").decode().lower()
            base = re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:40] or "group"
            name, n = base, 2
            while name in cfg.groups:
                name, n = f"{base}-{n}", n + 1
            group = Group(name, label, list(dict.fromkeys(str(m) for m in members)))
            keep(session, group)
        return shown(group)

    @app.put("/admin/groups/{name}")
    def rename(name: str, body: dict = Body(...), who=Depends(admin)):
        label = label_of(body)
        with lock, Session(engine) as session:
            g = group_of(name)
            if any(o.name != name and (o.label or o.name).lower() == label.lower() for o in cfg.groups.values()):
                raise HTTPException(409, "a group already has this name")
            keep(session, Group(name, label, g.members))
        return shown(cfg.groups[name])

    @app.delete("/admin/groups/{name}")
    def delete(name: str, who=Depends(admin)):
        with lock, Session(engine) as session:
            group_of(name)
            if name in from_file:
                raise HTTPException(409, "this group is in the server's configuration file: remove it there")
            for share in session.exec(select(ShareEntry).where(ShareEntry.member_id == f"group:{name}")).all():
                session.delete(share)               # a later group of the same name must not inherit them
            row = session.get(GroupEntry, name)
            if row:
                session.delete(row)
            session.commit()
            cfg.groups = {k: g for k, g in cfg.groups.items() if k != name}
        return {"ok": True}

    @app.put("/admin/groups/{name}/members/{user_id}")
    def add(name: str, user_id: str, who=Depends(admin)):
        with lock, Session(engine) as session:
            g = group_of(name)
            if user_id not in ids(session):
                raise HTTPException(404, "unknown person")
            if user_id not in g.members:
                keep(session, Group(name, g.label, [*g.members, user_id]))
        return shown(cfg.groups[name])

    @app.delete("/admin/groups/{name}/members/{user_id}")
    def remove(name: str, user_id: str, who=Depends(admin)):
        with lock, Session(engine) as session:
            g = group_of(name)
            if user_id in g.members:
                keep(session, Group(name, g.label, [m for m in g.members if m != user_id]))
        return shown(cfg.groups[name])
