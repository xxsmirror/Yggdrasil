"""Minimal session / credential injection abstraction.

Credentials are read ONLY from environment variables or from an
externally injected mapping / file path. No sensitive file is ever written
into the source tree, per ``docs/rules/40-security.md``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

# Environment variables consulted for ambient session material.
ENV_COOKIES = "YGG_SESSION_COOKIES"
ENV_AUTH_TOKEN = "YGG_AUTH_TOKEN"
ENV_AUTH_HEADER = "YGG_AUTH_HEADER"  # e.g. "Authorization"


class CredentialProvider:
    """Supplies request headers / cookies from injectable, non-hardcoded sources.

    Precedence: explicit ``headers``/``cookies`` mapping > environment variables.
    """

    def __init__(
        self,
        *,
        headers: Mapping[str, str] | None = None,
        cookies: Mapping[str, str] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._explicit_headers = dict(headers or {})
        self._explicit_cookies = dict(cookies or {})
        self._env: Mapping[str, str] = env if env is not None else os.environ

    @classmethod
    def from_env(cls) -> CredentialProvider:
        """Build a provider reading ambient credentials from the environment."""
        return cls()

    @classmethod
    def from_file(cls, path: str) -> CredentialProvider:
        """Load a simple ``key: value`` credential file (UTF-8, no secrets committed).

        Only the file *path* is supplied by the caller; the provider never
        embeds credential contents. The file is expected to contain
        ``header: value`` lines (optionally a ``[cookies]`` section).
        """
        headers: dict[str, str] = {}
        cookies: dict[str, str] = {}
        section = "headers"
        with open(path, encoding="utf-8") as handle:
            for raw in handle:
                line = raw.split("#", 1)[0].strip()
                if not line:
                    continue
                if line.lower() == "[cookies]":
                    section = "cookies"
                    continue
                if ":" not in line:
                    continue
                key, _, value = line.partition(":")
                key, value = key.strip(), value.strip()
                if section == "cookies":
                    cookies[key] = value
                else:
                    headers[key] = value
        return cls(headers=headers, cookies=cookies)

    def _ambient_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        token = self._env.get(ENV_AUTH_TOKEN)
        if token:
            header_name = self._env.get(ENV_AUTH_HEADER, "Authorization")
            headers[header_name] = token
        return headers

    def auth_headers(self) -> dict[str, str]:
        """Return merged request headers (explicit wins over ambient)."""
        merged = self._ambient_headers()
        merged.update(self._explicit_headers)
        return merged

    def cookies(self) -> dict[str, str]:
        """Return merged cookies (explicit wins over ambient env JSON)."""
        merged: dict[str, str] = {}
        raw_cookies = self._env.get(ENV_COOKIES)
        if raw_cookies:
            import json

            try:
                parsed = json.loads(raw_cookies)
                if isinstance(parsed, dict):
                    merged.update({str(k): str(v) for k, v in parsed.items()})
            except (ValueError, TypeError):
                pass
        merged.update(self._explicit_cookies)
        return merged

    def as_headers(self) -> dict[str, Any]:
        """Convenience: headers suitable for direct httpx request construction."""
        out: dict[str, Any] = dict(self.auth_headers())
        return out
