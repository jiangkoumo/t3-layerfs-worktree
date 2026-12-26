"""Platform helpers, state layout, locking, and v1/v2 config & receipt persistence."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .errors import AppError, MaintenanceActiveError

DEFAULT_WORKSPACE_CAPACITY = 64
MIN_WORKSPACE_CAPACITY = 1
MAX_WORKSPACE_CAPACITY = 256
DEFAULT_EXTERNAL_DIRS_ROOT = os.path.join(os.path.expanduser("~"), ".local", "share", "t3-layerfs-worktree", "targets")

ADMIN_LOCK_CREATE = "t3-layerfs-layout"
ADMIN_LOCK_SETTLED = "t3-layerfs-settled"
BASELINE_CONFIG_FILE = ".t3-lfs-worktree.json"
BASELINE_BRANCH_PREFIX = "baseline-"
TMP_DIR_PREFIXES = ("lfs-export-", "lfs-init-", "lfs-index-", "wt-admin-", "tsync-", "bsync-", "baseline-")
DEFAULT_LOG_MAX_BYTES = 1024 * 1024
DEFAULT_LOG_BACKUPS = 3
INSTALL_COMMAND_NAME = "t3-lfs-worktree"
SYSTEMD_UNIT_NAME = "t3-layerfs-worktree.service"
LAUNCHD_LABEL = "com.jiangkoumo.t3-layerfs-worktree"
LAUNCH_AGENT_NAME = f"{LAUNCHD_LABEL}.plist"

_PC_CASE_SENSITIVE_DARWIN = 11
_CASE_INSENSITIVITY_CACHE: dict[int, bool] = {}
_HEX_SHA_RE = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")
_RECEIPT_ID_RE = re.compile(r"^[0-9a-f]{16}$")


def is_macos() -> bool:
    return sys.platform == "darwin"

def is_linux() -> bool:
    return sys.platform.startswith("linux")

def nfc_path(value: str) -> str:
    text = str(value)
    return unicodedata.normalize("NFC", text) if is_macos() else text


def _nearest_existing_path(path: str) -> str:
    current = os.path.abspath(path)
    while not os.path.exists(current):
        parent = os.path.dirname(current)
        if parent == current:
            return "/"
        current = parent
    return current


def fs_case_insensitive(path: str) -> bool:
    if not is_macos():
        return False
    normalized = nfc_path(path)
    probe_base = normalized
    try:
        if os.path.lexists(normalized) and os.path.ismount(normalized):
            parent = os.path.dirname(normalized)
            if parent and parent != normalized:
                probe_base = parent
    except OSError:
        probe_base = normalized
    probe = _nearest_existing_path(probe_base)
    try:
        dev = int(os.stat(probe).st_dev)
        cached = _CASE_INSENSITIVITY_CACHE.get(dev)
        if cached is not None:
            return cached
        try:
            insensitive = os.pathconf(probe, _PC_CASE_SENSITIVE_DARWIN) == 0
        except (OSError, ValueError, TypeError):
            insensitive = True
        _CASE_INSENSITIVITY_CACHE[dev] = insensitive
        return insensitive
    except OSError:
        return True


def path_compare_key(path: str) -> str:
    value = nfc_path(os.path.abspath(os.path.expanduser(str(path))))
    return value.casefold() if is_macos() and fs_case_insensitive(value) else value


def writeback_supported() -> bool:
    return not is_macos()


def writeback_enabled(config: dict[str, Any]) -> bool:
    if not writeback_supported():
        return False
    version = config.get("version")
    return bool(config.get("writeback", True)) if isinstance(version, int) and version >= 2 else True


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def sha256_hex(value: str | bytes) -> str:
    return hashlib.sha256(value.encode("utf-8") if isinstance(value, str) else value).hexdigest()

def path_id(value: str) -> str:
    return sha256_hex(value)[:16]

def nonce(nbytes: int = 3) -> str:
    return os.urandom(nbytes).hex()


def norm_abs(path: str) -> str:
    """Resolve symlinks in ancestors while keeping the final path component literal."""
    value = os.path.abspath(os.path.expanduser(str(path)))
    parent, name = os.path.split(value)
    if not name:
        return nfc_path(os.path.realpath(value))
    return nfc_path(os.path.join(os.path.realpath(parent), name))


def real(path: str) -> str:
    return nfc_path(os.path.realpath(os.path.expanduser(str(path))))


def lex_abs(path: str) -> str:
    return nfc_path(os.path.abspath(os.path.normpath(os.path.expanduser(str(path)))))


def path_is_within(parent: str, child: str) -> bool:
    try:
        p = nfc_path(os.path.abspath(os.path.expanduser(str(parent))))
        c = nfc_path(os.path.abspath(os.path.expanduser(str(child))))
        if is_macos() and fs_case_insensitive(p):
            p, c = p.casefold(), c.casefold()
        return os.path.commonpath([p, c]) == p
    except ValueError:
        return False


def clean_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in (
        "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR",
        "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    ):
        env.pop(key, None)
    env.setdefault("LANG", "C")
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def merge_path_env(configured: str | None, current: str | None) -> str:
    entries: list[str] = []
    for raw in (configured or "", current or ""):
        for entry in raw.split(os.pathsep):
            if entry and entry not in entries:
                entries.append(entry)
    return os.pathsep.join(entries)


def apply_config_path(config: dict[str, Any]) -> None:
    configured = str(config.get("pathEnv") or "").strip()
    if configured:
        os.environ["PATH"] = merge_path_env(configured, os.environ.get("PATH", ""))


def _fsync_dir(directory: Path) -> None:
    dfd = os.open(str(directory), os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        _fsync_dir(path.parent)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def atomic_write_json(path: Path, value: Any) -> None:
    write_text_atomic(path, json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def read_json(path: Path, default: Any = None) -> Any:
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default


def state_dir() -> Path:
    override = os.environ.get("T3_LFS_STATE_DIR")
    if override:
        return Path(os.path.abspath(os.path.expanduser(override)))
    return Path(os.path.expanduser("~")) / ".local" / "state" / "t3-layerfs-worktree"


class Paths:
    _SUBDIRS = ("configs", "receipts", "meta", "journals", "locks", "tmp", "logs", "upgrades")

    def __init__(self, root: Path | None = None) -> None:
        raw_root = root or state_dir()
        raw_root.mkdir(parents=True, exist_ok=True)
        self.root = Path(os.path.realpath(str(raw_root)))
        for name in self._SUBDIRS:
            d = self.root / name
            d.mkdir(parents=True, exist_ok=True)
            setattr(self, name, d)

    @property
    def log_file(self) -> Path:
        return self.logs / "layout.log"


_log_paths: Paths | None = None


def init_logging(paths: Paths | None = None) -> None:
    global _log_paths
    if paths is not None:
        _log_paths = paths
    elif _log_paths is None:
        try:
            _log_paths = Paths()
        except OSError:
            _log_paths = None


def rotate_log(path: Path, max_bytes: int | None = None, backups: int = DEFAULT_LOG_BACKUPS) -> None:
    if max_bytes is None:
        try:
            raw = os.environ.get("T3_LFS_LOG_MAX_BYTES")
            max_bytes = max(256, int(raw)) if raw is not None else DEFAULT_LOG_MAX_BYTES
        except ValueError:
            max_bytes = DEFAULT_LOG_MAX_BYTES
    try:
        if path.stat().st_size < max_bytes:
            return
        for i in range(backups, 1, -1):
            src = Path(f"{path}.{i - 1}")
            if src.exists():
                os.replace(src, Path(f"{path}.{i}"))
        os.replace(path, Path(f"{path}.1"))
    except OSError:
        pass


def log(kind: str, message: str, *, noisy: bool = False) -> None:
    line = f"{utc_now()} [{kind}] {message}"
    if _log_paths is not None:
        try:
            rotate_log(_log_paths.log_file)
            with _log_paths.log_file.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass
    if noisy:
        print(line, file=sys.stderr)


_held_locks: dict[str, list[Any]] = {}


@contextlib.contextmanager
def file_lock(path: Path, timeout: float = 60.0) -> Iterator[None]:
    """Cross-process exclusive flock that is reentrant within one process."""
    path.parent.mkdir(parents=True, exist_ok=True)
    key = norm_abs(str(path))
    if key in _held_locks:
        _held_locks[key][1] += 1
        try:
            yield
        finally:
            _held_locks[key][1] -= 1
        return
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o644)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise AppError(f"timed out waiting for lock {path}")
                time.sleep(0.05)
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        _held_locks[key] = [fd, 1]
        try:
            yield
        finally:
            _held_locks.pop(key, None)
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
    except BaseException:
        if key not in _held_locks:
            with contextlib.suppress(OSError):
                os.close(fd)
        raise


def maintenance_file(paths: Paths) -> Path:
    return paths.root / "maintenance.json"


def read_maintenance(paths: Paths) -> dict[str, Any] | None:
    value = read_json(maintenance_file(paths))
    return value if isinstance(value, dict) and isinstance(value.get("planId"), str) and value["planId"] else None


def maintenance_active(paths: Paths) -> bool:
    return read_maintenance(paths) is not None


def require_no_maintenance(paths: Paths, action: str) -> None:
    marker = read_maintenance(paths)
    if marker is not None:
        raise MaintenanceActiveError(
            f"{action} refused: LayerFS maintenance is in progress (plan {marker.get('planId')}, phase {marker.get('phase')})"
        )


def write_maintenance(paths: Paths, plan: dict[str, Any]) -> None:
    atomic_write_json(maintenance_file(paths), {
        "version": 1, "planId": plan["id"], "planFile": str(plan["planFile"]),
        "phase": plan.get("phase"), "status": plan.get("status"),
        "operation": plan.get("operation"), "updatedAt": utc_now(),
    })


def clear_maintenance(paths: Paths, plan_id: str | None = None) -> None:
    marker = read_maintenance(paths)
    if marker is None or (plan_id is not None and marker.get("planId") != plan_id):
        return
    maintenance_file(paths).unlink(missing_ok=True)


def normalize_workspace_capacity(value: Any) -> int:
    if value is None:
        return DEFAULT_WORKSPACE_CAPACITY
    if isinstance(value, bool) or not isinstance(value, int):
        raise AppError(f"invalid workspaceCapacity {value!r}: expected int in {MIN_WORKSPACE_CAPACITY}..{MAX_WORKSPACE_CAPACITY}")
    if not (MIN_WORKSPACE_CAPACITY <= value <= MAX_WORKSPACE_CAPACITY):
        raise AppError(f"workspaceCapacity {value} out of range ({MIN_WORKSPACE_CAPACITY}..{MAX_WORKSPACE_CAPACITY})")
    return value


def normalize_keep_branch_on_remove(value: Any) -> bool:
    if value is None:
        return False
    if not isinstance(value, bool):
        raise AppError(f"invalid keepBranchOnRemove {value!r}: expected boolean")
    return value


def normalize_external_dirs(value: Any) -> list[str]:
    """Validate and normalize relative repo subdirectories for externalization."""
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise AppError(f"invalid externalDirs {value!r}: expected list of relative paths")
    normalized: list[str] = []
    seen_keys: dict[str, str] = {}
    for raw in value:
        if not isinstance(raw, str) or "\x00" in raw or "\\" in raw:
            raise AppError(f"unsafe externalDirs entry {raw!r}")
        trimmed = raw.strip()
        if not trimmed or trimmed.startswith(("/", "~")) or os.path.isabs(trimmed):
            raise AppError(f"externalDirs entry must be relative to repo root: {raw!r}")
        parts = trimmed.rstrip("/").split("/")
        if not parts[0] or any(p in ("", ".", "..") or p.casefold() == ".git" for p in parts):
            raise AppError(f"externalDirs entry contains unsafe segment: {raw!r}")
        clean = nfc_path("/".join(parts))
        key = clean.casefold() if is_macos() else clean
        prev = seen_keys.get(key)
        if prev is None:
            seen_keys[key] = clean
            normalized.append(clean)
        elif prev != clean:
            raise AppError(f"case-conflicting externalDirs entries are not allowed: {prev!r} and {clean!r}")
    keyed = [(p.casefold() if is_macos() else p, p) for p in normalized]
    for i, (ka, oa) in enumerate(keyed):
        for j, (kb, ob) in enumerate(keyed):
            if i != j and kb.startswith(ka + "/"):
                raise AppError(f"nested externalDirs entries are not allowed: {oa!r} contains {ob!r}")
    return normalized


def normalize_external_dirs_root(value: Any) -> str:
    if value is None or value == "":
        raw = os.environ.get("T3_LFS_EXTERNAL_DIRS_ROOT") or os.path.join(
            os.path.expanduser("~"), ".local", "share", "t3-layerfs-worktree", "targets"
        )
        return norm_abs(raw)
    if not isinstance(value, str):
        raise AppError(f"invalid externalDirsRoot {value!r}: expected path string")
    expanded = os.path.expanduser(value.strip())
    if not expanded or not os.path.isabs(expanded):
        raise AppError(f"externalDirsRoot must be an absolute path: {value!r}")
    return norm_abs(expanded)


def _apply_config_defaults(config: dict[str, Any]) -> dict[str, Any]:
    config["workspaceCapacity"] = normalize_workspace_capacity(config.get("workspaceCapacity"))
    config["keepBranchOnRemove"] = normalize_keep_branch_on_remove(config.get("keepBranchOnRemove"))
    config["externalDirs"] = normalize_external_dirs(config.get("externalDirs"))
    config["externalDirsRoot"] = normalize_external_dirs_root(config.get("externalDirsRoot"))
    return config

def config_paths(config: dict[str, Any]) -> Paths:
    state = config.get("stateDir")
    return Paths(Path(state) if state else state_dir())

def config_file_for_repo(paths: Paths, repo_root: str) -> Path:
    return paths.configs / f"{path_id(real(repo_root))}.json"


def load_config(repo_root: str, *, paths: Paths | None = None) -> tuple[dict[str, Any], Paths]:
    resolved_paths = paths or Paths()
    path = config_file_for_repo(resolved_paths, repo_root)
    config = read_json(path)
    if not isinstance(config, dict):
        raise AppError(f"repository {repo_root} is not initialized for t3-lfs-worktree; run `t3-lfs-worktree init --repo {repo_root} ...`")
    _apply_config_defaults(config)
    config["stateDir"] = str(resolved_paths.root)
    config["configFile"] = str(path)
    apply_config_path(config)
    return config, Paths(Path(config["stateDir"]))


def save_config(config: dict[str, Any], *, paths: Paths | None = None) -> Path:
    if not isinstance(config.get("repoRoot"), str) or not config["repoRoot"]:
        raise AppError("config is missing repoRoot")
    resolved_paths = paths or config_paths(config)
    payload = dict(config)
    payload.setdefault("version", 1)
    payload["repoRoot"] = real(payload["repoRoot"])
    payload["repoKey"] = path_id(payload["repoRoot"])
    _apply_config_defaults(payload)
    payload.pop("stateDir", None)
    payload.pop("configFile", None)
    target = config_file_for_repo(resolved_paths, payload["repoRoot"])
    atomic_write_json(target, payload)
    config.update(payload)
    config["stateDir"] = str(resolved_paths.root)
    config["configFile"] = str(target)
    return target


def all_configs(*, paths: Paths | None = None) -> tuple[list[dict[str, Any]], Paths]:
    resolved_paths = paths or Paths()
    configs: list[dict[str, Any]] = []
    for file in sorted(resolved_paths.configs.glob("*.json")):
        config = read_json(file)
        if isinstance(config, dict):
            _apply_config_defaults(config)
            config["stateDir"] = str(resolved_paths.root)
            config["configFile"] = str(file)
            configs.append(config)
    for config in configs:
        apply_config_path(config)
    return configs, resolved_paths


def _git_rev_parse(repo: str, args: list[str]) -> str | None:
    try:
        proc = subprocess.run(["git", "-C", repo, "rev-parse", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=clean_env(), timeout=30.0)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.decode("utf-8", "replace").strip() or None if proc.returncode == 0 else None


def load_config_for_repo_path(path: str, *, paths: Paths | None = None) -> tuple[dict[str, Any], Paths]:
    """Load config for a repo root, symlinked path, or linked worktree."""
    resolved_paths = paths or Paths()
    candidate = norm_abs(path)
    repo_candidates = [real(candidate)]
    top = _git_rev_parse(candidate, ["--show-toplevel"])
    if top:
        top_real = real(norm_abs(top))
        if top_real not in repo_candidates:
            repo_candidates.append(top_real)
    for repo in repo_candidates:
        if config_file_for_repo(resolved_paths, repo).exists():
            return load_config(repo, paths=resolved_paths)
    common_raw = _git_rev_parse(candidate, ["--path-format=absolute", "--git-common-dir"])
    common = real(common_raw) if common_raw else None
    if common:
        configs, _ = all_configs(paths=resolved_paths)
        matches = [
            c for c in configs
            if (rc := _git_rev_parse(c["repoRoot"], ["--path-format=absolute", "--git-common-dir"])) and real(rc) == common
        ]
        if len(matches) == 1:
            return matches[0], config_paths(matches[0])
        if len(matches) > 1:
            raise AppError(f"multiple t3-lfs-worktree configs share git common dir {common}")
    raise AppError(f"repository {candidate} is not initialized for t3-lfs-worktree; run `t3-lfs-worktree init --repo {candidate} ...`")


def project_key(config: dict[str, Any]) -> str:
    return path_id(f"{config['lfsProject']}|{config['repoKey']}")

def meta_file(config: dict[str, Any]) -> Path:
    return config_paths(config).meta / f"{project_key(config)}.json"

def journal_file(config: dict[str, Any]) -> Path:
    return config_paths(config).journals / f"sync-{project_key(config)}.json"

def receipt_file_for_root(paths: Paths, root: str) -> Path:
    return paths.receipts / f"{path_id(norm_abs(root))}.json"

def load_receipt(config: dict[str, Any], root: str) -> dict[str, Any] | None:
    value = read_json(receipt_file_for_root(config_paths(config), root))
    return value if isinstance(value, dict) else None


def save_receipt(config: dict[str, Any], receipt: dict[str, Any]) -> None:
    receipt.setdefault("version", 1)
    head = receipt.get("lastSnapshotGitHead")
    if head is not None and (not isinstance(head, str) or not _HEX_SHA_RE.fullmatch(head)):
        raise AppError(f"invalid receipt lastSnapshotGitHead: {head!r}")
    if receipt.get("externalDirs") is not None:
        receipt["externalDirs"] = normalize_external_dirs(receipt["externalDirs"])
    receipt["updatedAt"] = utc_now()
    atomic_write_json(receipt_file_for_root(config_paths(config), receipt["root"]), receipt)


def forget_receipt(config: dict[str, Any], receipt: dict[str, Any]) -> None:
    receipt_file_for_root(config_paths(config), receipt["root"]).unlink(missing_ok=True)


def receipt_task_root(receipt: dict[str, Any]) -> str:
    value = receipt.get("taskRoot")
    return norm_abs(value) if isinstance(value, str) and value else norm_abs(receipt["root"])


def receipt_task_project_path(receipt: dict[str, Any]) -> str:
    value = receipt.get("taskProjectPath")
    return norm_abs(value) if isinstance(value, str) and value else norm_abs(receipt["root"])


def valid_receipt_lfs_branch(branch: Any, lid: str) -> bool:
    if not isinstance(branch, str):
        return False
    base = f"t3-{lid}"
    return branch == base or (branch.startswith(base) and bool(re.fullmatch(r"-[0-9]+", branch[len(base):])))


def validate_receipt(receipt: dict[str, Any], config: dict[str, Any], home: str | None = None) -> None:
    root = receipt.get("root")
    if not isinstance(root, str) or not os.path.isabs(root):
        raise AppError(f"unsafe receipt root: {root!r}")
    if norm_abs(receipt.get("mountPath") or "") != norm_abs(root):
        raise AppError(f"receipt mountPath does not match root: {receipt}")
    lid = receipt.get("id")
    if not isinstance(lid, str) or not _RECEIPT_ID_RE.fullmatch(lid):
        raise AppError(f"unsafe receipt id: {lid!r}")
    branch = receipt.get("lfsBranch")
    if not valid_receipt_lfs_branch(branch, lid):
        raise AppError(f"receipt LayerFS branch {branch!r} does not match id {lid} (expected t3-{lid} or t3-{lid}-<n>)")
    if receipt.get("lfsProject") != config.get("lfsProject"):
        raise AppError(f"receipt project {receipt.get('lfsProject')!r} does not match config {config.get('lfsProject')!r}")
    if norm_abs(receipt.get("repoRoot") or "") != norm_abs(config["repoRoot"]):
        raise AppError(f"receipt repoRoot does not match config: {receipt.get('repoRoot')}")
    if home is not None and receipt.get("home") != home:
        raise AppError(f"receipt LayerFS home {receipt.get('home')!r} does not match current home {home!r}")
    workspace = receipt.get("workspace")
    if workspace is not None and not (isinstance(workspace, str) and workspace.startswith("host:")):
        raise AppError(f"unsafe receipt workspace: {workspace!r}")
    for key in ("taskRoot", "taskProjectPath"):
        value = receipt.get(key)
        if value is not None and (not isinstance(value, str) or not os.path.isabs(value)):
            raise AppError(f"unsafe receipt {key}: {value!r}")
    head = receipt.get("lastSnapshotGitHead")
    if head is not None and (not isinstance(head, str) or not _HEX_SHA_RE.fullmatch(head)):
        raise AppError(f"invalid receipt lastSnapshotGitHead: {head!r}")
    if receipt.get("externalDirs") is not None:
        normalize_external_dirs(receipt["externalDirs"])
