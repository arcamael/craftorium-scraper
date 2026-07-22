"""Telethon client, batched sender resolution, and message → document mapping."""

import re
from datetime import timezone

from telethon import TelegramClient
from telethon.errors import RPCError
from telethon.tl.types import Channel, User

from craftorium import config

_HASHTAG_RE = re.compile(r"#\w+", re.UNICODE)


def make_client() -> TelegramClient:
    return TelegramClient(config.SESSION_NAME, config.API_ID, config.API_HASH)


def parse_hashtags(text: str) -> list[str]:
    """Extract hashtags, lowercased, de-duplicated in first-seen order."""
    if not text:
        return []
    seen: dict[str, None] = {}
    for tag in _HASHTAG_RE.findall(text):
        seen.setdefault(tag.lower(), None)
    return list(seen)


def extract_sender_info(sender, fallback_id) -> tuple:
    """(tg_id, username, display_name) from a resolved sender entity.

    Consolidates the logic previously duplicated in scraper.py and scrape_replies.py.
    """
    if isinstance(sender, User):
        username = f"@{sender.username}" if sender.username else ""
        display = " ".join(p for p in [sender.first_name, sender.last_name] if p)
        return sender.id, username, display
    if isinstance(sender, Channel):
        username = f"@{sender.username}" if sender.username else ""
        return sender.id, username, sender.title or ""
    return fallback_id or "", "", ""


class SenderResolver:
    """Resolves message senders with a warm participant cache to avoid per-message RPCs.

    ``warm()`` bulk-loads current group members once; ``resolve()`` serves from cache and
    falls back to a cached ``get_entity`` for ids not in the cache (e.g. users who left).
    """

    def __init__(self, client: TelegramClient):
        self.client = client
        self._cache: dict[int, tuple] = {}

    async def warm(self, entity) -> None:
        try:
            async for p in self.client.iter_participants(entity):
                self._cache[p.id] = extract_sender_info(p, p.id)
        except (RPCError, ValueError, TypeError):
            # Broadcast channels / restricted member lists: fall back to lazy resolve.
            pass

    async def resolve(self, sender_id) -> tuple:
        if not sender_id:
            return "", "", ""
        if sender_id in self._cache:
            return self._cache[sender_id]
        try:
            entity = await self.client.get_entity(sender_id)
            info = extract_sender_info(entity, sender_id)
        except (RPCError, ValueError, TypeError):
            info = (sender_id, "", "")
        self._cache[sender_id] = info
        return info


def message_link(group: dict, msg_id: int) -> str:
    username = (group.get("username") or "").lstrip("@")
    if username:
        return f"https://t.me/{username}/{msg_id}"
    # Private group: t.me/c/<internal_id>/<msg_id> (strip the -100 supergroup prefix).
    internal = str(group["_id"]).replace("-100", "", 1).lstrip("-")
    return f"https://t.me/c/{internal}/{msg_id}"


def build_message_doc(group: dict, msg, sender_info: tuple) -> dict:
    tg_id, username, display = sender_info
    date = msg.date.astimezone(timezone.utc) if msg.date else None
    return {
        "_id": f"{group['_id']}:{msg.id}",
        "group_id": group["_id"],
        "msg_id": msg.id,
        "sender_id": tg_id or None,
        "username": username,
        "display_name": display,
        "date": date,
        "text": msg.text or "",
        "reply_to_msg_id": msg.reply_to_msg_id,
        "hashtags": parse_hashtags(msg.text or ""),
        "tg_link": message_link(group, msg.id),
    }
