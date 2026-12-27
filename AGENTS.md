# Yggdrasil — Coding Agent Entrypoint

This repository follows a strict modular architecture and sliced human-in-the-loop workflow.
Before reading code, planning, or editing ANY file, you MUST read the following documents in order:

1. `docs/spec.md` — Single source of truth for protocols, state machine, plugin contracts, and hand-calculated baselines.
2. `docs/rules/00-project-context.md` — Project goals, environment, and workspace boundaries.
3. `docs/rules/10-architecture.md` — Layering rules, forbidden imports, and dependency inversion.
4. `docs/rules/20-coding-standards.md` — Python 3.11 typing, error handling, and code hygiene.
5. `docs/rules/30-testing.md` — Deterministic testing, baselines, and AST architecture lint requirements.
6. `docs/rules/40-security.md` — Secrets, proxy config, data isolation, and export safety.
7. `HANDOFF.md` — Current stage, active slice, allowed file scope, and acceptance checklist.
8. `docs/ARCHITECTURE_MAP.md` — Cross-window architecture map (top-level fences, end-to-end data flow, anti-pitfalls, doc index).

## Non-Negotiable Operating Protocol
- Work ONLY on the active slice declared in `HANDOFF.md` or the user's current prompt.
- NEVER modify files outside the slice's allowed directory boundaries without explicit user approval.
- NEVER bypass architectural boundaries for convenience. Every slice MUST pass `pytest tests/architecture/` before completion.
- Update `HANDOFF.md` at the end of every completed slice before requesting a Git commit.

## Slice Completion Checklist（每个切片收尾检查清单）
- [ ] `ruff check src sites tests` 全绿。
- [ ] `pytest -q` 全绿（含 AST 架构审计、`ygg-export` 黑盒冒烟与文档防漂移测试）。
- [ ] `docs/ARCHITECTURE_MAP.md` 保持 ≤150 行且内容与当前架构一致。
- [ ] 更新 `HANDOFF.md` 记录本切片变更与验证结果；未经用户明确确认不执行 `git commit`。
- [ ] **硬规则：凡新增/修改 CLI 命令、站点 manifest 或核心架构决策，收尾必须运行 `ygg docs sync` 并顺手增量更新 `docs/ARCHITECTURE_MAP.md` 与 `HANDOFF.md`。**（并确保 `ygg docs sync --check` 通过。）