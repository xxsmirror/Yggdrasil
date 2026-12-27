# Yggdrasil 冷湖只读契约（供 Mimir：DuckDB + SQLite FTS5）

本文档定义下游搜索引擎 **Mimir** 只读消费 Yggdrasil 冷层 Parquet 湖与热层 SQLite 的稳定契约。
Mimir **只读**：不得修改 `lake/`、`manifest.json` 或 `records.db`。

## 1. 目录树

```text
<data_dir>/
  records.db                         # SQLite 热库（表 records / entity_latest；Mimir 只读）
  lake/
    manifest.json                    # 唯一权威清单与水位线（原子替换写入）
    records/schema_id=<sid>/year=<YYYY>/month=<MM>/part-<batch_id>.parquet   # 冷层明细 (Zstd)
    entities/schema_id=<sid>/site_id=<site_id>/entities.parquet              # 实体静态名片
    rollups/schema_id=<sid>/granularity=monthly/year=<YYYY>.parquet          # daily_lossless 月汇总
    rollups/schema_id=<sid>/granularity=daily/year=<YYYY>.parquet            # high_freq_decay 日汇总
```

## 2. `manifest.json` 格式

```json
{
  "format_version": 1,
  "updated_at": "2026-12-27T12:00:00+00:00",
  "watermarks": {
    "ranking.item": {
      "archived_before_utc": "2026-09-28T12:00:00+00:00",
      "batches": [
        {
          "batch_id": "20261227T120000Z-abcd1234",
          "path": "lake/records/schema_id=ranking.item/year=2026/month=08/part-20261227T120000Z-abcd1234.parquet",
          "rows": 120,
          "min_extracted_at": "2026-08-01T00:05:00+00:00",
          "max_extracted_at": "2026-08-31T23:55:00+00:00",
          "sha256": "<64-hex-sha256-of-file>",
          "tier": "cold",
          "granularity": "detail"
        }
      ]
    }
  },
  "rollups": [{"schema_id": "ranking.item", "path": "lake/rollups/schema_id=ranking.item/granularity=monthly/year=2026.parquet",
    "rows": 50, "min_extracted_at": "...", "max_extracted_at": "...", "sha256": "<64-hex>", "tier": "rollup", "granularity": "monthly"}]
}
```

关键不变量：
- 文件路径均为**相对 `<data_dir>` 的 POSIX 路径**，`<sid>` 即 `schema_id`（目录带 Hive `schema_id=` 前缀，Parquet 内亦含 `schema_id` 列）。
- **文件枚举必须读 `manifest.json` 的 `watermarks[sid].batches`，禁止直接 glob 目录**：崩溃中断遗留的未登记文件不属于已提交数据。
- 每个 `batches[]` 元素对应一个明细 Parquet 文件，`granularity` 恒为 `"detail"`，`tier` 恒为 `"cold"`；不同批次间 `record_id` 不重叠。
- `watermarks[sid].archived_before_utc`（记作 `W`，ISO-8601 UTC 字符串）单调不减，语义为严格半开区间上界。

## 3. 冷热无缝拼接（零遗漏、零重复）

- 冷层 Parquet 覆盖：`extracted_at <  W`（边界为**严格小于**）
- 热库 SQLite 覆盖：`extracted_at >= W`（边界为**大于等于**）
- 时间格式：SQLite `records.extracted_at` 是 UTC ISO-8601 字符串（带 `+00:00` 后缀，字典序即时间序）；Parquet `extracted_at` 是 `timestamp[us, tz=UTC]`。
- 无该 `schema_id` 水位线（未归档过）时：`W = None`，只扫 SQLite 热库。

伪代码（`W` 非空时）：

