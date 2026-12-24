"""External binary executor abstraction (``yt-dlp`` / ``aria2`` ...).

Sites declare external binaries in ``manifest.yaml`` (``external_bins``), but
per ``docs/rules/10-architecture.md`` a site MUST NEVER import ``subprocess``
itself — all external command execution goes through this runtime-owned
abstraction, which keeps the ``sites/`` tree free of forbidden imports (enforced
by the AST audit) and lets tests inject a mock runner for fully-offline tests.

The media workshop exposes :meth:`MediaWorker.run_binary` as the single call
site for such tools (e.g. delegating a media URL to ``yt-dlp`` when a plain
HTTP download is not enough).
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict


class BinaryResult(BaseModel):
    """Structured outcome of one external binary invocation."""

    model_config = ConfigDict(extra="forbid")

    command: list[str]
    returncode: int
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        """True when the binary exited with code 0."""
        return self.returncode == 0


@runtime_checkable
class BinaryRunner(Protocol):
    """Runs an external command and returns a :class:`BinaryResult`."""

    def run(
        self,
        args: list[str],
        *,
        cwd: str | None = None,
        timeout: float | None = None,
        env: dict[str, str] | None = None,
    ) -> BinaryResult: ...  # pragma: no cover


class SubprocessBinaryRunner:
    """Real runner backed by ``subprocess`` (imported lazily, never at import time).

    ``subprocess`` is imported inside :meth:`run`, so importing this module —
    and the whole ``yggdrasil`` package — never requires anything beyond the
    standard library, and ``sites/`` stays import-clean because it never
    touches this module at all.
    """

    def run(
        self,
        args: list[str],
        *,
        cwd: str | None = None,
        timeout: float | None = None,
        env: dict[str, str] | None = None,
    ) -> BinaryResult:
        import subprocess

        completed = subprocess.run(
            args,
            cwd=cwd,
            timeout=timeout,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        return BinaryResult(
            command=list(args),
            returncode=int(completed.returncode),
            stdout=str(completed.stdout or ""),
            stderr=str(completed.stderr or ""),
        )


class FakeBinaryRunner:
    """Deterministic offline runner: records calls, returns scripted results."""

    def __init__(self, results: list[BinaryResult] | None = None) -> None:
        self._results = list(results or [])
        self.calls: list[dict[str, Any]] = []

    def run(
        self,
        args: list[str],
        *,
        cwd: str | None = None,
        timeout: float | None = None,
        env: dict[str, str] | None = None,
    ) -> BinaryResult:
        self.calls.append({"args": list(args), "cwd": cwd, "timeout": timeout, "env": env})
        if self._results:
            return self._results.pop(0)
        return BinaryResult(command=list(args), returncode=0)
