"""Documentation self-sync engine — derive docs from code facts (pure Python).

Generates ``docs/CLI_REFERENCE.md`` (reflected from the Typer command tree) and
``docs/SITES_CATALOG.md`` (scanned from ``sites/*/manifest.yaml`` plus
:mod:`yggdrasil.storage.policy`). Supports both write mode and drift-check mode
without importing any third-party library beyond Typer (already a core dep).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import typer
from typer.main import get_command

from yggdrasil.runtime.plugin_loader import load_manifest
from yggdrasil.storage.policy import StoragePolicy

CLI_REFERENCE_NAME = "CLI_REFERENCE.md"
SITES_CATALOG_NAME = "SITES_CATALOG.md"
AUTOGEN_NOTICE = "由 `ygg docs sync` 自动生成，勿手改"


@dataclass(frozen=True)
class DocSyncItem:
    """Result for one managed document; ``changed`` = disk differed from source."""

    path: Path
    changed: bool


def default_repo_root() -> Path:
    """Return the repository root (``src/yggdrasil/runtime/docs_sync.py`` -> parents[3])."""
    return Path(__file__).resolve().parents[3]


def default_docs_dir() -> Path:
    """Default documentation output directory (``<repo>/docs``)."""
    return default_repo_root() / "docs"


def _escape_cell(text: object) -> str:
    """Escape a Markdown table cell value deterministically."""
    value = "" if text is None else str(text)
    return value.replace("|", "\\|").replace("\r\n", "\n").replace("\n", "<br>").strip() or "-"


def _one_line(text: str | None) -> str:
    """Collapse a help string into a single tidy line for table cells."""
    return " ".join((text or "").split())


def _sort_option_flags(flags: list[str]) -> list[str]:
    """Put long ``--flag`` spellings first (alphabetical), then short ``-x`` ones."""
    return sorted(flags, key=lambda f: (0 if f.startswith("--") else 1, f))


def _format_default(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return f"`{value}`"
    if isinstance(value, Path):
        return f"`{value.as_posix()}`"
    text = str(value)
    return f"`{text}`" if text else "-"


def _collect_params(command: Any) -> tuple[list[list[str]], list[list[str]]]:
    """Return (argument_rows, option_rows) for a Click/Typer command object."""
    arg_rows: list[list[str]] = []
    opt_rows: list[list[str]] = []
    for param in getattr(command, "params", []) or []:
        kind = getattr(param, "param_type_name", "")
        help_text = getattr(param, "help", None) or ""
        required = "是" if getattr(param, "required", False) else "否"
        if kind == "argument":
            name = getattr(param, "metavar", None) or getattr(param, "name", "")
            arg_rows.append([f"`{name}`", required, _escape_cell(help_text)])
            continue
        opts = list(getattr(param, "opts", []) or [])
        opts += list(getattr(param, "secondary_opts", []) or [])
        flags = ", ".join(f"`{f}`" for f in _sort_option_flags(opts))
        default = _format_default(getattr(param, "default", None))
        opt_rows.append([flags, required, default, _escape_cell(help_text)])
    return arg_rows, opt_rows


def _render_command_section(command: Any, prog_path: str, level: int, lines: list[str]) -> None:
    """Append Markdown documentation for one command node and its subcommands."""
    prefix = "#" * level
    lines.append(f"{prefix} `{prog_path}`")
    lines.append("")
    help_text = (getattr(command, "help", None) or "").strip()
    if help_text:
        lines.append(help_text)
        lines.append("")

    subcommands: dict[str, Any] = dict(getattr(command, "commands", {}) or {})
    if subcommands:
        lines.append("| 子命令 | 说明 |")
        lines.append("| --- | --- |")
        for name in sorted(subcommands):
            summary = _one_line(
                getattr(subcommands[name], "short_help", None)
                or getattr(subcommands[name], "help", None)
            )
            lines.append(f"| [`{name}`](#{_anchor(prog_path + ' ' + name)}) | {_escape_cell(summary)} |")
        lines.append("")

    arg_rows, opt_rows = _collect_params(command)
    if arg_rows:
        lines.append("**位置参数（Arguments）**")
        lines.append("")
        lines.append("| 参数 | 必填 | 说明 |")
        lines.append("| --- | --- | --- |")
        for row in arg_rows:
            lines.append("| " + " | ".join(row) + " |")
        lines.append("")
    if opt_rows:
        lines.append("**选项（Options）**")
        lines.append("")
        lines.append("| 选项 | 必填 | 默认值 | 说明 |")
        lines.append("| --- | --- | --- | --- |")
        for row in opt_rows:
            lines.append("| " + " | ".join(row) + " |")
        lines.append("")

    for name in sorted(subcommands):
        _render_command_section(subcommands[name], f"{prog_path} {name}", level + 1, lines)


def _anchor(heading_text: str) -> str:
    """Approximate GitHub heading anchor for navigation links inside this file."""
    return heading_text.lower().replace(" ", "-").replace("`", "")


def render_cli_reference(app: typer.Typer | None = None) -> str:
    """Render ``CLI_REFERENCE.md`` from the Typer command tree (pure string)."""
    if app is None:
        from yggdrasil.runtime.cli import app as default_app

        app = default_app
    root = get_command(app)
    lines = [
        "# Yggdrasil CLI 命令参考",
        "",
        f"> **{AUTOGEN_NOTICE}**。修改命令、参数或帮助后，请运行 `ygg docs sync` 更新；",
        "> 在 CI / 测试收尾前可运行 `ygg docs sync --check` 检测文档是否滞后于代码。",
        "",
        "全局入口为 `ygg`（等价于 `python -m yggdrasil`）。下方按字母序列出全部命令树。",
        "",
    ]
    _render_command_section(root, "ygg", 2, lines)
    return "\n".join(lines).rstrip() + "\n"


def _format_interval(seconds: int) -> str:
    """Format schedule interval in seconds with a human-readable suffix."""
    if seconds % 86400 == 0:
        return f"{seconds}s（{seconds // 86400} 天）"
    if seconds % 3600 == 0:
        return f"{seconds}s（{seconds // 3600} 小时）"
    if seconds % 60 == 0:
        return f"{seconds}s（{seconds // 60} 分钟）"
    return f"{seconds}s"


def _policy_features(policy: Any) -> str:
    """Summarize RetentionPolicy flags into a short deterministic tag list."""
    tags: list[str] = []
    if getattr(policy, "lossless_cold", False):
        tags.append("冷层无损")
    if getattr(policy, "daily_detail_cold", False):
        tags.append("保留冷明细")
    if getattr(policy, "downsample_warm", False):
        tags.append("温层后降采样")
    if getattr(policy, "monthly_summary", False):
        tags.append("月度汇总")
    if getattr(policy, "weekly_summary", False):
        tags.append("周汇总标记")
    msf = getattr(policy, "min_signal_filter", None)
    tags.append(f"信号过滤={'开' if getattr(msf, 'enabled', False) else '关'}")
    return "、".join(tags)


def render_sites_catalog(
    sites_dir: str | Path,
    policy: StoragePolicy | None = None,
) -> str:
    """Render ``SITES_CATALOG.md`` from manifests and ``StoragePolicy`` facts."""
    sites_path = Path(sites_dir)
    pol = policy if policy is not None else StoragePolicy()
    manifests = []
    if sites_path.is_dir():
        for manifest_file in sorted(sites_path.glob("*/manifest.yaml")):
            site_name = manifest_file.parent.name
            manifests.append(load_manifest(sites_path, site_name))
    manifests.sort(key=lambda m: m.site_id)

    lines = [
        "# Yggdrasil 站点与存储策略目录",
        "",
        f"> **{AUTOGEN_NOTICE}**。站点事实来自 `sites/*/manifest.yaml`，存储策略来自",
        "> `src/yggdrasil/storage/policy.py`。修改后请运行 `ygg docs sync` 更新。",
        "",
        f"## 站点清单（共 {len(manifests)} 个 `manifest.yaml`）",
        "",
        "| site_id | mode | proxy_mode | pool | archetype | workers | requests_per_minute | 定时 actions | 周期 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for m in manifests:
        enabled_or_all = list(m.schedules)
        if enabled_or_all:
            actions = "<br>".join(
                f"`{s.action}`（{s.worker}）" + ("" if s.enabled else "（禁用）")
                for s in enabled_or_all
            )
            periods = "<br>".join(_format_interval(s.interval_seconds) for s in enabled_or_all)
        else:
            actions = "-"
            periods = "-"
        row = [
            f"`{m.site_id}`",
            f"`{m.mode}`",
            f"`{m.proxy_mode}`",
            f"`{m.pool}`",
            f"`{m.archetype_for()}`",
            _escape_cell(", ".join(m.workers)),
            str(m.rate_limit.requests_per_minute),
            actions,
            periods,
        ]
        lines.append("| " + " | ".join(row) + " |")

    lines += [
        "",
        "## 三档存储生命周期策略（`StoragePolicy` 内置策略）",
        "",
        "| 策略名 | hot_days（热库天数） | warm_days（温层天数） | cold_mode | 策略特性 | 默认绑定 schema_id |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for name, item in sorted(pol.policies.items()):
        bound = sorted(sid for sid, pname in pol.schema_bindings.items() if pname == name)
        row = [
            f"`{name}`",
            str(item.hot_days),
            "-" if item.warm_days is None else str(item.warm_days),
            f"`{item.cold_mode}`",
            _escape_cell(_policy_features(item)),
            _escape_cell(", ".join(f"`{s}`" for s in bound)) if bound else "-",
        ]
        lines.append("| " + " | ".join(row) + " |")

    gib = pol.artifact_max_bytes / (1024**3)
    lines += [
        "",
        "## 全局空间保护参数与策略解析顺序",
        "",
        f"- 默认策略：`{pol.default_policy_name}`；解析优先级：`site_overrides` > `schema_overrides` > `schema_bindings` > `default_policy_name`。",
        f"- 普通快照 TTL：`normal_artifact_ttl_days = {pol.normal_artifact_ttl_days}` 天。",
        f"- 诊断快照 TTL：`diagnostic_artifact_ttl_days = {pol.diagnostic_artifact_ttl_days}` 天（Watch 异常或 0 记录自动标记）。",
        f"- 快照体积配额：`artifact_max_bytes = {pol.artifact_max_bytes}` 字节（{gib:.2f} GiB），超限仅按最旧优先淘汰 `normal`。",
        f"- 已成功任务 TTL：`succeeded_task_ttl_days = {pol.succeeded_task_ttl_days}` 天（`dead_letter`/`retry_wait`/活跃任务保留）。",
        f"- 审计事件 TTL：`event_ttl_days = {pol.event_ttl_days}` 天。",
        "",
    ]
    return "\n".join(lines)


def sync_documents(
    *,
    docs_dir: str | Path | None = None,
    sites_dir: str | Path | None = None,
    policy: StoragePolicy | None = None,
    app: typer.Typer | None = None,
    check: bool = False,
) -> list[DocSyncItem]:
    """Sync (or verify) generated docs against code facts.

    Returns one :class:`DocSyncItem` per file; ``changed=True`` means the file on
    disk did not match the freshly generated content (in write mode it has just
    been rewritten; in ``check=True`` mode nothing is written).
    """
    target_docs = Path(docs_dir) if docs_dir is not None else default_docs_dir()
    target_sites = Path(sites_dir) if sites_dir is not None else default_repo_root() / "sites"

    expected = {
        target_docs / CLI_REFERENCE_NAME: render_cli_reference(app),
        target_docs / SITES_CATALOG_NAME: render_sites_catalog(target_sites, policy),
    }
    results: list[DocSyncItem] = []
    if not check:
        target_docs.mkdir(parents=True, exist_ok=True)

    for path, content in expected.items():
        current = path.read_text(encoding="utf-8") if path.is_file() else None
        differed = current != content
        if not check and differed:
            path.write_text(content, encoding="utf-8", newline="\n")
        results.append(DocSyncItem(path=path, changed=differed))
    return results
