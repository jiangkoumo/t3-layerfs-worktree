"""t3_lfs_worktree v2 core package."""

from __future__ import annotations

from .contracts import (
    BaselineProvider,
    BaselineSeed,
    ExternalLinkCheck,
    ExternalLinkStatus,
    HeadRecoveryResult,
    HeadState,
    LayerFSProtocol,
)
from .errors import AppError, MaintenanceActiveError, Refusal

__version__ = "2.0.0"

__all__ = [
    "__version__",
    "AppError",
    "BaselineProvider",
    "BaselineSeed",
    "ExternalLinkCheck",
    "ExternalLinkStatus",
    "HeadRecoveryResult",
    "HeadState",
    "LayerFSProtocol",
    "MaintenanceActiveError",
    "Refusal",
]
