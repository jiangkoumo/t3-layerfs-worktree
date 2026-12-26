"""External APFS build directory lifecycle and symlink management."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import tempfile
from typing import Any, Mapping

from .config import (
    clean_env,
    is_macos,
    nfc_path,
    nonce,
    norm_abs,
    normalize_external_dirs,
    normalize_external_dirs_root,
    path_id,
    path_is_within,
    real,
)
from .contracts import ExternalLinkCheck
from .errors import AppError
from .mounts import directory_is_empty, rmtree_readonly, rmtree_readonly_quiet

_SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def detect_default_external_dirs(repo_root: str, *, macos: bool | None = None) -> list[str]:
    """Return ['target'] on macOS for Cargo repositories; [] otherwise."""
    if not (is_macos() if macos is None else macos):
        return []
    return ["target"] if os.path.isfile(os.path.join(repo_root, "Cargo.toml")) else []


def _validated_key(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _SAFE_KEY_RE.fullmatch(value):
        raise AppError(f"unsafe {label} for external dirs path: {value!r}")
    return value


def _resolve_external_rel_paths(config: dict[str, Any], receipt: dict[str, Any]) -> list[str]:
    raw = receipt.get("externalDirs")
    return normalize_external_dirs(config.get("externalDirs") if raw is None else raw)


def external_worktree_dir(config: dict[str, Any], receipt: dict[str, Any]) -> str:
    """Return `<externalDirsRoot>/<repoKey>/<receiptId>` with strict containment checks."""
    base = normalize_external_dirs_root(config.get("externalDirsRoot"))
    repo_key_raw = config.get("repoKey")
    if repo_key_raw is None:
        repo_root = config.get("repoRoot")
        if not isinstance(repo_root, str) or not repo_root:
            raise AppError("config missing repoKey and repoRoot")
        repo_key_raw = path_id(real(repo_root))
    receipt_id_raw = receipt.get("id")
    if receipt_id_raw is None:
        wt_root = receipt.get("root")
        if not isinstance(wt_root, str) or not wt_root:
            raise AppError("receipt missing id and root")
        receipt_id_raw = path_id(norm_abs(wt_root))
    candidate = norm_abs(os.path.join(base, _validated_key(repo_key_raw, "repoKey"), _validated_key(receipt_id_raw, "receiptId")))
    if not path_is_within(base, candidate) or candidate == base:
        raise AppError(f"external worktree dir {candidate} escapes externalDirsRoot {base}")
    return candidate


def external_target_path(config: dict[str, Any], receipt: dict[str, Any], rel_path: str) -> str:
    """Return `<externalDirsRoot>/<repoKey>/<receiptId>/<rel_path>` safely."""
    clean_rel = normalize_external_dirs([rel_path])[0]
    wt_dir = external_worktree_dir(config, receipt)
    base = normalize_external_dirs_root(config.get("externalDirsRoot"))
    candidate = norm_abs(os.path.join(wt_dir, clean_rel))
    if not path_is_within(wt_dir, candidate) or not path_is_within(base, candidate):
        raise AppError(f"external target path {candidate} escapes worktree external dir {wt_dir}")
    return candidate


def clone_tree_cow(src_dir: str, dst_dir: str, *, macos: bool | None = None, timeout: float = 300.0) -> None:
    """Atomically clone a directory tree into an empty or absent destination using APFS `cp -cR`."""
    try:
        src_st = os.lstat(src_dir)
    except FileNotFoundError as exc:
        raise AppError(f"clone source directory does not exist: {src_dir}") from exc
    if stat.S_ISLNK(src_st.st_mode) or not stat.S_ISDIR(src_st.st_mode):
        raise AppError(f"clone source is not a real directory: {src_dir}")
    dst_abs = os.path.abspath(dst_dir)
    if path_is_within(real(src_dir), real(dst_abs)):
        raise AppError(f"refusing to clone source into itself: {dst_dir}")
    dst_existed = os.path.lexists(dst_abs)
    if dst_existed:
        dst_st = os.lstat(dst_abs)
        if stat.S_ISLNK(dst_st.st_mode) or not stat.S_ISDIR(dst_st.st_mode):
            raise AppError(f"clone destination is not a real directory: {dst_dir}")
        if not directory_is_empty(dst_abs):
            raise AppError(f"refusing to clone into non-empty destination: {dst_dir}")
    if directory_is_empty(src_dir):
        if not dst_existed:
            os.makedirs(dst_abs, exist_ok=True)
        return

    parent = os.path.dirname(dst_abs)
    os.makedirs(parent, exist_ok=True)
    tmp_dir = tempfile.mkdtemp(prefix=".t3-lfs-clone-", dir=parent)
    use_macos = is_macos() if macos is None else macos
    cp_bin = "/bin/cp" if os.path.exists("/bin/cp") else "cp"
    cmd = [cp_bin, "-cR" if use_macos else "-a", f"{src_dir.rstrip('/')}/.", tmp_dir]
    try:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, env=clean_env(), timeout=timeout)
        except FileNotFoundError as exc:
            raise AppError(f"clone failed: {cp_bin} not found") from exc
        except subprocess.TimeoutExpired as exc:
            raise AppError(f"clone timed out after {timeout}s: {' '.join(cmd)}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise AppError(f"clone {' '.join(cmd)} failed (rc={proc.returncode}): {detail}")
        try:
            os.replace(tmp_dir, dst_abs)
        except OSError as exc:
            raise AppError(f"failed to move cloned tree into {dst_dir}: {exc}") from exc
    except BaseException:
        if os.path.lexists(tmp_dir):
            rmtree_readonly_quiet(tmp_dir)
        raise


def _replace_symlink_atomic(link_path: str, target_path: str) -> None:
    parent = os.path.dirname(link_path)
    os.makedirs(parent, exist_ok=True)
    tmp_link = os.path.join(parent, f".t3-lfs-link-{nonce(4)}")
    os.symlink(target_path, tmp_link)
    try:
        os.replace(tmp_link, link_path)
    except BaseException:
        try:
            os.unlink(tmp_link)
        except OSError:
            pass
        raise


def _resolved_worktree_link_path(receipt: dict[str, Any], rel_path: str) -> str:
    wt_root = norm_abs(receipt["root"])
    link_path = norm_abs(os.path.join(wt_root, rel_path))
    if not path_is_within(wt_root, link_path) or link_path == wt_root:
        raise AppError(f"external link path {link_path} escapes worktree root {wt_root}")
    return link_path


def _prepare_target_dir(target_path: str, rel_path: str, seed_sources: Mapping[str, str] | None) -> None:
    seed_src = seed_sources.get(rel_path) if seed_sources else None
    if os.path.lexists(target_path):
        st = os.lstat(target_path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise AppError(f"external target path is not a real directory: {target_path}")
        if seed_src is not None and directory_is_empty(target_path):
            clone_tree_cow(seed_src, target_path)
    elif seed_src is not None:
        clone_tree_cow(seed_src, target_path)
    else:
        os.makedirs(target_path, exist_ok=True)


def ensure_external_links(
    config: dict[str, Any], receipt: dict[str, Any], *, seed_sources: Mapping[str, str] | None = None
) -> list[ExternalLinkCheck]:
    """Ensure APFS targets and worktree symlinks exist; never delete real dirs/files."""
    results: list[ExternalLinkCheck] = []
    for rel_path in _resolve_external_rel_paths(config, receipt):
        link_path = _resolved_worktree_link_path(receipt, rel_path)
        target_path = external_target_path(config, receipt, rel_path)
        try:
            st = os.lstat(link_path)
        except FileNotFoundError:
            _prepare_target_dir(target_path, rel_path, seed_sources)
            os.makedirs(os.path.dirname(link_path), exist_ok=True)
            os.symlink(target_path, link_path)
            results.append(ExternalLinkCheck(rel_path, link_path, target_path, "created", actual_target=target_path))
            continue
        except NotADirectoryError:
            results.append(ExternalLinkCheck(rel_path, link_path, target_path, "file_conflict", detail="non-directory parent component exists at worktree path; refusing to overwrite"))
            continue
        if stat.S_ISLNK(st.st_mode):
            _prepare_target_dir(target_path, rel_path, seed_sources)
            actual = nfc_path(os.readlink(link_path))
            if actual == target_path:
                results.append(ExternalLinkCheck(rel_path, link_path, target_path, "ok", actual_target=actual))
            else:
                _replace_symlink_atomic(link_path, target_path)
                results.append(ExternalLinkCheck(rel_path, link_path, target_path, "relinked", actual_target=actual, detail=f"repointed symlink from {actual} to {target_path}"))
        elif stat.S_ISDIR(st.st_mode):
            results.append(ExternalLinkCheck(rel_path, link_path, target_path, "real_dir_conflict", detail="real directory exists at worktree path; refusing to overwrite"))
        else:
            results.append(ExternalLinkCheck(rel_path, link_path, target_path, "file_conflict", detail="non-symlink file exists at worktree path; refusing to overwrite"))
    return results


def inspect_external_links(config: dict[str, Any], receipt: dict[str, Any]) -> list[ExternalLinkCheck]:
    """Read-only inspection of configured external directory links."""
    results: list[ExternalLinkCheck] = []
    for rel_path in _resolve_external_rel_paths(config, receipt):
        link_path = _resolved_worktree_link_path(receipt, rel_path)
        target_path = external_target_path(config, receipt, rel_path)
        try:
            st = os.lstat(link_path)
        except FileNotFoundError:
            results.append(ExternalLinkCheck(rel_path, link_path, target_path, "missing", detail="worktree symlink does not exist"))
            continue
        except NotADirectoryError:
            results.append(ExternalLinkCheck(rel_path, link_path, target_path, "file_conflict", detail="non-directory parent component exists at worktree path"))
            continue
        if stat.S_ISLNK(st.st_mode):
            actual = nfc_path(os.readlink(link_path))
            if actual != target_path:
                results.append(ExternalLinkCheck(rel_path, link_path, target_path, "wrong_target", actual_target=actual, detail=f"symlink points to {actual} instead of {target_path}"))
            elif not os.path.isdir(target_path):
                results.append(ExternalLinkCheck(rel_path, link_path, target_path, "missing", actual_target=actual, detail="external target directory does not exist"))
            else:
                results.append(ExternalLinkCheck(rel_path, link_path, target_path, "ok", actual_target=actual))
        elif stat.S_ISDIR(st.st_mode):
            results.append(ExternalLinkCheck(rel_path, link_path, target_path, "real_dir_conflict", detail="real directory exists at worktree path"))
        else:
            results.append(ExternalLinkCheck(rel_path, link_path, target_path, "file_conflict", detail="non-symlink file exists at worktree path"))
    return results


def cleanup_external_dirs(config: dict[str, Any], receipt: dict[str, Any]) -> bool:
    """Delete `<externalDirsRoot>/<repoKey>/<receiptId>` after strict containment checks."""
    base = normalize_external_dirs_root(config.get("externalDirsRoot"))
    wt_dir = external_worktree_dir(config, receipt)
    repo_dir = os.path.dirname(wt_dir)

    if not path_is_within(base, wt_dir) or wt_dir == base or repo_dir == base:
        raise AppError(f"refusing to clean up path outside externalDirsRoot: {wt_dir} (root={base})")
    if os.path.islink(base) or os.path.islink(repo_dir) or os.path.islink(wt_dir):
        raise AppError(f"refusing to clean up through symlink in externalDirsRoot hierarchy: {wt_dir}")
    if not os.path.lexists(wt_dir):
        return False

    base_real, wt_real = real(base), real(wt_dir)
    if not path_is_within(base_real, wt_real) or wt_real == base_real:
        raise AppError(f"resolved external dir {wt_real} escapes externalDirsRoot {base_real}")

    rmtree_readonly(wt_dir)
    try:
        if os.path.isdir(repo_dir) and directory_is_empty(repo_dir):
            os.rmdir(repo_dir)
    except OSError:
        pass
    return True
