"""Error types shared across t3_lfs_worktree modules."""

from __future__ import annotations

from typing import Any


class AppError(RuntimeError):
    """Domain or operational error surfaced directly to callers."""


class MaintenanceActiveError(AppError):
    """Raised when an operation is blocked by an active LayerFS maintenance plan."""


class Refusal(AppError):
    """Structured refusal returned by the LayerFS CLI."""

    def __init__(
        self,
        command: list[str],
        code: str,
        message: str,
        detail: Any = None,
    ) -> None:
        self.command = list(command)
        self.code = code
        self.message = message
        self.detail = detail
        self.phase = detail.get("phase") if isinstance(detail, dict) else None
        self.detail_code = detail.get("code") if isinstance(detail, dict) else None
        super().__init__(f"layerfs {' '.join(self.command)} refused ({code}): {message}")

    def busy(self) -> bool:
        return self.code == "Busy"

    def retryable(self) -> bool:
        return self.code in ("Busy", "InUse", "Conflict")
