# Yggdrasil CLI 命令参考

> **由 `ygg docs sync` 自动生成，勿手改**。修改命令、参数或帮助后，请运行 `ygg docs sync` 更新；
> 在 CI / 测试收尾前可运行 `ygg docs sync --check` 检测文档是否滞后于代码。

全局入口为 `ygg`（等价于 `python -m yggdrasil`）。下方按字母序列出全部命令树。

## `ygg`

Yggdrasil — local-first modular web data acquisition infrastructure.

| 子命令 | 说明 |
| --- | --- |
| [`docs`](#ygg-docs) | Auto-generated documentation from code facts. |
| [`enqueue`](#ygg-enqueue) | Enqueue a work order into the task ledger. |
| [`run`](#ygg-run) | Run a worker consuming tasks from the ledger. |
| [`schedule`](#ygg-schedule) | Periodic task dispatch. |
| [`site`](#ygg-site) | Inspect and scaffold site plugins. |
| [`status`](#ygg-status) | Show task status stats, total records, and the last 5 events. |
| [`storage`](#ygg-storage) | Storage stats and lifecycle GC. |
| [`tasks`](#ygg-tasks) | Controlled task queue maintenance. |
| [`ui`](#ygg-ui) | Start the local web console with built-in scheduled collection (needs [ui]). |

**选项（Options）**

| 选项 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `--data-dir` | 否 | - | Runtime data directory. |
| `--sites-dir` | 否 | - | Site plugins directory. |
| `--install-completion` | 否 | - | Install completion for the current shell. |
| `--show-completion` | 否 | - | Show completion for the current shell, to copy it or customize the installation. |

### `ygg docs`

Auto-generated documentation from code facts.

| 子命令 | 说明 |
| --- | --- |
| [`sync`](#ygg-docs-sync) | Generate docs/CLI_REFERENCE.md and docs/SITES_CATALOG.md from code facts. |

#### `ygg docs sync`

Generate docs/CLI_REFERENCE.md and docs/SITES_CATALOG.md from code facts.

**选项（Options）**

| 选项 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `--check` | 否 | `False` | Verify docs match code facts without writing; exit 1 on drift. |
| `--docs-dir` | 否 | - | Output docs directory (default: repository docs/). |

### `ygg enqueue`

Enqueue a work order into the task ledger.

**位置参数（Arguments）**

| 参数 | 必填 | 说明 |
| --- | --- | --- |
| `site_id` | 是 | Target site plugin id. |

**选项（Options）**

| 选项 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `--worker` | 是 | - | watch \| graph \| media |
| `--action` | 是 | - | Site-defined action name. |
| `--url` | 否 | - | Target URL. |
| `--key` | 否 | - | Idempotency key. |
| `--params-json`, `--payload-json` | 否 | - | JSON object stored as task.params, e.g. '{"limit": 5}'. |
| `--priority` | 否 | `50` | - |

### `ygg run`

Run a worker consuming tasks from the ledger.

**选项（Options）**

| 选项 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `--worker` | 是 | - | watch \| graph \| media |
| `--site` | 否 | - | Only claim tasks for this site_id. |
| `--once` | 否 | `False` | Process a single task then exit. |
| `--max-tasks` | 否 | `1000` | Stop after N tasks. |
| `--concurrency`, `-c` | 否 | `1` | Number of worker threads (per-site limits are shared). |

### `ygg schedule`

Periodic task dispatch.

| 子命令 | 说明 |
| --- | --- |
| [`run`](#ygg-schedule-run) | Scan site manifests and dispatch scheduled tasks into the ledger. Combine with ``ygg run --worker <watch\|graph\|media>`` to actually execute the dispatched tasks: run this scheduler in one process (or cron) and a worker in another; they coordinate purely through the TaskStore ledger. |

#### `ygg schedule run`

Scan site manifests and dispatch scheduled tasks into the ledger.

Combine with ``ygg run --worker <watch|graph|media>`` to actually execute the
dispatched tasks: run this scheduler in one process (or cron) and a worker
in another; they coordinate purely through the TaskStore ledger.

**选项（Options）**

| 选项 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `--once` | 否 | `False` | Run a single tick then exit. |
| `--max-ticks` | 否 | `1` | Run N ticks then exit. |
| `--poll-interval` | 否 | `5.0` | Seconds between ticks. |

### `ygg site`

Inspect and scaffold site plugins.

| 子命令 | 说明 |
| --- | --- |
| [`list`](#ygg-site-list) | List all valid site plugins (mode, workers, capabilities). |
| [`new`](#ygg-site-new) | Scaffold a compliant site plugin under ``sites/<site_id>/``. |
| [`test`](#ygg-site-test) | Test one site action immediately without touching the production task queue. |

#### `ygg site list`

List all valid site plugins (mode, workers, capabilities).

#### `ygg site new`

Scaffold a compliant site plugin under ``sites/<site_id>/``.

**位置参数（Arguments）**

| 参数 | 必填 | 说明 |
| --- | --- | --- |
| `site_id` | 是 | Target site plugin id (alnum, '_', '-'). |

**选项（Options）**

| 选项 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `--mode` | 否 | `lite` | lite \| full |
| `--worker` | 否 | `graph` | graph \| watch \| media |
| `--force` | 否 | `False` | Overwrite an existing site dir. |

#### `ygg site test`

Test one site action immediately without touching the production task queue.

**位置参数（Arguments）**

| 参数 | 必填 | 说明 |
| --- | --- | --- |
| `site_id` | 是 | Target site plugin id. |
| `action` | 否 | Action name (shorthand for --action). |

**选项（Options）**

| 选项 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `--action`, `-a` | 否 | - | Site-defined action name. |
| `--save-debug` | 否 | `False` | Write a JSON debug report. |

### `ygg status`

Show task status stats, total records, and the last 5 events.

### `ygg storage`

Storage stats and lifecycle GC.

| 子命令 | 说明 |
| --- | --- |
| [`archive`](#ygg-storage-archive) | Two-phase atomic archive of hot records into Parquet (Zstd) + entity cards. |
| [`gc`](#ygg-storage-gc) | Run snapshot TTL/quota eviction and DB row TTL cleanup. |
| [`rollup`](#ygg-storage-rollup) | Roll up cold lake detail into monthly / daily summary Parquet tables. |
| [`stats`](#ygg-storage-stats) | Print disk usage, SQLite table rows, and record distributions per layer. |

#### `ygg storage archive`

Two-phase atomic archive of hot records into Parquet (Zstd) + entity cards.

**选项（Options）**

| 选项 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `--dry-run` | 否 | `False` | Preview archive without writing Parquet or deleting rows. |
| `--older-than-days` | 否 | - | Override policy hot_days cutoff. |
| `--schema` | 否 | - | Only archive this schema_id. |

#### `ygg storage gc`

Run snapshot TTL/quota eviction and DB row TTL cleanup.

**选项（Options）**

| 选项 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `--dry-run` | 否 | `False` | Preview reclamation without deleting anything. |

#### `ygg storage rollup`

Roll up cold lake detail into monthly / daily summary Parquet tables.

**选项（Options）**

| 选项 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `--dry-run` | 否 | `False` | Preview rollup without writing or pruning Parquet. |
| `--schema` | 否 | - | Only roll up this schema_id. |

#### `ygg storage stats`

Print disk usage, SQLite table rows, and record distributions per layer.

### `ygg tasks`

Controlled task queue maintenance.

| 子命令 | 说明 |
| --- | --- |
| [`purge`](#ygg-tasks-purge) | Preview or delete matching tasks (dry-run by default; pass --apply). |

#### `ygg tasks purge`

Preview or delete matching tasks (dry-run by default; pass --apply).

**选项（Options）**

| 选项 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `--status` | 否 | - | Only tasks with this status (e.g. pending). |
| `--worker` | 否 | - | Only tasks for this worker_type (e.g. graph). |
| `--action` | 否 | - | Only tasks with this action (e.g. fetch_entity). |
| `--site` | 否 | - | Only tasks for this site_id. |
| `--apply` | 否 | `False` | Actually delete matching tasks (default is dry-run preview only). |
| `--all` | 否 | `False` | Explicitly confirm an unfiltered purge of ALL tasks (requires --apply). |

### `ygg ui`

Start the local web console with built-in scheduled collection (needs [ui]).

**选项（Options）**

| 选项 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `--host` | 否 | `127.0.0.1` | Bind address (keep loopback 127.0.0.1 for local use). |
| `--port` | 否 | `8765` | Local HTTP port. |
| `--no-browser` | 否 | `False` | Do not automatically open the browser. |