```python
import duckdb, sqlite3

manifest = load_json(f"{data_dir}/lake/manifest.json")
entry = manifest["watermarks"].get(schema_id)
wm = entry["archived_before_utc"] if entry else None
paths = [f"{data_dir}/{b['path']}" for b in (entry["batches"] if entry else [])]

# 冷层：DuckDB 只读本批清单内文件（关闭 hive_partitioning 避免目录列覆盖类型，schema_id 已在文件列中）
cold_sql = """
  SELECT * FROM read_parquet(?, hive_partitioning=false)
  WHERE extracted_at < CAST(? AS TIMESTAMPTZ) AND (? IS NULL OR site_id = ?)
"""
cold_rows = duckdb.connect().execute(
    cold_sql, [paths, wm, site_filter, site_filter]
).fetchall() if paths and wm else []

# 热层：SQLite 只读查询 records（若启用 FTS5，用记录键与热层 FTS 结果关联）
hot_lower = wm or "0001-01-01T00:00:00+00:00"  # 未归档过 schema 时全量读热库
hot_rows = sqlite3.connect(f"file:{data_dir}/records.db?mode=ro", uri=True).execute(
    "SELECT record_id, site_id, entity_key, data, extracted_at FROM records "
    "WHERE schema_id = ? AND extracted_at >= ? AND (? IS NULL OR site_id = ?)",
    (schema_id, hot_lower, site_filter, site_filter),
).fetchall()

rows = cold_rows + hot_rows   # 半开区间严格互补：< wm 与 >= wm 无交集、无缝隙
```

注意（`high_freq_decay` 降采样后）：`lake/records/` 仅保留 `[warm_cutoff, W)` 内的原始高频明细；
早于 `warm_cutoff`（默认 `now - 90d`，按完整 UTC 自然日）的明细已折叠进 `rollups`（`granularity="daily"`）并从明细删除。
查询超期粗粒度趋势时，Mimir 应读 `manifest["rollups"]` 中对应 `path` 的表，且不要与明细重复相加。

## 4. Parquet 精确列名与类型

通用元数据列（所有明细表前 9 列相同）：
`record_id: string`、`site_id: string`、`task_id: string`、`artifact_id: string (nullable)`、`schema_id: string`、`schema_version: string`、`entity_key: string`、`content_hash: string`、`extracted_at: timestamp[us, tz=UTC]`。

### 4.1 明细 `lake/records/`（`schema_id` 为 `ranking.item` 或 `ranking.intraday`）
在 9 个元数据列之后追加 10 个强类型提升列（排序键 `(site_id, board, entity_key, extracted_at)`）：
`board: string`、`rank: int64`、`title: string`、`url: string`、`metric_name: string`、`metric_value: float64`、`summary: string`、`tags: list<string>`、`extra_json: string`（剩余扩展字段的 JSON 对象字符串）。
其他通用 `schema_id`：9 个元数据列 + `data_json: string`（完整 `data` JSON，按 `(site_id, entity_key, extracted_at)` 排序）。

### 4.2 实体名片 `entities.parquet`（每个 `(schema_id, site_id)` 一文件，主键 `(site_id, schema_id, entity_key)` 去重）
`site_id: string`、`schema_id: string`、`entity_key: string`、`title: string`、`url: string`、`summary: string`、`tags: list<string>`、`first_seen_at: timestamp[us, tz=UTC]`、`last_seen_at: timestamp[us, tz=UTC]`。
静态文本取自 `last_seen_at`（或合并时较新一侧）的记录；`first_seen_at`/`last_seen_at` 为跨归档批次累计最小/最大观测时间。

### 4.3 月度汇总 `granularity=monthly`（分组键 `(site_id, board, entity_key, month)`，`month` 为 `"YYYY-MM"`）
`site_id: string`、`board: string`、`entity_key: string`、`month: string`、
`min_rank: int64`、`max_rank: int64`、`avg_rank: float64`、
`min_metric: float64`、`max_metric: float64`、`avg_metric: float64`、`first_metric: float64`、`last_metric: float64`、
`days_seen: int64`、`sample_count: int64`。

### 4.4 日度衰减汇总 `granularity=daily`（分组键 `(site_id, board, entity_key, day)`，`day` 为 `"YYYY-MM-DD"`）
`site_id: string`、`board: string`、`entity_key: string`、`day: string`、
`min_metric: float64`、`max_metric: float64`、`avg_metric: float64`、
`first_metric: float64`、`last_metric: float64`、`sample_count: int64`。

汇总口径：`min/max/avg` 均忽略 `NULL`；`first_metric`/`last_metric` 为组内按 `(extracted_at, record_id)` 排序后的首个/末个非 `NULL` `metric_value`（全 `NULL` 则为 `NULL`）；`days_seen` 为组内不同 UTC 日历日数量；`sample_count` 为组内原始明细行总数。
