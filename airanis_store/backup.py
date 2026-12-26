"""One person's data as a zip, for the gateway's backup (it adds the memory and encrypts the whole).

    GET /backup     entities.ndjson (kind, id, version, data), attachments/<id> with <id>.json, vault/ and vault-items/
                    (still encrypted under its own code: a backup never opens it). What was shared with the person is not theirs: left out.
    PUT /backup     brings back what is missing or was deleted since; what is there is replaced by a newer copy only.
                    The whole archive is read and checked before anything is written.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Callable

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from sqlmodel import Session, select
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from .config import Config
from .models import StoredEntity

logger = logging.getLogger("airanis.store.backup")

FORMAT = 1
# About a device or a moment, not the person: a restored one would lie.
LEFT_OUT = {"device", "notification", "delivery"}
NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,199}")
MAX_ENTITY = 64 * 1024 * 1024


def install(app: FastAPI, cfg: Config, engine, caller: Callable, attachment_path: Callable, vault_home: Callable) -> None:

    def write(owner: str, target: Path) -> None:
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=5) as z, Session(engine) as session:
            count = 0
            with z.open("entities.ndjson", "w", force_zip64=True) as out:
                rows = session.exec(select(StoredEntity).where(StoredEntity.user_id == owner, StoredEntity.deleted == False)  # noqa: E712
                                    .execution_options(yield_per=200))
                for r in rows:
                    if r.kind not in LEFT_OUT:
                        out.write(json.dumps([r.kind, r.id, r.logical_version, r.data_json], ensure_ascii=False).encode() + b"\n")
                        count += 1
            files = 0
            for folder, prefix in ((attachment_path(owner, "x").parent, "attachments"), (vault_home(owner), "vault"),
                                   (vault_home(owner) / "items", "vault-items")):
                for f in sorted(folder.iterdir()) if folder.is_dir() else []:
                    if f.is_file() and not f.name.endswith(".tmp") and NAME.fullmatch(f.name):
                        # Pictures, videos and what is encrypted do not get smaller.
                        z.write(f, f"{prefix}/{f.name}", zipfile.ZIP_DEFLATED if f.suffix in (".json", ".card") else zipfile.ZIP_STORED)
                        files += 1
            z.writestr("about.json", json.dumps({"format": FORMAT, "at": int(time.time()), "entities": count, "files": files}))

    @app.get("/backup")
    async def backup(who=Depends(caller)):
        fd, name = tempfile.mkstemp(prefix="airanis-backup-", suffix=".zip")
        os.close(fd)
        try:
            await run_in_threadpool(write, who.user_id, Path(name))
        except BaseException:
            os.unlink(name)
            raise
        return FileResponse(name, media_type="application/zip", background=BackgroundTask(os.unlink, name))

    def past(data: str, now: int) -> bool:
        """A reminder whose time is over: it would ring the moment it came back."""
        at = json.loads(data).get("at")
        return isinstance(at, (int, float)) and at < now

    def entities(z: zipfile.ZipFile):
        with z.open("entities.ndjson") as lines:
            while line := lines.readline(MAX_ENTITY + 1):
                if len(line) > MAX_ENTITY:
                    raise ValueError("entity too large")
                kind, ident, version, data = json.loads(line)
                if not (isinstance(kind, str) and isinstance(ident, str) and isinstance(version, int) and isinstance(data, str)) \
                        or not kind or not ident or len(kind) > 80 or len(ident) > 300 or kind in LEFT_OUT:
                    raise ValueError("bad entity")
                if not isinstance(json.loads(data), dict):
                    raise ValueError("bad entity")
                yield kind, ident, version, data

    def check(z: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
        if json.loads(z.read("about.json")).get("format") != FORMAT:
            raise ValueError("made by a later version")
        files = [i for i in z.infolist() if i.filename not in ("about.json", "entities.ndjson")]
        for i in files:
            folder, _, name = i.filename.partition("/")
            if folder not in ("attachments", "vault", "vault-items") or not NAME.fullmatch(name) or i.is_dir():
                raise ValueError("unknown file")
        if sum(i.file_size for i in files) > shutil.disk_usage(cfg.attachment_dir if cfg.attachment_dir.is_dir() else "/").free - 500_000_000:
            raise HTTPException(507, "not enough room on the server")
        if z.testzip() is not None:
            raise ValueError("damaged")
        for _ in entities(z):
            pass
        return files

    def read(owner: str, source: Path) -> dict:
        try:
            with zipfile.ZipFile(source) as z:
                return put_back(owner, z, check(z))
        except (ValueError, KeyError, TypeError, zipfile.BadZipFile, NotImplementedError, RuntimeError) as exc:
            logger.warning("backup refused: %s", exc)
            raise HTTPException(400, "not a backup of this store, or a damaged one") from exc

    def put_back(owner: str, z: zipfile.ZipFile, files: list[zipfile.ZipInfo]) -> dict:
        out = {"restored": 0, "kept": 0, "files": 0, "vault": "none"}
        # The files first: an entity never comes back without the file it speaks of.
        attachments = attachment_path(owner, "x").parent
        home = vault_home(owner)
        names = {i.filename for i in files}
        into = {"attachments": attachments}
        if "vault/key.json" in names:
            theirs = json.loads(z.read("vault/key.json"))
            mine = json.loads((home / "key.json").read_text()) if (home / "key.json").is_file() else None
            if mine is None or mine.get("public") == theirs.get("public"):
                into |= {"vault": home, "vault-items": home / "items"}
                out["vault"] = "restored"
            else:
                out["vault"] = "another"          # a new vault was made since: its key does not open these files
        # A file and what describes it come together, the key of the vault first (its code may have been changed since).
        for i in sorted(files, key=lambda i: i.filename != "vault/key.json"):
            folder, _, name = i.filename.partition("/")
            if folder not in into or (target := into[folder] / name).exists():
                continue
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o777 if folder == "attachments" else 0o700)
            tmp = target.with_name(target.name + ".tmp")
            with z.open(i) as src, open(tmp, "wb") as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
            os.replace(tmp, target)
            out["files"] += not name.endswith(".json")
        now = int(time.time() * 1000)
        with Session(engine) as session:
            for n, (kind, ident, version, data) in enumerate(entities(z)):
                if kind == "reminder" and past(data, now):
                    continue
                row = session.get(StoredEntity, {"user_id": owner, "kind": kind, "id": ident})
                if row and not row.deleted and row.logical_version >= version:
                    out["kept"] += 1
                    continue
                row = row or StoredEntity(user_id=owner, kind=kind, id=ident, data_json="{}")
                # Deleted since: a version later than the deletion, so that every device takes it back.
                row.logical_version = max(version, row.logical_version + 1, now) if row.deleted else version
                row.data_json, row.deleted, row.updated_at = data, False, time.time()
                session.add(row)
                out["restored"] += 1
                if n % 200 == 199:
                    session.flush()
                    session.expunge_all()
            session.commit()                      # all of them, or none
        return out

    @app.put("/backup")
    async def restore(request: Request, who=Depends(caller)):
        fd, name = tempfile.mkstemp(prefix="airanis-restore-", suffix=".zip")
        try:
            with os.fdopen(fd, "wb") as f:
                async for chunk in request.stream():
                    await run_in_threadpool(f.write, chunk)
            return await run_in_threadpool(read, who.user_id, Path(name))
        finally:
            os.unlink(name)
