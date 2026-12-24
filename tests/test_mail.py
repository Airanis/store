import json
import time
from contextlib import contextmanager
from email.message import EmailMessage

import pytest
from fastapi.testclient import TestClient

from airanis_store import mail, mail_connector
from airanis_store.app import create_app
from airanis_store.config import Config, EmailConfig

T, MAILTOKEN = "tok", "mailtok"
A = {"Authorization": f"Bearer {T}", "X-Airanis-User": "alice"}
CONNECTOR = {"Authorization": f"Bearer {MAILTOKEN}"}
PASS = "mail.example.org; spf=pass smtp.mailfrom=alice@home.example; dkim=pass header.d=home.example"


def test_extract_command():
    body = "Hello,\n\n@airanis book a table for 4\nfriday night\n\n-- \nAlice\n> @airanis old quoted request"
    assert mail.extract_command(body, "@airanis") == "book a table for 4\nfriday night"
    assert mail.extract_command("> @airanis quoted only", "@airanis") is None
    assert mail.extract_command("write to bob@airanis.org", "@airanis") is None   # an address is not a trigger
    assert mail.extract_command("@Helper: résume", "@helper") == "résume"


def test_sender_authenticated():
    assert mail.sender_authenticated("alice@home.example", PASS)
    assert not mail.sender_authenticated("eve@evil.example", PASS)
    assert not mail.sender_authenticated("alice@home.example", "mail.example.org; spf=fail")


def test_connector_trusts_only_its_own_server():
    raw = (b"Authentication-Results: mail.example.org; dkim=pass header.d=home.example\r\n"
           b"Authentication-Results: mail.example.org; spf=pass forged\r\nFrom: a@b\r\n\r\nhi")
    assert mail_connector.trusted_authentication_results(raw, "mail.example.org").endswith("header.d=home.example")
    assert mail_connector.trusted_authentication_results(raw, "other.example") == ""
    out = mail_connector.build_mail({"to": "alice@home.example", "subject": "Re: x", "body": "ok", "inReplyTo": "<1@x>"},
                                    "assistant@example.org", "Airanis")
    assert out["Auto-Submitted"] == "auto-replied" and out["In-Reply-To"] == "<1@x>"


@pytest.fixture
def client(tmp_path, monkeypatch):
    calls = []

    @contextmanager
    def fake_stream(method, url, json=None, headers=None, timeout=None):
        calls.append({"url": url, "payload": json, "headers": headers})

        class R:
            def raise_for_status(self):
                pass

            def iter_lines(self):
                yield '{"message": {"content": "Table booked "}, "done": false}'
                yield '{"message": {"content": "for Friday."}, "done": false}'
                yield '{"done": true}'
        yield R()
    monkeypatch.setattr(mail.httpx, "stream", fake_stream)
    cfg = Config(token=T, database_url=f"sqlite:///{tmp_path}/s.db", attachment_dir=tmp_path / "a",
                 app_url="https://chat.example.org",
                 email=EmailConfig(enabled=True, address="assistant@example.org", trigger="@airanis",
                                   ingest_token=MAILTOKEN, tools=["web"], raw_dir=tmp_path / "raw"))
    with TestClient(create_app(cfg, extensions=[])) as c:
        c.calls = calls
        yield c


def message(text, sender="alice@home.example", attach=None):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Message-ID"] = sender, "assistant@example.org", "Dinner", f"<{time.time()}@x>"
    m.set_content(text)
    if attach:
        m.add_attachment(attach, maintype="text", subtype="plain", filename="menu.txt")
    return m.as_bytes()


def wait(client, email_id):
    for _ in range(100):
        item = next(i for i in client.get("/email/messages", headers=A).json()["items"] if i["id"] == email_id)
        if item["status"] not in ("received", "processing"):
            return item
        time.sleep(0.02)
    raise AssertionError("not processed")


def test_request_by_email_end_to_end(client):
    assert client.get("/email/settings", headers=A).json()["trigger"] == "@airanis"
    client.put("/email/settings", json={"senders": [{"email": "Alice <alice@home.example>"}]}, headers=A)
    r = client.post("/email/inbound", content=message("Hi\n@airanis book a table", attach=b"Pizza 12"),
                    headers={**CONNECTOR, "X-Authentication-Results": PASS}).json()
    assert r["status"] == "received"
    item = wait(client, r["id"])
    assert item["status"] == "processed" and item["replyStatus"] == "pending"
    sent = client.calls[-1]
    assert sent["headers"]["X-Airanis-User"] == "alice" and sent["payload"]["tools"] == ["web"]
    assert sent["payload"]["messages"][0]["content"].startswith("book a table")
    assert "Pizza 12" in sent["payload"]["messages"][0]["content"]
    conv = json.loads(client.get(f"/entities/conversation/{item['conversationId']}", headers=A).json()["data"])
    assert conv["messages"][1]["content"] == "Table booked for Friday." and conv["origin"] == "email"
    out = client.get("/email/internal/outbox", headers=CONNECTOR).json()
    assert out["from"] == "assistant@example.org" and out["items"][0]["to"] == "alice@home.example"
    assert "https://chat.example.org/#/chat/" in out["items"][0]["body"]
    client.post(f"/email/internal/outbox/{out['items'][0]['id']}/sent", headers=CONNECTOR)
    assert client.get("/email/internal/outbox", headers=CONNECTOR).json()["items"] == []


def test_unregistered_unverified_and_untriggered(client):
    client.put("/email/settings", json={"senders": [{"email": "alice@home.example"}]}, headers=A)
    assert client.post("/email/inbound", content=message("@airanis x", "eve@evil.example"),
                       headers=CONNECTOR).status_code == 403
    assert client.post("/email/inbound", content=message("@airanis x"), headers={"Authorization": "Bearer no"}).status_code == 401
    q = client.post("/email/inbound", content=message("@airanis x"), headers=CONNECTOR).json()
    assert q["status"] == "quarantined"          # no Authentication-Results from our server
    r = client.post("/email/inbound", content=message("just saying hi"),
                    headers={**CONNECTOR, "X-Authentication-Results": PASS}).json()
    assert wait(client, r["id"])["status"] == "ignored"


def test_no_request_by_email_once_cut_off(client):
    client.put("/email/settings", json={"senders": [{"email": "alice@home.example"}]}, headers=A)
    from sqlmodel import Session
    from airanis_store.models import KnownUser
    with Session(client.app.state.engine) as s:
        row = s.get(KnownUser, "alice")
        row.cut = True
        s.add(row)
        s.commit()
    r = client.post("/email/inbound", content=message("@airanis book a table"), headers={**CONNECTOR, "X-Authentication-Results": PASS})
    assert r.status_code == 403 and not client.calls
