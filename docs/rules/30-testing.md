# 30 — Testing & Verification Standards

## Test Pyramid
- `tests/architecture/`: Static AST import boundary linter. MUST run fast (< 2s) and pass on EVERY slice.
- `tests/contracts/`: Unit tests for Pydantic schemas, manifest validation, and capability gating.
- `tests/storage/`: Deterministic unit and concurrency tests for `TaskStore` state machine (Baselines A, B, C), `ArtifactStore`, and `RecordStore`.
- `tests/integration/`: Multi-worker flows and fault-injection tests using local mock servers or offline fixtures.
- `tests/export/`: Clean-environment smoke tests verifying exported commercial packages import and run without the parent repo.
- `sites/<site_id>/tests/`: Offline fixture-based unit tests per site plugin.

## Mandatory Testing Rules
1. Zero live internet dependency in unit tests: `pytest` default run MUST succeed completely offline. Mark any live-network test with `@pytest.mark.live` and exclude it by default.
2. Deterministic time: NEVER use `time.sleep()` to test backoff delays or lease expiration; inject explicit UTC `now` timestamps.
3. Temporary storage: Use pytest's `tmp_path` fixture for all SQLite databases and artifact directories. Never write test files into the repo or user's real data directory.
4. Baseline fidelity: Hand-calculated Baselines A, B, C, and D in `docs/spec.md` MUST have dedicated, explicitly named test cases.
5. Verification command before any slice handoff:
       pytest -q