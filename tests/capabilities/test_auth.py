"""Offline tests for the credential provider (env + injected dict/file)."""

from __future__ import annotations

import json

from yggdrasil.capabilities.auth import CredentialProvider


def test_explicit_headers_win() -> None:
    provider = CredentialProvider(headers={"Authorization": "Bearer x"})
    assert provider.auth_headers() == {"Authorization": "Bearer x"}


def test_ambient_token_from_env() -> None:
    provider = CredentialProvider(
        env={"YGG_AUTH_TOKEN": "tok-123", "YGG_AUTH_HEADER": "X-Api-Key"}
    )
    headers = provider.auth_headers()
    assert headers == {"X-Api-Key": "tok-123"}


def test_cookies_from_env_json() -> None:
    provider = CredentialProvider(
        env={"YGG_SESSION_COOKIES": json.dumps({"sid": "abc", "uid": "7"})}
    )
    assert provider.cookies() == {"sid": "abc", "uid": "7"}


def test_explicit_cookies_override_env() -> None:
    provider = CredentialProvider(
        cookies={"sid": "override"},
        env={"YGG_SESSION_COOKIES": json.dumps({"sid": "env"})},
    )
    assert provider.cookies() == {"sid": "override"}


def test_from_file_loads_sections(tmp_path) -> None:
    cred_file = tmp_path / "creds.txt"
    cred_file.write_text(
        "Authorization: Bearer file-token\n"
        "[cookies]\n"
        "session: xyz\n",
        encoding="utf-8",
    )
    provider = CredentialProvider.from_file(str(cred_file))
    assert provider.auth_headers() == {"Authorization": "Bearer file-token"}
    assert provider.cookies() == {"session": "xyz"}


def test_no_secrets_hardcoded_default() -> None:
    provider = CredentialProvider(env={})
    assert provider.auth_headers() == {}
    assert provider.cookies() == {}
