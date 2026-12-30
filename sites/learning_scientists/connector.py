"""Thin action router for the Learning Scientists long-form corpus plugin."""

from __future__ import annotations

from typing import Any

from yggdrasil.contracts.plugin import PluginResult

from .article import fetch_article
from .crawl import crawl


def run(task: Any, ctx: Any) -> PluginResult:
    if task.action == "crawl":
        return crawl(task, ctx)
    if task.action == "fetch_article":
        return fetch_article(task, ctx)
    raise ValueError(f"unsupported action: {task.action}")
