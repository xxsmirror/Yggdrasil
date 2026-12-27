"""Transparent Zstd compression, PNG skip, fallback, and retention tests."""

from __future__ import annotations

import hashlib
import io
import sys
import types
from datetime import UTC, datetime
from pathlib import Path

import pytest

from yggdrasil.storage.artifact_store import (
    META_SUFFIX,
    ArtifactStore,
    is_compressible,
)

T0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


class _FakeZstdCompressor:
    def __init__(self, level: int = 3) -> None:
        self.level = level

    def compress(self, data: bytes) -> bytes:
        # Deterministic reversible stand-in with a fake zst header.
        return b"FAKEZST1" + data[::-1]


class _FakeZstdReader:
    def __init__(self, raw: bytes) -> None:
        self.raw = raw

    def __enter__(self) -> _FakeZstdReader:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self) -> bytes:
        assert self.raw.startswith(b"FAKEZST1")
        return self.raw[len(b"FAKEZST1") :][::-1]


class _FakeZstdDecompressor:
    def stream_reader(self, stream: io.BytesIO) -> _FakeZstdReader:
        return _FakeZstdReader(stream.read())


def _fake_zstd_module() -> types.ModuleType:
    mod = types.ModuleType("zstandard")
    mod.ZstdCompressor = _FakeZstdCompressor  # type: ignore[attr-defined]
    mod.ZstdDecompressor = _FakeZstdDecompressor  # type: ignore[attr-defined]
    return mod


def test_is_compressible_classification() -> None:
    assert is_compressible("text/html; charset=utf-8") is True
    assert is_compressible("application/json") is True
    assert is_compressible("application/xml") is True
    assert is_compressible("application/vnd.api+json") is True
    assert is_compressible("application/octet-stream", "txt") is True
    for ct, ext in [
        ("image/png", "png"),
        ("image/jpeg", "jpg"),
        ("image/webp", "webp"),
        ("video/mp4", "mp4"),
        ("application/zip", "zip"),
        ("application/gzip", "gz"),
        ("application/octet-stream", "zst"),
    ]:
        assert is_compressible(ct, ext) is False, (ct, ext)


def test_real_zstandard_html_json_roundtrip(tmp_path: Path) -> None:
    zstandard = pytest.importorskip("zstandard")
    store = ArtifactStore(tmp_path / "artifacts", compress=True)
    cases = [
        ("a-html", "text/html", b"<html><body>" + b"hello world " * 300 + b"</body></html>", ".html.zst"),
        ("a-json", "application/json", (b'{"items": [1, 2, 3], "name": "abc"}' * 100), ".json.zst"),
        ("a-xml", "application/xml", b"<root>" + b"<item>value</item>" * 200 + b"</root>", ".xml.zst"),
        ("a-txt", "text/plain", b"plain text line\n" * 300, ".txt.zst"),
    ]
    for art_id, mime, raw, suffix in cases:
        art = store.save(art_id, "demo", "task-1", raw, mime, fetched_at=T0)
        assert art.storage_uri.endswith(suffix)
        assert art.byte_size == len(raw)
        assert art.content_hash == hashlib.sha256(raw).hexdigest()

        on_disk = store.root.joinpath(*Path(art.storage_uri).parts)
        assert on_disk.is_file()
        disk_bytes = on_disk.read_bytes()
        assert disk_bytes[:4] == b"\x28\xb5\x2f\xfd"  # real Zstd magic number
        assert len(disk_bytes) < len(raw)
        assert store.read_bytes(art) == raw
        assert store.read_bytes(art.storage_uri) == raw

    # Reader does not need compress=True on its side; reading is auto-transparent.
    reader = ArtifactStore(tmp_path / "artifacts", compress=False)
    first_uri = sorted(p for p in store.root.rglob("*.zst"))[0]
    first_uri_str = first_uri.relative_to(store.root).as_posix()
    assert reader.read_bytes(first_uri_str) in [c[2] for c in cases]
    assert zstandard  # keep importorskip binding referenced explicitly


