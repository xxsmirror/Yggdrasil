"""Thin action router for the WeRead plugin."""

from .rank import poll_all, poll_rising


def run(task, ctx):
    if task.action == "poll_rising":
        return poll_rising(task, ctx)
    if task.action == "poll_all":
        return poll_all(task, ctx)
    raise ValueError(f"unsupported action: {task.action}")
