#!/usr/bin/env python3
"""A test stand for the apps: the real store behind a stand-in for the gateway and for the harness.

  tools/stand.py [--port 18931] [--web ../web]

People are whoever the (unsigned) token says: never put it on a network, it listens on this machine only. The
assistant answers "Answer 1.", "Answer 2."… after a moment. Everything is in a temporary folder, removed at the end.
  /api/store/…        the store, as each person       /auth/me        who the caller is
  /api/harness/chat   the assistant                   /stand/asked    what it was asked, to check what an app sends
  /                   Airanis Web, with --web (the test puts the person's token in the "stand-session" cookie)
Used by the end-to-end tests of the web and Android apps. Needs the store's requirements.txt.
"""
import argparse, asyncio, base64, json, os, sys, tempfile, urllib.parse
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import uvicorn                                                   # noqa: E402
from fastapi import FastAPI, HTTPException, Request              # noqa: E402
from fastapi.responses import JSONResponse, StreamingResponse                  # noqa: E402
from fastapi.staticfiles import StaticFiles                      # noqa: E402
from airanis_store.app import create_app                         # noqa: E402
from airanis_store.config import Config, Group                   # noqa: E402

TOKEN = "stand"


def person(headers) -> dict | None:
    cookies = dict(c.strip().partition("=")[::2] for c in (headers.get("cookie") or "").split(";"))
    parts = (headers.get("authorization") or cookies.get("stand-session") or "").removeprefix("Bearer ").split(".")
    try:
        return json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except (IndexError, ValueError):
        return None


class AsPerson:
    """What the gateway does for the store: the person's token becomes the service's, with who they are."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            who = person(Request(scope).headers)
            headers = [(k, v) for k, v in scope["headers"] if k != b"authorization" and not k.startswith(b"x-airanis-user")]
            if who:
                headers += [(b"authorization", f"Bearer {TOKEN}".encode()), (b"x-airanis-user", who["sub"].encode()),
                            (b"x-airanis-user-name", urllib.parse.quote(who["name"]).encode())]
            scope = {**scope, "headers": headers}
        await self.app(scope, receive, send)


def build(folder: Path, web: str, lang: str) -> FastAPI:
    app, asked = FastAPI(), []

    @app.get("/auth/me")
    def me(request: Request):
        who = person(request.headers)
        if not who:
            raise HTTPException(401, "sign in")
        return {"id": who["sub"], "name": who["name"], "profile": "user"}

    @app.get("/auth/session")
    def session(request: Request):
        """As the gateway answers Airanis Web."""
        who = person(request.headers)
        return {"signed_in": True, "user": {"username": who["sub"], "name": who["name"], "groups": who.get("groups", []),
                                            "profile": "admin" if "admins" in who.get("groups", []) else "user"}} if who else {"signed_in": False}

    @app.post("/api/harness/chat")
    async def chat(request: Request):
        asked.append(await request.json())
        n = len(asked)

        async def answer():
            await asyncio.sleep(1.5)
            yield json.dumps({"message": {"content": f"Answer {n}."}}) + "\n"
            yield json.dumps({"done": True}) + "\n"
        return StreamingResponse(answer(), media_type="application/x-ndjson")

    cut = {}                             # the gateway's /admin/access: who is refused, said to the store as it does

    @app.get("/admin/access")
    def access():
        return {"editable": True, "cut": [{"id": u, "at": 0, "by": "olga"} for u in cut]}

    @app.put("/admin/access/{user}")
    async def set_access(user: str, request: Request):
        on = (await request.json())["cut"]
        cut.update({user: 1}) if on else cut.pop(user, None)
        return {**access(), "background": True}

    @app.middleware("http")
    async def refused(request: Request, call_next):
        who = person(request.headers) if request.url.path.startswith(("/api/", "/auth/", "/admin/")) else None      # not the page
        return JSONResponse({"detail": "An administrator has cut the access of this account."}, 403) if who and who["sub"] in cut else await call_next(request)

    @app.get("/stand/asked")
    def what_was_asked():
        return {"asked": asked}

    @app.api_route("/api/harness/{path:path}", methods=["GET", "POST"])
    def nothing(path: str):
        return {}

    team = Group("team", label="L'équipe" if lang == "fr" else "The Team", members=["noemie", "bastien", "capucine"])
    app.mount("/api/store", AsPerson(create_app(Config(token=TOKEN, database_url=f"sqlite:///{folder}/store.db",
                                                       attachment_dir=folder / "files", admins=["olga"], groups={"team": team}), extensions=[])))
    if web:
        @app.get("/config.json")
        def config():
            example = json.loads((Path(web) / "config.example.json").read_text())
            return {**example, "gateway": "", "lang": lang}
        app.mount("/", StaticFiles(directory=web, html=True))
    return app


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--port", type=int, default=18931)
    a.add_argument("--web", default="")
    a.add_argument("--lang", default="en")
    o = a.parse_args()
    with tempfile.TemporaryDirectory(prefix="airanis-stand-") as tmp:
        os.chdir(tmp)
        uvicorn.run(build(Path(tmp), os.path.join(os.environ.get("PWD", ""), o.web) if o.web else "", o.lang), host="127.0.0.1", port=o.port, log_level="warning")