def test_simulated_zstandard_module_roundtrip_even_without_package(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setitem(sys.modules, "zstandard", _fake_zstd_module())
    store = ArtifactStore(tmp_path, compress=True)
    raw = b'{"hello": "world"}' * 50
    art = store.save("s1", "demo", "t1", raw, "application/json")
    assert art.storage_uri.endswith(".json.zst")
    assert store.read_bytes(art) == raw

    monkeypatch.setenv("YGG_ARTIFACT_COMPRESS", "1")
    store_env = ArtifactStore(tmp_path / "env")
    assert store_env.compress is True


def test_precompressed_binaries_skip_compression(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path, compress=True)
    samples = [
        ("p1", "image/png", "png", b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4),
        ("p2", "image/jpeg", "jpg", b"\xff\xd8\xff\xe0" + b"\x12" * 500),
        ("p3", "image/webp", "webp", b"RIFFxxxxWEBP" + b"\x34" * 500),
        ("p4", "video/mp4", "mp4", b"\x00\x00\x00\x20ftypmp42" + b"\x99" * 500),
        ("p5", "application/zip", "zip", b"PK\x03\x04" + b"\x77" * 500),
        ("p6", "application/gzip", "gz", b"\x1f\x8b\x08" + b"\x66" * 500),
        ("p7", "application/octet-stream", "zst", b"\x28\xb5\x2f\xfd" + b"\x55" * 500),
    ]
    for art_id, mime, ext, raw in samples:
        art = store.save(art_id, "demo", "t", raw, mime, ext=ext)
        assert not art.storage_uri.endswith(".zst") or ext == "zst"
        if ext != "zst":
            assert art.storage_uri.endswith(f".{ext}")
        on_disk = store.root.joinpath(*Path(art.storage_uri).parts)
        assert on_disk.read_bytes() == raw  # exact original bytes, no recompression
        if ext != "zst":
            assert store.read_bytes(art) == raw


def test_missing_zstandard_falls_back_and_zst_read_gives_clear_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # First create a real/fake .zst artifact so we can attempt reading it later.
    monkeypatch.setitem(sys.modules, "zstandard", _fake_zstd_module())
    writer = ArtifactStore(tmp_path, compress=True)
    zst_art = writer.save("z1", "demo", "t", b"compress me" * 20, "text/html")

    # Now simulate zstandard being completely absent from the environment.
    monkeypatch.setitem(sys.modules, "zstandard", None)
    store = ArtifactStore(tmp_path, compress=True)
    raw = b"<html>" + b"fallback body" * 100 + b"</html>"
    plain = store.save("p1", "demo", "t", raw, "text/html")
    assert plain.storage_uri.endswith(".html")
    assert not plain.storage_uri.endswith(".zst")
    assert store.read_bytes(plain) == raw
    assert store.get_retention_class(plain) == "normal"

    with pytest.raises(RuntimeError, match="zstandard"):
        store.read_bytes(zst_art)


def test_retention_class_sidecar_and_default(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "artifacts")
    normal = store.save("n1", "demo", "t", b"abc", "image/png")
    assert store.get_retention_class(normal) == "normal"

    target = store.root / normal.storage_uri
    sidecar = target.with_name(target.name + META_SUFFIX)
    assert not sidecar.exists(), "normal snapshots must not create sidecar files"

    assert store.set_retention_class(normal, "diagnostic") is True
    assert store.get_retention_class(normal) == "diagnostic"
    assert sidecar.is_file()
    # Fresh instance sees persisted retention class.
    assert ArtifactStore(store.root).get_retention_class(normal) == "diagnostic"

    assert store.set_retention_class(normal, "normal") is True
    assert not sidecar.exists()
    assert store.get_retention_class(normal) == "normal"

    with pytest.raises(ValueError):
        store.set_retention_class(normal, "invalid")
    assert store.set_retention_class("demo/missing.html", "diagnostic") is False
