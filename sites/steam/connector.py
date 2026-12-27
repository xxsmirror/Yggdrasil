"""Thin action router for the Steam plugin."""

from __future__ import annotations

from .rank import poll_specials, poll_top_sellers

_ACTIONS = {
    "poll_top_sellers": poll_top_sellers,
    "poll_specials": poll_specials,
}


def run(task, ctx):
    handler = _ACTIONS.get(task.action)
    if handler is None:
        raise ValueError(f"unsupported action: {task.action}")
    return handler(task, ctx)
