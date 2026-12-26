"""Configuration: store.toml (path in AIRANIS_STORE_CONFIG), then environment variables, which win.

Everything that depends on a household (who is administrator, which profiles exist, which spaces are shared, how
the gateway names its headers) lives here, never in the code. See store.example.toml.
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Group:
    """People who belong together: a family, a flat share… Used for spaces, sharing ("group:<name>") and mini-apps."""
    name: str
    label: str = ""
    members: list[str] = field(default_factory=list)    # user ids


@dataclass
class Space:
    """An account shared by several people (a household's shopping list…), stored as user id "space:<name>"."""
    name: str
    members: list[str] = field(default_factory=list)    # user ids; "*" = every signed-in user
    groups: list[str] = field(default_factory=list)     # or every member of these groups
    profiles: list[str] = field(default_factory=list)   # or every user with one of these profiles
    read_only: bool = False
    label: str = ""                                     # name shown by the apps ("Family"); else the name


@dataclass
class EmailConfig:
    """An address the assistant receives requests at and answers from. The mailbox lives on any mail server
    (IMAP/SMTP); the connector (python -m airanis_store.mail_connector) relays it to the store."""
    enabled: bool = False
    address: str = ""                             # e.g. assistant@example.org
    display_name: str = "Airanis"
    trigger: str = "@airanis"                     # a request starts with this word; mails without it are ignored
    ingest_token: str = ""                        # shared with the connector
    harness_url: str = "http://127.0.0.1:8760"
    harness_token: str = ""
    harness_user_header: str = "X-Airanis-User"   # header the harness reads the user from
    tools: list[str] = field(default_factory=list)   # tool groups the harness may use for a request
    memories: list[str] = field(default_factory=list)
    reply: bool = True                            # answer every request by mail
    max_message_bytes: int = 35 * 1024 * 1024
    daily_send_limit: int = 100                   # runaway guard: beyond it, mails wait for the next day
    max_send_attempts: int = 5
    raw_dir: Path = Path("data/email")


@dataclass
class Headers:
    """Names of the headers the gateway sets. Change them to fit an existing gateway."""
    user: str = "X-Airanis-User"
    user_name: str = "X-Airanis-User-Name"        # display name, URL-encoded
    profile: str = "X-Airanis-Profile"
    version: str = "X-Airanis-Version"            # logical version of an entity (milliseconds)
    filename: str = "X-Airanis-Filename"          # file name of an attachment


@dataclass
class Config:
    host: str = "127.0.0.1"
    port: int = 8770
    token: str = ""                               # bearer token of the gateway; required
    database_url: str = "sqlite:///data/store.db"
    attachment_dir: Path = Path("data/attachments")
    max_attachment_bytes: int = 25 * 1024 * 1024
    crash_dir: Path = Path("data/crashes")
    admins: list[str] = field(default_factory=list)
    admin_profile: str = "admin"                  # profile name used for administrators in app visibility
    default_profile: str = "user"                # profile of a signed-in user whose gateway sends none
    profiles: list[str] = field(default_factory=lambda: ["admin", "user", "child"])
    profile_aliases: dict = field(default_factory=dict)   # header value -> profile name, e.g. {"1": "child"}
    groups: dict[str, Group] = field(default_factory=dict)
    spaces: dict[str, Space] = field(default_factory=dict)
    email: EmailConfig = field(default_factory=EmailConfig)
    shareable_kinds: list[str] = field(default_factory=lambda: ["conversation", "project", "assistant"])
    hidden_user_prefixes: list[str] = field(default_factory=lambda: ["guest:", "space:", "service:"])
    headers: Headers = field(default_factory=Headers)
    vapid_public_key: str = ""
    vapid_private_key_path: str = "data/vapid_private.pem"
    vapid_subject: str = ""                       # "mailto:you@example.org"
    fcm_service_account: str = ""                 # Firebase service account JSON: FCM for apps built with Firebase
    apns_key: str = ""                            # Apple push key (AuthKey_….p8): the iOS app signed by the same team
    apns_key_id: str = ""
    apns_team_id: str = ""
    apns_topic: str = "org.airanis.app"           # the bundle identifier of the app
    push_allow_http: bool = False                 # accept http:// push endpoints (UnifiedPush on a LAN)
    push_sync_kinds: list[str] = field(default_factory=lambda: ["reminder", "delivery"])   # a write sends a silent "sync" push
    app_url: str = ""                             # base URL opened by notifications, e.g. https://chat.example.org
    lang: str = ""                                # texts sent to the model: texts/<lang>.toml (default AIRANIS_LANG, then en)
    texts_dirs: list[str] = field(default_factory=list)   # your own <lang>.toml files, stronger than the shipped ones

    def is_admin(self, user_id: str) -> bool:
        return user_id in self.admins

    def groups_of(self, user_id: str) -> list[str]:
        return [g.name for g in self.groups.values() if user_id in g.members]

    def principals(self, user_id: str) -> set[str]:
        """The user and the groups they belong to, as sharing targets: {"alice", "group:family"}."""
        return {user_id} | {f"group:{g}" for g in self.groups_of(user_id)}


def load(path: str | None = None, env: dict | None = None) -> Config:
    env = os.environ if env is None else env
    path = path or env.get("AIRANIS_STORE_CONFIG", "store.toml")
    data = tomllib.loads(Path(path).read_text()) if Path(path).is_file() else {}
    server, storage, access = data.get("server", {}), data.get("storage", {}), data.get("access", {})
    push, sharing = data.get("push", {}), data.get("sharing", {})
    cfg = Config(
        host=server.get("host", Config.host),
        port=int(server.get("port", Config.port)),
        token=env.get(server.get("token_env", "AIRANIS_STORE_TOKEN"), ""),
        database_url=storage.get("database_url", Config.database_url),
        attachment_dir=Path(storage.get("attachment_dir", "data/attachments")),
        max_attachment_bytes=int(storage.get("max_attachment_bytes", Config.max_attachment_bytes)),
        crash_dir=Path(storage.get("crash_dir", "data/crashes")),
        admins=list(access.get("admins", [])),
        admin_profile=access.get("admin_profile", Config.admin_profile),
        default_profile=access.get("default_profile", Config.default_profile),
        profiles=list(access.get("profiles", ["admin", "user", "child"])),
        profile_aliases=dict(access.get("profile_aliases", {})),
        shareable_kinds=list(sharing.get("kinds", ["conversation", "project", "assistant"])),
        hidden_user_prefixes=list(sharing.get("hidden_user_prefixes", ["guest:", "space:", "service:"])),
        headers=Headers(**data.get("headers", {})),
        vapid_public_key=push.get("vapid_public_key", ""),
        vapid_private_key_path=push.get("vapid_private_key_path", Config.vapid_private_key_path),
        vapid_subject=push.get("vapid_subject", ""),
        fcm_service_account=push.get("fcm_service_account", ""),
        apns_key=push.get("apns_key", ""),
        apns_key_id=push.get("apns_key_id", ""),
        apns_team_id=push.get("apns_team_id", ""),
        apns_topic=push.get("apns_topic", Config.apns_topic),
        push_allow_http=bool(push.get("allow_http", False)),
        push_sync_kinds=list(push.get("sync_kinds", ["reminder", "delivery"])),
        app_url=push.get("app_url", ""),
        lang=data.get("texts", {}).get("lang", ""),
        texts_dirs=list(data.get("texts", {}).get("dirs", [])),
    )
    for name, group in data.get("groups", {}).items():
        cfg.groups[name] = Group(name=name, **group)
    for name, space in data.get("spaces", {}).items():
        cfg.spaces[name] = Space(name=name, **space)
    mail = dict(data.get("email", {}))
    if mail:
        cfg.email = EmailConfig(
            **{k: v for k, v in mail.items() if k in EmailConfig.__dataclass_fields__
               and k not in ("ingest_token", "harness_token", "raw_dir")},
            ingest_token=env.get(mail.get("ingest_token_env", "AIRANIS_EMAIL_TOKEN"), ""),
            harness_token=env.get(mail.get("harness_token_env", "AIRANIS_TOKEN"), ""),
            raw_dir=Path(mail.get("raw_dir", "data/email")))
    overrides = {"AIRANIS_STORE_HOST": "host", "AIRANIS_STORE_PORT": "port", "DATABASE_URL": "database_url",
                 "AIRANIS_STORE_ATTACHMENTS": "attachment_dir", "VAPID_PUBLIC_KEY": "vapid_public_key",
                 "AIRANIS_FCM_SERVICE_ACCOUNT": "fcm_service_account"}
    for key, attr in overrides.items():
        if env.get(key):
            value = env[key]
            setattr(cfg, attr, int(value) if attr == "port" else Path(value) if attr == "attachment_dir" else value)
    if env.get("AIRANIS_STORE_ADMINS"):
        cfg.admins = [a.strip() for a in env["AIRANIS_STORE_ADMINS"].split(",") if a.strip()]
    return cfg
