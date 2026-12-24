# 20 — Coding Standards & Code Hygiene

## Python Version & Typing
- Target Python 3.11+. Use modern built-in generics (`list[str]`, `dict[str, Any]`, `str | None`).
- All public functions, methods, classes, and protocol definitions MUST have complete type annotations.
- All data contracts MUST use Pydantic v2 (`BaseModel`, `ConfigDict`, `Field`).

## Time & Determinism
- Store and compute all timestamps in UTC (`datetime.now(timezone.utc)`). Never use naive local `datetime.now()`.
- Every time-dependent component (`TaskStore`, retry/backoff calculators, rate limiters) MUST accept an injectable clock or optional `now: datetime | None = None` parameter so tests run deterministically without `time.sleep()`.

## Error Handling & Anti-Silent-Failure
- Never swallow exceptions with bare `except:` or silent `except Exception: pass`.
- Define explicit domain exceptions in `yggdrasil.contracts.errors`:
  - `CapabilityNotDeclaredError`
  - `ContractViolationError`
  - `InvalidStateTransitionError`
  - `LeaseOwnershipError`
  - `SitePluginError`
- Truncate stored `last_error` strings to 1000 characters while preserving exception type and message.

## File Size, Clarity & Comments
- Keep modules focused; prefer small pure helper functions over monolithic classes.
- Never introduce a shared `BaseCrawler` god-class across workers.
- Write concise docstrings for public classes and functions. Use UTF-8 encoding explicitly on all file reads/writes (`encoding="utf-8"`).