from conftest import headers

ADMIN, ADULT, KID = headers("alice"), headers("bob"), headers("kid", profile="1")


def test_mcp_catalog_admin_only_writes(store):
    item = {"group": "weather", "label": "Weather", "adminOnly": False}
    assert store.put("/mcp-catalog", json={"items": [item]}, headers=ADULT).status_code == 403
    assert store.put("/mcp-catalog", json={"items": [item, {"group": "secret", "adminOnly": True}]}, headers=ADMIN).json()["ok"]
    groups = {i["group"]: i["adminOnly"] for i in store.get("/mcp-catalog", headers=ADULT).json()["items"]}
    assert groups == {"secret": True, "weather": False}


def test_miniapps_visibility_by_profile(store):
    apps = [{"id": "homework", "label": "Homework"},
            {"id": "admin-tools", "label": "Admin", "adminOnly": True},
            {"id": "grown-ups", "label": "Grown-ups", "allowedProfiles": ["user"]},
            {"id": "private", "label": "Private", "allowedUsers": ["bob"]}]
    assert store.put("/miniapps", json={"items": apps}, headers=ADMIN).json()["ok"]

    def ids(h):
        return sorted(i["id"] for i in store.get("/miniapps", headers=h).json()["items"])
    assert ids(ADMIN) == ["admin-tools", "grown-ups", "homework", "private"]
    assert ids(ADULT) == ["grown-ups", "homework", "private"]
    assert ids(headers("carol")) == ["grown-ups", "homework"]
    assert ids(KID) == ["homework"]
    # Hide homework from children, then try to open a locked profile.
    store.put("/miniapps/homework/visibilite", json={"profil": "child", "visible": False}, headers=ADMIN)
    assert ids(KID) == []
    r = store.put("/miniapps/grown-ups/visibilite", json={"profil": "child", "visible": True}, headers=ADMIN)
    assert r.status_code == 400
    managed = store.get("/miniapps?gestion=1", headers=ADMIN).json()["items"]
    assert next(a for a in managed if a["id"] == "grown-ups")["verrous"] == {"child": "not available for this profile"}


def test_crash_report(store):
    assert store.post("/crash-report", content=b"trace", headers=ADULT).json()["ok"]
