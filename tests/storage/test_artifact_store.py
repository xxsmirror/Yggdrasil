"""ArtifactStore tests — hashing, relative storage_uri, path traversal safety."""
from __future__ import annotations

import hashlib
from datetime import UTC

import pytest

from yggdrasil.contracts.artifact import Artifact
from yggdrasil.storage.artifact_store import ArtifactStore


def test_save_computes_hash_size_and_relative_uri(tmp_path) -> None:
    store = ArtifactStore(tmp_path)
    data = b"<html><body>hello</body></html>"
    art = store.save(
        "art1", "demo", "task1", data, "text/html",
        source_url="https://example.com", http_status=200,
    )

    assert art.content_hash == hashlib.sha256(data).hexdigest()
    assert art.byte_size == len(data)
    # Relative POSIX path: no drive letter, no leading slash, no backslashes.
    assert not art.storage_uri.startswith("/")
    assert "\\" not in art.storage_uri
    assert art.storage_uri.count("/") == 3
    assert art.storage_uri.split("/")[-1] == "art1.html"



def test_save_uses_extracted_fetched_at_date(tmp_path) -> None:
    from datetime import datetime

    store = ArtifactStore(tmp_path)
    ts = datetime(2026, 3, 15, 8, 30, tzinfo=UTC)
    art = store.save("art2", "news", "t", b"{}", "application/json", fetched_at=ts)
    assert art.storage_uri.startswith("news/2026-03-15/")
    assert art.storage_uri.endswith(".json")


def test_read_bytes_round_trips(tmp_path) -> None:
    store = ArtifactStore(tmp_path)
    data = b"\x00\x01binary\xff"
    art = store.save("art3", "site", "task", data, "application/octet-stream")
    assert store.read_bytes(art) == data


def test_read_bytes_rejects_path_traversal(tmp_path) -> None:
    from datetime import datetime

    store = ArtifactStore(tmp_path)
    evil = Artifact(
        artifact_id="x", site_id="s", task_id="t", content_type="text/html",
        content_hash="0" * 64, byte_size=0, storage_uri="../../etc/passwd",
        fetched_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    with pytest.raises(ValueError):
        store.read_bytes(evil)


def test_save_rejects_unsafe_site_id(tmp_path) -> None:
    store = ArtifactStore(tmp_path)
    with pytest.raises(ValueError):
        store.save("art4", "../escape", "task", b"x", "text/html")


def test_storage_uri_is_portable_no_drive_letter(tmp_path) -> None:
    store = ArtifactStore(tmp_path)
    art = store.save("art5", "demo", "task", b"abc", "text/html")
    assert ":" not in art.storage_uri
