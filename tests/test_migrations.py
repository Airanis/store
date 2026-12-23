from sqlalchemy import create_engine, inspect, text
from sqlmodel import SQLModel

from airanis_store import migrations
from airanis_store.app import create_app
from airanis_store.config import Config


def test_old_miniapp_table_gets_new_columns_once(tmp_path):
    url = f"sqlite:///{tmp_path}/old.db"
    engine = create_engine(url)
    with engine.begin() as c:   # a database from before the access columns
        c.exec_driver_sql("CREATE TABLE miniapp_catalog (app_id VARCHAR PRIMARY KEY, label VARCHAR, icon VARCHAR, "
                          "enabled BOOLEAN, admin_only BOOLEAN, description VARCHAR, config_json VARCHAR, "
                          "updated_at FLOAT)")
    create_app(Config(token="t", database_url=url, attachment_dir=tmp_path), extensions=[])
    cols = {c["name"] for c in inspect(engine).get_columns("miniapp_catalog")}
    assert {"visibilite_json", "allowed_profiles_json", "allowed_users_json"} <= cols
    with engine.begin() as c:
        assert c.execute(text("SELECT count(*) FROM applied_migrations")).scalar() >= 1
    assert migrations.run(engine) == []      # nothing applied twice
