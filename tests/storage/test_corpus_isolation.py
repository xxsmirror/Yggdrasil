"""Slice 11A isolation tests: .ygg_data vs .ygg_corpus and article.item policy."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from yggdrasil.contracts.record import Record
from yggdrasil.storage.policy import (
    DEFAULT_SCHEMA_BINDINGS,
    POLICY_TEXT_ARCHIVE,
    StoragePolicy,
)
from yggdrasil.storage.record_store import RecordStore

REPO_ROOT = Path(__file__).resolve().parents[2]
T0 = datetime(2026, 12, 30, 8, 0, tzinfo=UTC)


def _article_record(record_id: str, title: str, *, url: str) -> Record:
    data = {
        "title": title,
        "url": url,
        "content_markdown": f"# {title}\n\nBody text for {title}.",
        "domain_tag": "finance_econ",
        "author": None,
        "published_at": "2026-01-15",
        "section_path": ["Unit 1"],
        "lang": "en",
        "word_count": 5,
        "extra": {"source": "corpus"},
    }
    digest = hashlib.sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return Record(
        record_id=record_id,
        site_id="core_econ",
        task_id=f"task-{record_id}",
        artifact_id=None,
        schema_id="article.item",
        schema_version="1.0",
        entity_key="article:https://www.core-econ.org/the-economy/unit-1",
        content_hash=digest,
        data=data,
        extracted_at=T0,
    )


def _sqlite_counts(db_path: Path) -> tuple[int, int, list[str]]:
    conn = sqlite3.connect(str(db_path))
    try:
        records = conn.execute("SELECT COUNT(*) FROM records").fetchone()[0]
        anchors = conn.execute("SELECT COUNT(*) FROM entity_latest").fetchone()[0]
        record_ids = [
            str(row[0])
            for row in conn.execute("SELECT record_id FROM records ORDER BY record_id")
        ]
    finally:
        conn.close()
    return int(records), int(anchors), record_ids


def test_article_item_binds_text_archive_policy() -> None:
    assert DEFAULT_SCHEMA_BINDINGS["article.item"] == POLICY_TEXT_ARCHIVE
    policy = StoragePolicy().resolve(schema_id="article.item")
    assert policy.name == "text_archive"
    assert policy.cold_mode == "monthly_zstd_archive"
    assert policy.lossless_cold is True


def test_ygg_data_and_ygg_corpus_records_and_entity_latest_isolated(
    tmp_path: Path,
) -> None:
    daily_dir = tmp_path / ".ygg_data"
    corpus_dir = tmp_path / ".ygg_corpus"
    daily_dir.mkdir()
    corpus_dir.mkdir()

    daily_store = RecordStore(daily_dir / "records.db")
    corpus_store = RecordStore(corpus_dir / "records.db")
    try:
        url = "https://www.core-econ.org/the-economy/unit-1"
        daily_rec = _article_record("daily-1", "Daily Copy", url=url)
        corpus_rec = _article_record("corpus-1", "Corpus Copy", url=url)
        daily_store.save(daily_rec)
        corpus_store.save(corpus_rec)

        daily_latest = daily_store.latest("core_econ", daily_rec.entity_key)
        corpus_latest = corpus_store.latest("core_econ", corpus_rec.entity_key)
        assert daily_latest is not None and daily_latest.record_id == "daily-1"
        assert corpus_latest is not None and corpus_latest.record_id == "corpus-1"
        assert daily_latest.data["title"] == "Daily Copy"
        assert corpus_latest.data["title"] == "Corpus Copy"

        daily_anchor = daily_store.latest_anchor("core_econ", daily_rec.entity_key)
        corpus_anchor = corpus_store.latest_anchor(
            "core_econ", corpus_rec.entity_key, schema_id="article.item"
        )
        assert daily_anchor is not None and daily_anchor.record_id == "daily-1"
        assert corpus_anchor is not None and corpus_anchor.record_id == "corpus-1"
        assert daily_anchor.content_hash == daily_rec.content_hash
        assert corpus_anchor.content_hash == corpus_rec.content_hash

        assert len(daily_store.list_by_site("core_econ")) == 1
        assert len(corpus_store.list_by_site("core_econ")) == 1
        assert len(daily_store.list_entity_latest(site_id="core_econ")) == 1
        assert len(corpus_store.list_entity_latest(site_id="core_econ")) == 1
    finally:
        daily_store.close()
        corpus_store.close()

    assert _sqlite_counts(daily_dir / "records.db") == (1, 1, ["daily-1"])
    assert _sqlite_counts(corpus_dir / "records.db") == (1, 1, ["corpus-1"])
    assert not (daily_dir / "tasks.db").exists()
    assert not (corpus_dir / "tasks.db").exists()


def test_run_corpus_script_is_bom_and_pins_corpus_dir() -> None:
    script_path = REPO_ROOT / "scripts" / "run_corpus.ps1"
    raw = script_path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    for needle in (
        ".ygg_corpus",
        "YGG_DATA_DIR",
        "YGG_HTTP_PROXY",
        "未配置代理",
        "-Site",
        "-Action",
        "-Limit",
        "-Concurrency",
        "-Stats",
        "storage",
        "stats",
        "enqueue",
        "-m",
        "yggdrasil",
    ):
        assert needle in text, f"run_corpus.ps1 missing {needle!r}"
    assert "http://127.0.0.1:7897" not in text
