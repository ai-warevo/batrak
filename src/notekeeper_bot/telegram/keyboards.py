"""Inline buttons for the destructive-tool review gate (task 016 payload contract)."""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

APPROVE_LABEL = "✅ Approve"
REVISE_LABEL = "✏️ Request Changes"
CANCEL_LABEL = "❌ Cancel"

PREFIX = "rv:"
ACTIONS = frozenset({"approve", "revise", "cancel"})
# Telegram rejects a callback query whose `data` exceeds 64 UTF-8 bytes.
CALLBACK_BYTES = 64


def callback_data(review_id: str, action: str) -> str:
    """`rv:<32-hex review_id>:<action>` — 43 bytes for the documented id."""
    return f"{PREFIX}{review_id}:{action}"


def review_keyboard(review_id: str) -> InlineKeyboardMarkup:
    """One row, in the documented order: approve, revise, cancel."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=APPROVE_LABEL, callback_data=callback_data(review_id, "approve")
                ),
                InlineKeyboardButton(
                    text=REVISE_LABEL, callback_data=callback_data(review_id, "revise")
                ),
                InlineKeyboardButton(
                    text=CANCEL_LABEL, callback_data=callback_data(review_id, "cancel")
                ),
            ]
        ]
    )


def parse_callback(data: str) -> tuple[str, str] | None:
    """Split `rv:<id>:<action>`; `None` for a foreign prefix or an unknown action."""
    if not data.startswith(PREFIX):
        return None
    parts = data.split(":", 2)
    if len(parts) != 3:
        return None
    _, review_id, action = parts
    if not review_id or action not in ACTIONS:
        return None
    return review_id, action
