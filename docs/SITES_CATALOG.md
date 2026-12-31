# Yggdrasil 站点与存储策略目录

> **由 `ygg docs sync` 自动生成，勿手改**。站点事实来自 `sites/*/manifest.yaml`，存储策略来自
> `src/yggdrasil/storage/policy.py`。修改后请运行 `ygg docs sync` 更新。

## 站点清单（共 16 个 `manifest.yaml`）

| site_id | mode | proxy_mode | pool | archetype | workers | requests_per_minute | 定时 actions | 周期 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `_template` | `lite` | `inherit` | `default` | `snapshot` | watch | 30 | - | - |
| `bangumi_rank` | `lite` | `inherit` | `daily_ranks` | `snapshot` | watch | 10 | `poll`（watch） | 86400s（1 天） |
| `barbell_medicine` | `full` | `inherit` | `corpus` | `document` | graph | 12 | - | - |
| `bilibili` | `full` | `direct` | `daily_ranks` | `snapshot` | watch | 10 | `poll_popular`（watch）<br>`poll_ranking`（watch） | 86400s（1 天）<br>86400s（1 天） |
| `core_econ` | `full` | `inherit` | `corpus` | `document` | graph | 12 | - | - |
| `douban_rank` | `full` | `direct` | `daily_ranks` | `snapshot` | watch | 6 | `poll_book`（watch）<br>`poll_movie`（watch） | 86400s（1 天）<br>86400s（1 天） |
| `github_trending` | `lite` | `inherit` | `daily_ranks` | `snapshot` | watch | 30 | `poll`（watch） | 21600s（6 小时） |
| `hackernews_ranks` | `full` | `inherit` | `daily_ranks` | `snapshot` | watch | 30 | `poll_top`（watch）<br>`poll_best`（watch） | 1800s（30 分钟）<br>7200s（2 小时） |
| `learning_scientists` | `full` | `inherit` | `corpus` | `document` | graph | 12 | - | - |
| `psyche` | `full` | `inherit` | `corpus` | `document` | graph | 12 | - | - |
| `steam` | `full` | `inherit` | `daily_ranks` | `snapshot` | watch | 20 | `poll_top_sellers`（watch）<br>`poll_specials`（watch） | 86400s（1 天）<br>86400s（1 天） |
| `target_dynamic_browser` | `full` | `inherit` | `test_targets` | `snapshot` | graph | 30 | - | - |
| `target_media_pipeline` | `full` | `inherit` | `test_targets` | `snapshot` | graph, media | 1000 | - | - |
| `target_paginated_api` | `full` | `inherit` | `test_targets` | `snapshot` | watch | 1000 | - | - |
| `target_static_html` | `lite` | `inherit` | `test_targets` | `snapshot` | graph | 1000 | - | - |
| `weread` | `full` | `direct` | `daily_ranks` | `snapshot` | watch | 12 | `poll_rising`（watch）<br>`poll_all`（watch） | 86400s（1 天）<br>86400s（1 天） |

## 三档存储生命周期策略（`StoragePolicy` 内置策略）

| 策略名 | hot_days（热库天数） | warm_days（温层天数） | cold_mode | 策略特性 | 默认绑定 schema_id |
| --- | --- | --- | --- | --- | --- |
| `daily_lossless` | 90 | - | `lossless_daily_plus_monthly_summary` | 冷层无损、保留冷明细、月度汇总、信号过滤=关 | `ranking.item` |
| `high_freq_decay` | 14 | 90 | `weekly_monthly_summary` | 温层后降采样、月度汇总、周汇总标记、信号过滤=关 | `metric.tick`, `ranking.intraday` |
| `text_archive` | 90 | - | `monthly_zstd_archive` | 冷层无损、信号过滤=关 | `article.item`, `comment.item` |

## 全局空间保护参数与策略解析顺序

- 默认策略：`daily_lossless`；解析优先级：`site_overrides` > `schema_overrides` > `schema_bindings` > `default_policy_name`。
- 普通快照 TTL：`normal_artifact_ttl_days = 14` 天。
- 诊断快照 TTL：`diagnostic_artifact_ttl_days = 60` 天（Watch 异常或 0 记录自动标记）。
- 快照体积配额：`artifact_max_bytes = 5368709120` 字节（5.00 GiB），超限仅按最旧优先淘汰 `normal`。
- 已成功任务 TTL：`succeeded_task_ttl_days = 30` 天（`dead_letter`/`retry_wait`/活跃任务保留）。
- 审计事件 TTL：`event_ttl_days = 90` 天。
