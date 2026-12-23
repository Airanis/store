from fastapi import Depends
from fastapi.testclient import TestClient

from airanis_store.app import create_app
from airanis_store.config import Config


def test_extension_adds_routes(tmp_path, monkeypatch):
    (tmp_path / "hello_ext.py").write_text(
        "from fastapi import Depends\n"
        "def setup(app):\n"
        "    @app.get('/hello')\n"
        "    def hello(who=Depends(app.state.caller)):\n"
        "        return {'hello': who.user_id}\n")
    monkeypatch.setenv("AIRANIS_STORE_EXTENSIONS_PATH", str(tmp_path))
    cfg = Config(token="t", database_url=f"sqlite:///{tmp_path}/s.db", attachment_dir=tmp_path)
    with TestClient(create_app(cfg, extensions=["hello_ext"])) as c:
        r = c.get("/hello", headers={"Authorization": "Bearer t", "X-Airanis-User": "alice"})
        assert r.json() == {"hello": "alice"}
        assert c.get("/hello").status_code == 401
