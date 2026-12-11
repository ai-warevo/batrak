"""The single auth gate for every Telegram update (`AGENTS.md` §3, FR-B1).

It sits on `Dispatcher.update.outer_middleware`, so it runs before any router match and
before the update is split into a message/callback event. That is why the event here is
the wrapping `aiogram.types.Update`: it has no `from_user` of its own, so the inner event
is unwrapped first. (Reading `getattr(event, "from_user", None)` directly would reject
*every* update, including the owner's.)
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import TelegramObject, Update
from aiogram.types.update import UpdateTypeLookupError

from notekeeper_bot.observability import record_update

log = logging.getLogger(__name__)


def sender_id(event: TelegramObject) -> int | None:
    """The user behind this update; `None` for channel posts, anonymous admins, no event."""
    if isinstance(event, Update):
        try:
            event = event.event
        except UpdateTypeLookupError:
            return None
    user = getattr(event, "from_user", None)
    return None if user is None else int(user.id)


class AuthMiddleware(BaseMiddleware):
    """Drop updates from anyone outside `TG_ALLOWED_USER_IDS`; never answer them."""

    def __init__(self, allowed_user_ids: set[int]) -> None:
        self._allowed = frozenset(allowed_user_ids)

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user_id = sender_id(event)
        if user_id is None or user_id not in self._allowed:
            # Silent on purpose: any reply confirms the bot exists. The rejected id is
            # not logged either — an INFO line would leak who tried. The counter is a
            # plain accepted/dropped tally, so it leaks nothing.
            record_update("dropped")
            return None
        record_update("accepted")
        return await handler(event, data)
