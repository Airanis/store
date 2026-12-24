"""Requests by email.

People write to the assistant's address ([email] address) from an address they registered in their settings. A mail
that contains the trigger word ([email] trigger, "@airanis" by default) is a request: the text after the trigger goes
to the harness as that user, with the mail and its attachments as context. The answer becomes a conversation in the
app and, if [email] reply is on, a reply by mail.

The mailbox itself lives on any mail server. The connector (airanis_store.mail_connector) reads it over IMAP, posts
each message to /email/inbound, and sends the outbox over SMTP. A sender counts only if the receiving server's
Authentication-Results header shows SPF, DKIM or DMARC passing for their domain; anything else is quarantined.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import queue
import re
import threading
import time
import uuid
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr
from typing import Callable

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from sqlmodel import Session, select

from .config import Config
from .texts import T
from .models import EmailMessageRecord, EmailOutboxItem, EmailSenderRule, KnownUser, StoredEntity

logger = logging.getLogger("airanis.store.mail")
TEXT_TYPES = ("text/", "application/json", "application/xml", "application/csv")
MAX_IMAGE_BYTES = 8 * 1024 * 1024


def normalise(address: str) -> str:
    value = parseaddr(address or "")[1].strip().lower()
    return value if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value) else ""


def _quote_header() -> re.Pattern:
    """Header of a quoted or forwarded message ("On … wrote:"), from the texts files: every language is tried."""
    return re.compile(T("email.quote_header"), re.IGNORECASE)


def extract_command(body: str, trigger: str) -> str | None:
    """Text of the request, or None. It starts at the first unquoted line containing the trigger and stops at the
    signature ("-- "), a quotation (">") or the header of a quoted or forwarded message."""
    pattern = re.compile(rf"(?<![\w@]){re.escape(trigger)}\b", re.IGNORECASE)
    lines = (body or "").replace("\r\n", "\n").split("\n")
    _QUOTE_HEADER = _quote_header()
    start = None
    for index, line in enumerate(lines):
        if line.lstrip().startswith(">"):
            continue
        if _QUOTE_HEADER.match(line) or line.rstrip() in ("--", "-- "):
            break
        match = pattern.search(line)
        if match:
            start, lines[index] = index, line[match.end():]
            break
    if start is None:
        return None
    collected = []
    for line in lines[start:]:
        if line.rstrip() in ("--", "-- ") or line.lstrip().startswith(">") or (collected and _QUOTE_HEADER.match(line)):
            break
        collected.append(line.rstrip())
    collected[0] = collected[0].lstrip(" ,:;-")
    return "\n".join(collected).strip()[:8000]


def sender_authenticated(sender: str, authentication_results: str) -> bool:
    """SPF, DKIM or DMARC passing for the sender's domain, per the receiving server's own header."""
    domain = sender.rsplit("@", 1)[-1].casefold()
    value = (authentication_results or "").casefold()
    found = re.findall(r"dkim=pass[^;]*?header\.d=([^\s;]+)", value)
    found += re.findall(r"spf=pass[^;]*?smtp\.mailfrom=([^\s;]+)", value)
    found += re.findall(r"dmarc=pass[^;]*?header\.from=([^\s;]+)", value)
    found = [item.strip("<>.\"()").rsplit("@", 1)[-1] for item in found]
    return any(d and (domain == d or domain.endswith("." + d)) for d in found)


def body_text(message) -> str:
    part = message.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    text = part.get_content()
    if part.get_content_type() == "text/html":
        text = re.sub(r"<(br|/p|/div|/li)[^>]*>", "\n", text, flags=re.IGNORECASE)
        text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return text


def attachments_of(message) -> list[dict]:
    out = []
    for part in message.iter_attachments():
        data = part.get_payload(decode=True) or b""
        if data:
            out.append({"filename": (part.get_filename() or "attachment")[:180],
                        "contentType": part.get_content_type(), "bytes": data})
    return out


def render_html(text: str, link: str = "") -> str:
    paragraphs = "".join(f"<p>{html.escape(p).replace(chr(10), '<br>')}</p>" for p in text.split("\n\n") if p.strip())
    button = f'<p><a href="{html.escape(link)}">{html.escape(T("email.continue"))}</a></p>' if link else ""
    return f'<div style="font-family:sans-serif;font-size:15px;line-height:1.5">{paragraphs}{button}</div>'


def install(app: FastAPI, cfg: Config, engine, caller: Callable, attachment_path: Callable) -> None:
    mail = cfg.email
    jobs: "queue.Queue[str]" = queue.Queue()

    def ingest_auth(request: Request) -> None:
        auth = request.headers.get("authorization", "")
        if not mail.ingest_token or not hmac.compare_digest(auth.encode(), f"Bearer {mail.ingest_token}".encode()):
            raise HTTPException(401, "invalid connector token")

    # Processing -------------------------------------------------------------------------------------------------

    def update(email_id: str, data: dict, **fields) -> None:
        with Session(engine) as session:
            row = session.get(EmailMessageRecord, email_id)
            if row is None:
                return
            row.data_json = json.dumps(data, ensure_ascii=False)
            for key, value in fields.items():
                setattr(row, key, value)
            row.updated_at = time.time()
            session.add(row)
            session.commit()

    def ask_harness(user_id: str, prompt: str, images: list[str]) -> str:
        payload = {"provenance": "email", "tools": mail.tools, "memories": mail.memories, "images": images,
                   "messages": [{"role": "user", "content": prompt}]}
        headers = {mail.harness_user_header: user_id,
                   **({"Authorization": f"Bearer {mail.harness_token}"} if mail.harness_token else {})}
        parts = []
        with httpx.stream("POST", f"{mail.harness_url.rstrip('/')}/chat", json=payload, headers=headers,
                          timeout=httpx.Timeout(900, connect=10)) as response:
            response.raise_for_status()
            for line in response.iter_lines():
                try:
                    event = json.loads(line) if line.strip() else {}
                except ValueError:
                    continue
                if event.get("error"):
                    raise RuntimeError(event["error"])
                parts.append((event.get("message") or {}).get("content") or "")
        answer = "".join(parts).strip()
        if not answer:
            raise RuntimeError("empty answer from the harness")
        return answer

    def save_conversation(user_id: str, sender: str, subject: str, context: str, answer: str) -> str:
        now = int(time.time() * 1000)
        conversation_id = str(uuid.uuid4())
        doc = {"id": conversation_id, "title": (subject or T("email.default_title"))[:80], "createdAt": now, "updatedAt": now,
               "origin": "email", "messages": [{"role": "user", "content": context},
                                               {"role": "assistant", "content": answer}]}
        with Session(engine) as session:
            session.add(StoredEntity(user_id=user_id, kind="conversation", id=conversation_id,
                                     data_json=json.dumps(doc, ensure_ascii=False), logical_version=now))
            session.commit()
        return conversation_id

    def queue_mail(user_id: str, to: str, subject: str, body: str, html_body: str = "", source: str = "",
                   in_reply_to: str = "") -> str:
        item_id = str(uuid.uuid4())
        with Session(engine) as session:
            session.add(EmailOutboxItem(id=item_id, user_id=user_id, source_email_id=source, recipient=to,
                                        subject=subject[:500], body=body, html=html_body,
                                        in_reply_to=in_reply_to[:500], references=in_reply_to[:2000]))
            session.commit()
        return item_id

    def process(email_id: str) -> None:
        with Session(engine) as session:
            row = session.get(EmailMessageRecord, email_id)
            if row is None or row.status not in ("received", "error"):
                return
            user_id, sender, subject, message_id = row.user_id, row.sender, row.subject, row.message_id
            data = json.loads(row.data_json)
            row.status = "processing"
            session.add(row)
            session.commit()
        try:
            command = extract_command(data.get("body", ""), mail.trigger)
            if command is None:
                update(email_id, data, status="ignored")
                return
            texts, images = [], []
            for item in data.get("attachments", []):
                raw = attachment_path(user_id, item["attachmentId"]).read_bytes()
                if item["contentType"].startswith("image/") and len(raw) <= MAX_IMAGE_BYTES:
                    images.append(base64.b64encode(raw).decode())
                elif item["contentType"].startswith(TEXT_TYPES):
                    texts.append(f"--- {item['filename']} ---\n{raw.decode('utf-8', 'replace')[:20000]}")
            email_text = str(data.get("body", "")).strip()[:20000]
            prompt = T("email.prompt", request=command or T("email.default_request"), subject=subject,
                       body=email_text) + (T("email.attached_files", files="\n\n".join(texts)) if texts else "")
            answer = ask_harness(user_id, prompt, images)
            names = [i["filename"] for i in data.get("attachments", [])]
            context = T("email.context", sender=sender, subject=subject or "-", body=email_text) \
                + (T("email.context_attachments", names=", ".join(names)) if names else "")
            data["conversationId"] = save_conversation(user_id, sender, subject, context, answer)
            data["response"] = answer
            reply_status = "none"
            if mail.reply:
                link = f"{cfg.app_url}/#/chat/{data['conversationId']}" if cfg.app_url else ""
                data["outboxId"] = queue_mail(user_id, sender, subject if subject.lower().startswith("re:")
                                              else f"Re: {subject}".strip(), answer + (f"\n\n{link}" if link else ""),
                                              render_html(answer, link), email_id, message_id)
                reply_status = "pending"
            update(email_id, data, status="processed", reply_status=reply_status)
        except Exception as exc:
            logger.warning("email %s failed: %s", email_id, type(exc).__name__)
            data["error"] = str(exc)[:1000]
            update(email_id, data, status="error")

    def worker() -> None:
        while True:
            email_id = jobs.get()
            try:
                process(email_id)
            finally:
                jobs.task_done()

    threading.Thread(target=worker, daemon=True, name="email").start()
    app.state.email_jobs = jobs

    # Routes -----------------------------------------------------------------------------------------------------

    @app.get("/email/settings")
    def get_settings(who=Depends(caller)):
        with Session(engine) as session:
            rows = session.exec(select(EmailSenderRule).where(EmailSenderRule.user_id == who.user_id)
                                .order_by(EmailSenderRule.email)).all()
        return {"inboundAddress": mail.address, "trigger": mail.trigger,
                "senders": [{"email": r.email, "label": r.label, "enabled": r.enabled} for r in rows]}

    @app.put("/email/settings")
    async def put_settings(request: Request, who=Depends(caller)):
        requested = (await request.json()).get("senders", [])
        if not isinstance(requested, list) or len(requested) > 50:
            raise HTTPException(400, "invalid sender list (50 at most)")
        clean = {}
        for item in requested:
            address = normalise(str(item.get("email", ""))) if isinstance(item, dict) else ""
            if not address:
                raise HTTPException(400, "invalid email address")
            if address == mail.address.lower():
                raise HTTPException(400, "the assistant's own address cannot be a sender")
            clean[address] = (str(item.get("label", ""))[:120], bool(item.get("enabled", True)))
        with Session(engine) as session:
            for address in clean:
                existing = session.get(EmailSenderRule, address)
                if existing and existing.user_id != who.user_id:
                    raise HTTPException(409, f"{address} belongs to another account")
            for row in session.exec(select(EmailSenderRule).where(EmailSenderRule.user_id == who.user_id)).all():
                if row.email not in clean:
                    session.delete(row)
            for address, (label, enabled) in clean.items():
                row = session.get(EmailSenderRule, address) or EmailSenderRule(email=address, user_id=who.user_id)
                row.label, row.enabled, row.updated_at = label, enabled, time.time()
                session.add(row)
            session.commit()
        return {"ok": True, "count": len(clean)}

    def summary(row: EmailMessageRecord) -> dict:
        data = json.loads(row.data_json or "{}")
        return {"id": row.id, "sender": row.sender, "subject": row.subject, "status": row.status,
                "replyStatus": row.reply_status, "receivedAt": row.received_at,
                "conversationId": data.get("conversationId"), "error": data.get("error"),
                "attachments": [a["filename"] for a in data.get("attachments", [])]}

    @app.get("/email/messages")
    def list_messages(who=Depends(caller)):
        with Session(engine) as session:
            rows = session.exec(select(EmailMessageRecord).where(EmailMessageRecord.user_id == who.user_id)
                                .order_by(EmailMessageRecord.received_at.desc()).limit(100)).all()
            return {"items": [summary(r) for r in rows]}

    def own(session: Session, email_id: str, user_id: str) -> EmailMessageRecord:
        row = session.get(EmailMessageRecord, email_id)
        if row is None or row.user_id != user_id:
            raise HTTPException(404, "unknown email")
        return row

    @app.get("/email/messages/{email_id}")
    def get_message(email_id: str, who=Depends(caller)):
        with Session(engine) as session:
            row = own(session, email_id, who.user_id)
            return {**summary(row), "body": json.loads(row.data_json).get("body", ""),
                    "response": json.loads(row.data_json).get("response")}

    @app.post("/email/messages/{email_id}/retry")
    def retry(email_id: str, who=Depends(caller)):
        """Run a request again, including one quarantined because its sender could not be verified."""
        with Session(engine) as session:
            row = own(session, email_id, who.user_id)
            row.status = "received"
            session.add(row)
            session.commit()
        jobs.put(email_id)
        return {"ok": True}

    @app.delete("/email/messages/{email_id}")
    def delete_message(email_id: str, who=Depends(caller)):
        with Session(engine) as session:
            session.delete(own(session, email_id, who.user_id))
            session.commit()
        (mail.raw_dir / f"{email_id}.eml").unlink(missing_ok=True)
        return {"ok": True}

    @app.post("/email/inbound")
    async def inbound(request: Request, _: None = Depends(ingest_auth)):
        raw = await request.body()
        if not raw or len(raw) > mail.max_message_bytes:
            raise HTTPException(413, "empty or too large")
        try:
            message = BytesParser(policy=policy.default).parsebytes(raw)
        except Exception:
            raise HTTPException(400, "invalid RFC 822 message")
        sender = normalise(request.headers.get("x-original-from", "") or str(message.get("From", "")))
        if not sender:
            raise HTTPException(400, "no sender")
        if sender == mail.address.lower() or str(message.get("Auto-Submitted", "no")).lower() != "no":
            raise HTTPException(403, "automatic mail ignored")   # never answer ourselves or an auto-reply
        message_id = str(message.get("Message-ID", "")).strip()[:500]
        with Session(engine) as session:
            rule = session.get(EmailSenderRule, sender)
            if rule is None or not rule.enabled:
                raise HTTPException(403, "sender not registered")
            user_id = rule.user_id
            known = session.get(KnownUser, user_id)
            if known is not None and known.cut:
                raise HTTPException(403, "sender not registered")
            if message_id and session.exec(select(EmailMessageRecord).where(
                    EmailMessageRecord.user_id == user_id, EmailMessageRecord.message_id == message_id)).first():
                return {"ok": True, "duplicate": True}
        email_id = str(uuid.uuid4())
        mail.raw_dir.mkdir(parents=True, exist_ok=True)
        (mail.raw_dir / f"{email_id}.eml").write_bytes(raw)
        attachments, skipped = [], []
        for item in attachments_of(message):
            if len(item["bytes"]) > cfg.max_attachment_bytes:
                skipped.append(item["filename"])
                continue
            attachment_id = f"email-{email_id[:8]}-{hashlib.sha256(item['bytes']).hexdigest()[:16]}"
            target = attachment_path(user_id, attachment_id)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(item["bytes"])
            target.with_name(target.name + ".json").write_text(json.dumps(
                {"filename": item["filename"], "content_type": item["contentType"]}), encoding="utf-8")
            attachments.append({"attachmentId": attachment_id, "filename": item["filename"],
                                "contentType": item["contentType"], "size": len(item["bytes"])})
        verified = sender_authenticated(sender, request.headers.get("x-authentication-results", ""))
        data = {"body": body_text(message)[:200000], "attachments": attachments, "skippedAttachments": skipped,
                "authenticated": verified}
        with Session(engine) as session:
            session.add(EmailMessageRecord(id=email_id, user_id=user_id, message_id=message_id, sender=sender,
                                           subject=str(message.get("Subject", ""))[:500],
                                           data_json=json.dumps(data, ensure_ascii=False),
                                           status="received" if verified else "quarantined"))
            session.commit()
        if verified:
            jobs.put(email_id)
        return {"ok": True, "id": email_id, "status": "received" if verified else "quarantined"}

    @app.post("/email/notify")
    async def notify(request: Request, who=Depends(caller)):
        """A mail from the assistant to a user (a list, a reminder…), sent to their first registered address; the
        recipient never comes from the request."""
        payload = await request.json()
        text = str(payload.get("text", "")).strip()[:20000]
        if not text:
            return {"queued": False, "reason": "empty text"}
        with Session(engine) as session:
            rule = session.exec(select(EmailSenderRule).where(EmailSenderRule.user_id == who.user_id,
                                                              EmailSenderRule.enabled == True)  # noqa: E712
                                .order_by(EmailSenderRule.email)).first()
        if rule is None:
            return {"queued": False, "reason": "no address registered for this account"}
        subject = str(payload.get("subject", "")).strip()[:200] or mail.display_name
        return {"queued": True, "id": queue_mail(who.user_id, rule.email, subject, text, render_html(text)),
                "to": rule.email}

    @app.get("/email/internal/outbox")
    def outbox(_: None = Depends(ingest_auth)):
        day_start = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))
        with Session(engine) as session:
            sent_today = len(session.exec(select(EmailOutboxItem.id).where(
                EmailOutboxItem.status == "sent", EmailOutboxItem.updated_at >= day_start)).all())
            remaining = max(0, mail.daily_send_limit - sent_today)
            rows = session.exec(select(EmailOutboxItem).where(EmailOutboxItem.status == "pending")
                                .order_by(EmailOutboxItem.created_at).limit(min(50, remaining))).all() if remaining else []
            if not remaining:
                logger.warning("daily send limit reached (%d): pending mails wait for tomorrow", sent_today)
            return {"from": mail.address, "name": mail.display_name, "items": [
                {"id": r.id, "to": r.recipient, "subject": r.subject, "body": r.body, "html": r.html,
                 "inReplyTo": r.in_reply_to, "references": r.references, "attempts": r.attempts} for r in rows]}

    def mark(item_id: str, status: str, error: str = "") -> None:
        with Session(engine) as session:
            row = session.get(EmailOutboxItem, item_id)
            if row is None:
                raise HTTPException(404, "unknown mail")
            if status == "failed":
                row.attempts += 1
                row.last_error = error[:1000]
                status = "failed" if row.attempts >= mail.max_send_attempts else "pending"
            row.status, row.updated_at = status, time.time()
            session.add(row)
            source = session.get(EmailMessageRecord, row.source_email_id) if row.source_email_id else None
            if source is not None and status in ("sent", "failed"):
                source.reply_status = status
                session.add(source)
            session.commit()

    @app.post("/email/internal/outbox/{item_id}/sent")
    def sent(item_id: str, _: None = Depends(ingest_auth)):
        mark(item_id, "sent")
        return {"ok": True}

    @app.post("/email/internal/outbox/{item_id}/failed")
    async def failed(item_id: str, request: Request, _: None = Depends(ingest_auth)):
        body = await request.body()
        mark(item_id, "failed", str(json.loads(body).get("error", "")) if body else "")
        return {"ok": True}
