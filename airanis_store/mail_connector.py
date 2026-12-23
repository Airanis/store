"""Mail connector: relays the assistant's mailbox, on any mail server, to the store.

    python -m airanis_store.mail_connector [--once]

Incoming: reads unread messages over IMAP, posts each one to the store (/email/inbound) with the
Authentication-Results header added by YOUR mail server, then files it in MAIL_DONE_FOLDER or MAIL_REJECTED_FOLDER.
If the store is unavailable, the message stays unread and is tried again on the next round.

Outgoing: reads the store's outbox and sends each mail over authenticated SMTP (submission).

Settings (environment):
    AIRANIS_STORE_URL       store address (default http://127.0.0.1:8770)
    AIRANIS_EMAIL_TOKEN     shared with the store ([email] ingest_token_env)
    IMAP_HOST, IMAP_PORT (993), IMAP_SECURITY (ssl | starttls | plain)
    SMTP_HOST, SMTP_PORT (465), SMTP_SECURITY (ssl | starttls | plain)
    MAIL_USERNAME, MAIL_PASSWORD   the assistant's mailbox account
    MAIL_AUTHSERV_ID        host name your mail server writes in Authentication-Results (e.g. mail.example.org);
                            without it no sender can be verified and every request is quarantined
    MAIL_TLS_VERIFY         "false" to accept a certificate that does not match MAIL_TLS_SERVER_NAME / the host
    MAIL_DONE_FOLDER (Airanis-Done), MAIL_REJECTED_FOLDER (Airanis-Rejected), POLL_SECONDS (30)
"""
from __future__ import annotations

import email.utils
import imaplib
import json
import logging
import os
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.request
from email import policy
from email.message import EmailMessage
from email.parser import BytesHeaderParser

env = os.environ
STORE_URL = env.get("AIRANIS_STORE_URL", "http://127.0.0.1:8770").rstrip("/")
TOKEN = env.get("AIRANIS_EMAIL_TOKEN", "")
IMAP_HOST, IMAP_PORT = env.get("IMAP_HOST", "127.0.0.1"), int(env.get("IMAP_PORT", "993"))
IMAP_SECURITY = env.get("IMAP_SECURITY", "ssl")
SMTP_HOST, SMTP_PORT = env.get("SMTP_HOST", "127.0.0.1"), int(env.get("SMTP_PORT", "465"))
SMTP_SECURITY = env.get("SMTP_SECURITY", "ssl")
USERNAME, PASSWORD = env.get("MAIL_USERNAME", ""), env.get("MAIL_PASSWORD", "")
AUTHSERV_ID = env.get("MAIL_AUTHSERV_ID", "").casefold()
TLS_VERIFY = env.get("MAIL_TLS_VERIFY", "true").lower() not in ("0", "false", "no")
DONE_FOLDER = env.get("MAIL_DONE_FOLDER", "Airanis-Done")
REJECTED_FOLDER = env.get("MAIL_REJECTED_FOLDER", "Airanis-Rejected")
POLL_SECONDS = int(env.get("POLL_SECONDS", "30"))

log = logging.getLogger("airanis.mail-connector")


class TemporaryFailure(Exception):
    """The store is unavailable: the message stays unread and is tried again."""


