"""ArtifactStore tests — hashing, relative storage_uri, path traversal safety."""
from __future__ import annotations

import hashlib
from datetime import UTC
from pathlib import Path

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


def test_sanitize_segment_escapes_colon_strips_dots_and_blocks_reserved_names(
    tmp_path,
) -> None:
    store = ArtifactStore(tmp_path)
    art = store.save("foo:bar.", " site:1 ", "task", b"abc", "text/html")
    assert art.artifact_id == "foo_bar"
    assert art.site_id == "site_1"
    assert ":" not in art.storage_uri
    assert art.storage_uri.startswith("site_1/")
    assert art.storage_uri.endswith("/foo_bar.html")

    for bad in ("CON", "con.txt", "NUL", "nul.tar.gz", "COM1", "LPT9", " aux "):
        with pytest.raises(ValueError):
            store.save(bad, "demo", "task", b"x", "text/html")
        with pytest.raises(ValueError):
            store.save("ok", bad, "task", b"x", "text/html")


def test_save_from_path_streams_without_read_bytes_and_moves_source(
    tmp_path, monkeypatch
) -> None:
    store = ArtifactStore(tmp_path / "store")
    payload = b"0123456789abcdef" * 62_500  # 1,000,000 bytes
    src = tmp_path / "incoming.part"
    src.write_bytes(payload)
    original_read_bytes = Path.read_bytes

    def _guarded_read_bytes(self: Path) -> bytes:
        raise AssertionError("save_from_path must stream chunks, not read_bytes()")

    monkeypatch.setattr(Path, "read_bytes", _guarded_read_bytes)
    art = store.save_from_path(
        src,
        artifact_id="big",
        site_id="site",
        task_id="task",
        content_type="application/pdf",
        move=True,
        chunk_size=64 * 1024,
    )
    monkeypatch.setattr(Path, "read_bytes", original_read_bytes)

    assert not src.exists(), "move=True consumes the source part file"
    assert art.content_hash == hashlib.sha256(payload).hexdigest()
    assert art.byte_size == len(payload)
    assert (store.root / art.storage_uri).read_bytes() == payload


def test_save_from_path_copy_mode_validates_expected_hash_and_size(tmp_path) -> None:
    store = ArtifactStore(tmp_path / "store")
    payload = b"copy-me" * 20_000
    src = tmp_path / "src.bin"
    src.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()

    art = store.save_from_path(
        src,
        artifact_id="copied",
        site_id="site",
        task_id="task",
        content_type="application/octet-stream",
        move=False,
        expected_sha256=digest,
        expected_size=len(payload),
    )
    assert src.exists(), "move=False keeps the source file"
    assert (store.root / art.storage_uri).read_bytes() == payload

    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        store.save_from_path(
            src,
            artifact_id="bad",
            site_id="site",
            task_id="task",
            content_type="application/octet-stream",
            expected_sha256="0" * 64,
        )
    with pytest.raises(ValueError, match="Size mismatch"):
        store.save_from_path(
            src,
            artifact_id="bad-size",
            site_id="site",
            task_id="task",
            content_type="application/octet-stream",
            expected_size=1,
        )
