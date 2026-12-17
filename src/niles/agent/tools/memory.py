# SPDX-License-Identifier: AGPL-3.0-only
"""Memory tools: remember and recall."""

import time

from . import ToolContext, register_tool

_NO_USER_ERROR = {"error": "Kein Benutzer identifiziert."}


@register_tool("remember")
async def handle_remember(args: dict, chat_id: str, ctx: ToolContext) -> dict:
    if ctx.user_id is None:
        return _NO_USER_ERROR
    present, previous = await ctx.memory.get_with_presence(ctx.user_id, args["key"])
    ctx.pending_confirmations[chat_id] = {
        "action": "remember",
        "owner_id": ctx.user_id,
        "params": {
            "user_id": ctx.user_id,
            "key": args["key"],
            "value": args["value"],
            "present": present,
            "previous": previous,
        },
        "expires_at": time.monotonic() + 300,
    }
    old = "Bisher: " + str(previous) + "\n" if present else ""
    return {
        "confirm": f"Soll ich das speichern?\nSchlüssel: {args['key']}\n{old}Neu: {args['value']}\n\nAntworte mit ja oder nein."
    }


@register_tool("recall")
async def handle_recall(args: dict, chat_id: str, ctx: ToolContext) -> dict:
    if ctx.user_id is None:
        return _NO_USER_ERROR
    value = await ctx.memory.get(ctx.user_id, args["key"])
    if value is not None:
        return {"key": args["key"], "value": value}
    return {"error": f"Nichts gespeichert unter '{args['key']}'"}