def tls_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    if not TLS_VERIFY:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def store(method: str, path: str, body: bytes | None = None, headers: dict | None = None) -> tuple[int, dict]:
    request = urllib.request.Request(STORE_URL + path, data=body, method=method,
                                     headers={"Authorization": f"Bearer {TOKEN}", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as error:
        raw = error.read()
        try:
            return error.code, json.loads(raw)
        except ValueError:
            return error.code, {"detail": raw[:300].decode("utf-8", "replace")}
    except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
        raise TemporaryFailure(str(error)) from error


def trusted_authentication_results(raw: bytes, authserv_id: str = "") -> str:
    """The Authentication-Results header added by our own server, or "". Only the topmost header counts (the
    receiving server prepends it); a lower one with the same id may have been forged by the sender."""
    authserv_id = (authserv_id or AUTHSERV_ID).casefold()
    values = BytesHeaderParser(policy=policy.compat32).parsebytes(raw).get_all("Authentication-Results") or []
    if not values or not authserv_id:
        return ""
    top = " ".join(str(values[0]).split())
    head = top.split(";", 1)[0].strip()
    return top if head and head.split()[0].casefold() == authserv_id else ""


def quote(folder: str) -> str:
    return '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'


def imap_connect() -> imaplib.IMAP4:
    if IMAP_SECURITY == "ssl":
        client = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, ssl_context=tls_context(), timeout=60)
    else:
        client = imaplib.IMAP4(IMAP_HOST, IMAP_PORT, timeout=60)
        if IMAP_SECURITY == "starttls":
            client.starttls(ssl_context=tls_context())
    client.login(USERNAME, PASSWORD)
    return client


def ensure_folder(client: imaplib.IMAP4, folder: str) -> None:
    if client.select(quote(folder), readonly=True)[0] != "OK":
        client.create(quote(folder))
        client.subscribe(quote(folder))


def move(client: imaplib.IMAP4, uid: bytes, folder: str) -> None:
    if "MOVE" in {c.upper() for c in client.capabilities} and client.uid("MOVE", uid, quote(folder))[0] == "OK":
        return
    client.uid("COPY", uid, quote(folder))
    client.uid("STORE", uid, "+FLAGS.SILENT", r"(\Deleted \Seen)")
    client.expunge()


def process_inbox() -> int:
    handled = 0
    client = imap_connect()
    try:
        for folder in (DONE_FOLDER, REJECTED_FOLDER):
            ensure_folder(client, folder)
        client.select("INBOX")
        status, data = client.uid("SEARCH", None, "UNSEEN")
        if status != "OK":
            raise RuntimeError(f"SEARCH UNSEEN: {data}")
        for uid in data[0].split():
            status, parts = client.uid("FETCH", uid, "(BODY.PEEK[])")
            raw = next((p[1] for p in parts if isinstance(p, tuple)), None) if status == "OK" else None
            if not raw:
                continue
            code, result = store("POST", "/email/inbound", raw, {
                "Content-Type": "message/rfc822", "X-Authentication-Results": trusted_authentication_results(raw)})
            if code >= 500 or code == 401:
                raise TemporaryFailure(f"store answered {code}")
            if 200 <= code < 300:
                log.info("message %s handed over: %s", uid.decode(), result.get("status", "duplicate"))
                move(client, uid, DONE_FOLDER)
            else:
                log.info("message %s refused (%s): %s", uid.decode(), code, result.get("detail", ""))
                move(client, uid, REJECTED_FOLDER)
            handled += 1
    finally:
        try:
            client.logout()
        except Exception:
            pass
    return handled


def build_mail(item: dict, sender: str, name: str) -> EmailMessage:
    message = EmailMessage()
    message["From"] = email.utils.formataddr((name, sender))
    message["To"] = item["to"]
    message["Subject"] = item.get("subject") or name
    message["Date"] = email.utils.formatdate(localtime=True)
    message["Message-ID"] = email.utils.make_msgid(domain=sender.rsplit("@", 1)[-1])
    # RFC 3834: automatic replies must not trigger other automatic replies.
    message["Auto-Submitted"] = "auto-replied" if item.get("inReplyTo") else "auto-generated"
    if item.get("inReplyTo"):
        message["In-Reply-To"] = item["inReplyTo"]
        message["References"] = item.get("references") or item["inReplyTo"]
    message.set_content(item.get("body") or "", charset="utf-8")
    if item.get("html"):
        message.add_alternative(item["html"], subtype="html", charset="utf-8")
    return message


def smtp_connect() -> smtplib.SMTP:
    if SMTP_SECURITY == "ssl":
        client = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=tls_context(), timeout=60)
    else:
        client = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=60)
        if SMTP_SECURITY == "starttls":
            client.starttls(context=tls_context())
    client.login(USERNAME, PASSWORD)
    return client


def process_outbox() -> int:
    code, outbox = store("GET", "/email/internal/outbox")
    if code != 200:
        raise TemporaryFailure(f"outbox: {code}")
    items = outbox.get("items", [])
    if not items:
        return 0
    sender, name = outbox.get("from") or USERNAME, outbox.get("name") or "Airanis"
    sent = 0
    client = smtp_connect()
    try:
        for item in items:
            try:
                client.send_message(build_mail(item, sender, name), from_addr=sender, to_addrs=[item["to"]])
            except (smtplib.SMTPException, OSError) as error:
                log.warning("sending %s failed: %s", item["id"], type(error).__name__)
                store("POST", f"/email/internal/outbox/{item['id']}/failed",
                      json.dumps({"error": str(error)[:500]}).encode(), {"Content-Type": "application/json"})
                if isinstance(error, (smtplib.SMTPServerDisconnected, OSError)):
                    break
                continue
            store("POST", f"/email/internal/outbox/{item['id']}/sent", b"")
            sent += 1
    finally:
        try:
            client.quit()
        except Exception:
            pass
    return sent


def run_once() -> None:
    for name, step in (("incoming", process_inbox), ("outgoing", process_outbox)):
        try:
            step()
        except TemporaryFailure as error:
            log.warning("%s: store unavailable (%s), next round", name, error)
        except Exception:
            log.exception("%s: error", name)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not TOKEN:
        log.error("AIRANIS_EMAIL_TOKEN is missing")
        sys.exit(2)
    if not AUTHSERV_ID:
        log.warning("MAIL_AUTHSERV_ID is empty: no sender can be verified, every request will be quarantined")
    while True:
        if USERNAME and PASSWORD:
            run_once()
        if "--once" in sys.argv:
            return
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
