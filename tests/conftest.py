import os
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from airanis_store.app import create_app  # noqa: E402
from airanis_store.config import Config, Space  # noqa: E402

TOKEN = "gw-token"


def headers(user, profile="", name=""):
    h = {"Authorization": f"Bearer {TOKEN}", "X-Airanis-User": user}
    if profile:
        h["X-Airanis-Profile"] = profile
    if name:
        h["X-Airanis-User-Name"] = name
    return h


@pytest.fixture
def store(tmp_path):
    cfg = Config(token=TOKEN, database_url=f"sqlite:///{tmp_path}/store.db", attachment_dir=tmp_path / "att",
                 crash_dir=tmp_path / "crash", admins=["alice"], profile_aliases={"1": "child"},
                 spaces={"groceries": Space("groceries", members=["alice", "bob"], profiles=["child"]),
                         "notices": Space("notices", members=["*"], read_only=True)})
    with TestClient(create_app(cfg, extensions=[])) as client:
        yield client
