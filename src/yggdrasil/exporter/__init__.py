"""Exporter layer: build-time packager for standalone commercial delivery.

This layer is a build-time tool only — it MUST NOT be imported by
``contracts`` / ``capabilities`` / ``storage`` / ``runtime`` or ``sites``
(per ``docs/rules/10-architecture.md``). The CLI entry point is exposed as
``ygg-export`` and ``python -m yggdrasil.exporter``.
"""

from yggdrasil.exporter.builder import build_export
from yggdrasil.exporter.planner import ExportPlan, plan_export

__all__ = ["ExportPlan", "build_export", "plan_export"]

