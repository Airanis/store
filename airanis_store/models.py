"""Tables. The store never knows the structure of what clients save: an entity is a JSON document filed under
(user, kind, id), with a logical version so that late or duplicate writes never overwrite newer data."""
from __future__ import annotations

import time

from sqlalchemy import BigInteger, Column
from sqlmodel import Field, SQLModel


class StoredEntity(SQLModel, table=True):
    __tablename__ = "entities"
    user_id: str = Field(primary_key=True)
    kind: str = Field(primary_key=True)
    id: str = Field(primary_key=True)
    data_json: str
    updated_at: float = Field(default_factory=time.time)
    # Milliseconds: BIGINT, an INTEGER overflows.
    logical_version: int = Field(default=0, sa_column=Column(BigInteger, nullable=False, default=0))
    deleted: bool = Field(default=False)


class ShareEntry(SQLModel, table=True):
    """A conversation or project shared with another user. Sharing a project shares all its conversations and lets
    the member create new ones in it."""
    __tablename__ = "shares"
    owner_id: str = Field(primary_key=True)
    kind: str = Field(primary_key=True)
    entity_id: str = Field(primary_key=True)
    member_id: str = Field(primary_key=True)
    created_at: float = Field(default_factory=time.time)


class MentionEntry(SQLModel, table=True):
    """"@someone" in a conversation: one row per message and person, notified once, then acknowledged."""
    __tablename__ = "mentions"
    owner_id: str = Field(primary_key=True)
    conversation_id: str = Field(primary_key=True)
    message_index: int = Field(primary_key=True)
    user_id: str = Field(primary_key=True)
    author_name: str = Field(default="")
    title: str = Field(default="")
    excerpt: str = Field(default="")
    created_at: float = Field(default_factory=time.time)
    acked: bool = Field(default=False)
    pushed: bool = Field(default=False)


class PushSubscription(SQLModel, table=True):
    """Web Push subscription: a browser, an Android app through a UnifiedPush distributor, a Firebase or an Apple token."""
    __tablename__ = "push_subscriptions"
    endpoint: str = Field(primary_key=True)
    user_id: str = Field(index=True)
    p256dh: str
    auth: str
    created_at: float = Field(default_factory=time.time)


class KnownUser(SQLModel, table=True):
    """Users seen through the gateway, with their display name, to offer them when sharing."""
    __tablename__ = "known_users"
    user_id: str = Field(primary_key=True)
    display_name: str = Field(default="")
    last_seen: float = Field(default_factory=time.time)
    profile: str = Field(default="")      # last profile the gateway gave (admin, user, child…): background work uses it
    cut: bool = Field(default=False)      # access cut by an administrator (the gateway refuses them): nothing runs for them


class GroupEntry(SQLModel, table=True):
    """A group made or changed by an administrator in the apps (people.py); stronger than store.toml's of that name."""
    __tablename__ = "people_groups"
    name: str = Field(primary_key=True)
    label: str = Field(default="")
    members_json: str = Field(default="[]")
    updated_at: float = Field(default_factory=time.time)


class McpCatalogEntry(SQLModel, table=True):
    """Tool groups (MCP servers, extensions) offered to clients, and who may use them."""
    __tablename__ = "mcp_catalog"
    group: str = Field(primary_key=True)
    label: str = Field(default="")
    admin_only: bool = Field(default=False)
    enabled: bool = Field(default=True)
    description: str = Field(default="")
    icon: str = Field(default="")
    settings_json: str = Field(default="[]")
    actions_json: str = Field(default="[]")
    updated_at: float = Field(default_factory=time.time)


class MiniAppCatalogEntry(SQLModel, table=True):
    """Mini-apps of the clients, with their visibility per profile."""
    __tablename__ = "miniapp_catalog"
    app_id: str = Field(primary_key=True)
    label: str = Field(default="")
    icon: str = Field(default="")
    enabled: bool = Field(default=True)
    admin_only: bool = Field(default=False)
    description: str = Field(default="")
    config_json: str = Field(default="{}")
    visibilite_json: str = Field(default="")          # {profile: bool}; empty = defaults
    allowed_profiles_json: str = Field(default="")    # profiles that may ever see it; empty = all
    allowed_users_json: str = Field(default="")       # users that may ever see it; empty = all
    updated_at: float = Field(default_factory=time.time)


class AppliedMigration(SQLModel, table=True):
    __tablename__ = "applied_migrations"
    id: str = Field(primary_key=True)
    applied_at: float = Field(default_factory=time.time)


class EmailSenderRule(SQLModel, table=True):
    """An address a user sends requests from (set by the user in the app's email settings)."""
    __tablename__ = "email_sender_rules"
    email: str = Field(primary_key=True)
    user_id: str = Field(index=True)
    label: str = Field(default="")
    enabled: bool = Field(default=True)
    updated_at: float = Field(default_factory=time.time)


class EmailMessageRecord(SQLModel, table=True):
    __tablename__ = "email_messages"
    id: str = Field(primary_key=True)
    user_id: str = Field(index=True)
    message_id: str = Field(default="", index=True)
    sender: str = Field(index=True)
    subject: str = Field(default="")
    data_json: str = Field(default="{}")
    status: str = Field(default="received", index=True)   # received, quarantined, processing, processed, ignored, error
    reply_status: str = Field(default="none", index=True)
    received_at: float = Field(default_factory=time.time, index=True)
    updated_at: float = Field(default_factory=time.time)


class EmailOutboxItem(SQLModel, table=True):
    """A mail for the connector to send."""
    __tablename__ = "email_outbox"
    id: str = Field(primary_key=True)
    user_id: str = Field(index=True)
    source_email_id: str = Field(default="", index=True)
    task_id: str = Field(default="")
    recipient: str
    subject: str = Field(default="")
    body: str = Field(default="")
    html: str = Field(default="")
    in_reply_to: str = Field(default="")
    references: str = Field(default="")
    status: str = Field(default="pending", index=True)
    attempts: int = Field(default=0)
    last_error: str = Field(default="")
    created_at: float = Field(default_factory=time.time, index=True)
    updated_at: float = Field(default_factory=time.time)
