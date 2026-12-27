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

## Non-Negotiable Operating Protocol
- Work ONLY on the active slice declared in `HANDOFF.md` or the user's current prompt.
- NEVER modify files outside the slice's allowed directory boundaries without explicit user approval.
- NEVER bypass architectural boundaries for convenience. Every slice MUST pass `pytest tests/architecture/` before completion.
- Update `HANDOFF.md` at the end of every completed slice before requesting a Git commit.