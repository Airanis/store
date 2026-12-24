"""Push notifications: Web Push (RFC 8030/8291, VAPID) and, as an option, Firebase Cloud Messaging.

Web Push serves browsers (PWA) and Android apps through UnifiedPush: a UnifiedPush distributor (ntfy, NextPush…)
hands the app a Web Push endpoint, which the app registers here like a browser would. No Google service is
involved unless the user's distributor uses one. Apps built with Firebase register an FCM token instead (kept as
the endpoint "fcm:<token>"); Google then only carries a type and an identifier (fcm.py). The iOS app registers its
Apple token ("apns:<token>"); Apple only carries content sealed for the device (apns.py).
"""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Callable

from sqlmodel import Session, select

from . import apns, fcm
from .config import Config
from .models import KnownUser, PushSubscription

logger = logging.getLogger("airanis.store.push")


def web_push(cfg: Config) -> bool:
    return bool(cfg.vapid_public_key and cfg.vapid_subject and Path(cfg.vapid_private_key_path).exists())


_fcm: dict[str, fcm.Fcm] = {}


def firebase(cfg: Config) -> fcm.Fcm | None:
    if not cfg.fcm_service_account:
        return None
    f = _fcm.setdefault(cfg.fcm_service_account, fcm.Fcm(cfg.fcm_service_account))
    return f if f.enabled else None


_apns: dict[tuple, apns.Apns] = {}


def apple(cfg: Config) -> apns.Apns | None:
    if not (cfg.apns_key and cfg.apns_key_id and cfg.apns_team_id):
        return None
    given = (cfg.apns_key, cfg.apns_key_id, cfg.apns_team_id, cfg.apns_topic)
    a = _apns.get(given) or _apns.setdefault(given, apns.Apns(*given))
    return a if a.enabled else None


def enabled(cfg: Config) -> bool:
    return web_push(cfg) or firebase(cfg) is not None or apple(cfg) is not None


def endpoint_ok(cfg: Config, endpoint: str) -> bool:
    return endpoint.startswith("https://") or (cfg.push_allow_http and endpoint.startswith("http://"))


def send(cfg: Config, engine, user_id: str, payload: dict) -> bool:
    """Send to every subscription of the user; expired subscriptions are removed. True if one accepted it."""
    if not enabled(cfg):
        return False
    delivered = False
    with Session(engine) as session:
        row = session.get(KnownUser, user_id)
        if row is not None and row.cut:
            return False
        for sub in session.exec(select(PushSubscription).where(PushSubscription.user_id == user_id)).all():
            if sub.endpoint.startswith(fcm.PREFIX):
                f = firebase(cfg)
                if f is None:
                    continue
                try:
                    f.send(sub.endpoint[len(fcm.PREFIX):], payload)
                    delivered = True
                except fcm.Gone:
                    session.delete(sub)
                except Exception as exc:  # network, key…
                    logger.warning("fcm failed: %s", type(exc).__name__)
                continue
            if sub.endpoint.startswith(apns.PREFIX):
                a = apple(cfg)
                if a is None:
                    continue
                try:
                    a.send(sub.endpoint, sub.p256dh, sub.auth, payload)
                    delivered = True
                except apns.Gone:
                    session.delete(sub)
                except Exception as exc:  # network, key…
                    logger.warning("apns failed: %s", type(exc).__name__)
                continue
            if not web_push(cfg):
                continue
            from pywebpush import WebPushException, webpush
            try:
                webpush(subscription_info={"endpoint": sub.endpoint, "keys": {"p256dh": sub.p256dh, "auth": sub.auth}},
                        data=json.dumps(payload, ensure_ascii=False), vapid_private_key=cfg.vapid_private_key_path,
                        vapid_claims={"sub": cfg.vapid_subject}, ttl=86400, timeout=10)
                delivered = True
            except WebPushException as exc:
                status = getattr(exc.response, "status_code", None)
                if status in (404, 410):
                    session.delete(sub)
                logger.warning("push refused (%s)", status)
            except Exception as exc:  # network, key…
                logger.warning("push failed: %s", type(exc).__name__)
        session.commit()
    return delivered


def in_background(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, daemon=True, name="push").start()
