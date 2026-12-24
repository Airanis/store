"""A conversation several people write in: who wrote what, and two people writing at the same time.

Clients send whole conversations. Alone, the newest copy wins; shared, that would lose what someone else wrote
meanwhile. A client therefore says which copy its own comes from (`base`, the `updatedAt` it read): when the store has
moved on since, what both sides added is kept, the store's first (`merge`).
"""
from __future__ import annotations

from collections import Counter

# What belongs to the owner's own way of keeping the conversation: a member's copy never changes it.
OWNER_FIELDS = ("projectId", "pinned", "archived", "createdAt", "origin", "miniapp")


PAGE = "page:"          # before the id of a page (artifact) an answer shows, among its files


def _files(message: dict) -> tuple:
    """What the message gives access to, in its author's account: a copy that names something else is not theirs."""
    found = [str(c.get("attachment") or "") for c in message.get("creations") or [] if isinstance(c, dict)]
    for w in message.get("widgets") or []:
        if isinstance(w, dict) and w.get("type") == "artifact" and isinstance(w.get("data"), dict) and w["data"].get("id"):
            found.append(PAGE + str(w["data"]["id"]))
    return tuple(sorted(found))


def _key(message: dict, owner: str) -> tuple:
    return message.get("role"), message.get("authorId") or owner, str(message.get("content") or "")


def messages_of(data: dict) -> list[dict]:
    found = data.get("messages")
    return [m for m in found if isinstance(m, dict)] if isinstance(found, list) else []


def stamp(existing: dict, incoming: dict, owner: str, writer: str, writer_name: str) -> None:
    """Signs what [writer] brings (answers too: they are made with the writer's account, and so are their files).
    A message already there keeps its author; nobody signs a new one with someone else's name."""
    known: dict[tuple, dict] = {}
    for m in messages_of(existing):
        for text in {str(m.get("content") or ""), *(str(v) for v in m.get("versions") or [])}:
            known[(m.get("role"), m.get("authorId") or owner, text, _files(m))] = m
    for m in messages_of(incoming):
        author = m.get("authorId") or owner
        old = known.get((*_key(m, owner), _files(m)))
        if old is not None:
            name = old.get("authorName")
        elif author == writer == owner and not m.get("authorId"):
            continue                                    # the owner's own messages need no signature
        else:
            author, name = writer, writer_name
        m["authorId"] = author
        if name:
            m["authorName"] = name
        else:
            m.pop("authorName", None)


def merge(stored: dict, incoming: dict, owner: str) -> dict:
    """[incoming] was made from an older copy than [stored]: the messages both have, then those the store received
    meanwhile, then those only [incoming] has."""
    ours, theirs = messages_of(stored), messages_of(incoming)
    common = 0
    while common < min(len(ours), len(theirs)) and _key(ours[common], owner) == _key(theirs[common], owner):
        common += 1
    already = Counter(_key(m, owner) for m in ours[common:])
    added = []
    for m in theirs[common:]:
        if already[_key(m, owner)] > 0:
            already[_key(m, owner)] -= 1
        else:
            added.append(m)
    # For the messages both have, the incoming copy: it may hold a pin put meanwhile.
    return {**incoming, "messages": theirs[:common] + ours[common:] + added}


def account_of(conversation: dict, attachment: str, owner: str) -> str | None:
    """The account holding a file shown in the conversation: that of the person whose message made it."""
    for m in messages_of(conversation):
        if attachment and attachment in _files(m):
            return m.get("authorId") or owner
    return None
