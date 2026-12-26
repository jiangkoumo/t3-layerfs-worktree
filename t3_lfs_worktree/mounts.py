"""Cross-platform mount table parsing, directory identity guards, and safe removal."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

from .config import clean_env, is_linux, is_macos, nfc_path, norm_abs, path_compare_key, path_is_within
from .errors import AppError


def _unescape_mountinfo(raw: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), raw)


def parse_linux_mountinfo_text(text: str) -> dict[str, dict[str, str]]:
    """Parse Linux /proc/self/mountinfo text keyed by mountpoint."""
    mounts: dict[str, dict[str, str]] = {}
    for line in text.splitlines():
        if " - " not in line:
            continue
        left, right = line.split(" - ", 1)
        lf, rf = left.split(), right.split()
        if len(lf) < 6 or len(rf) < 2:
            continue
        mp = _unescape_mountinfo(lf[4])
        kind, source = rf[0], rf[1]
        instance = " ".join([lf[0], lf[2], lf[3]])
        mounts[mp] = {"kind": "stacked" if mp in mounts else kind, "source": source, "instance": instance}
    return mounts


def _parse_linux_mountinfo() -> dict[str, dict[str, str]]:
    with open("/proc/self/mountinfo", "r", encoding="utf-8") as fh:
        return parse_linux_mountinfo_text(fh.read())


def parse_macos_mount_output(text: str) -> dict[str, dict[str, str]]:
    """Parse macOS `/sbin/mount` output lines: `source on /path (fstype, opts...)`."""
    mounts: dict[str, dict[str, str]] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        before, sep, rest = line.rpartition(" (")
        if not sep or not rest.endswith(")") or " on " not in before:
            raise AppError(f"cannot parse macOS mount table line: {raw_line!r}")
        source, _on, mountpoint = before.partition(" on ")
        kind = rest[:-1].split(",", 1)[0].strip()
        source, mountpoint = source.strip(), mountpoint.strip()
        if not source or not mountpoint or not kind:
            raise AppError(f"cannot parse macOS mount table line: {raw_line!r}")
        mp = nfc_path(mountpoint)
        mounts[mp] = {"kind": "stacked" if mp in mounts else kind, "source": source}
    return mounts


def _parse_macos_mounts() -> dict[str, dict[str, str]]:
    cmd = ["/sbin/mount"] if os.path.exists("/sbin/mount") else ["mount"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, env=clean_env(), timeout=15.0)
    except FileNotFoundError as exc:
        raise AppError(f"macOS mount table probe failed: {cmd[0]} not found") from exc
    except OSError as exc:
        raise AppError(f"macOS mount table probe failed: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise AppError(f"macOS mount table probe failed: {' '.join(cmd)} timed out") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise AppError(f"macOS mount table probe failed: {' '.join(cmd)} exited {proc.returncode}: {detail}")
    return parse_macos_mount_output(proc.stdout)


def parse_mountinfo() -> dict[str, dict[str, str]]:
    return _parse_macos_mounts() if is_macos() else _parse_linux_mountinfo()

def mount_is_layerfs(mount: dict[str, str] | None, *, macos: bool | None = None) -> bool:
    if not isinstance(mount, dict):
        return False
    if is_macos() if macos is None else macos:
        return mount.get("kind") == "nfs" and str(mount.get("source") or "").startswith("127.0.0.1:")
    return mount.get("kind") == "fuse" and mount.get("source") == "layerfs"

def is_mount_point(path: str) -> bool:
    return norm_abs(path) in parse_mountinfo()

def get_mount_source(path: str) -> dict[str, str]:
    target = norm_abs(path)
    mount = parse_mountinfo().get(target)
    if mount is None:
        raise AppError(f"no OS mount at {target}")
    if not mount_is_layerfs(mount):
        raise AppError(f"unexpected OS mount at {target}: {mount}")
    return mount

def dir_identity(path: str) -> dict[str, int]:
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise AppError(f"mountpoint {path} is not a real directory")
    return {"dev": int(st.st_dev), "ino": int(st.st_ino)}

def check_directory_identity(path: str, expected: dict[str, int] | None) -> None:
    if expected is not None and (actual := dir_identity(path)) != expected:
        raise AppError(f"mountpoint directory identity changed for {path}: expected {expected}, found {actual}")

def directory_is_empty(path: str) -> bool:
    with os.scandir(path) as it:
        return next(it, None) is None


def safe_rmdir(path: str, expected: dict[str, int] | None = None) -> None:
    """Remove only an empty real directory; never recurse through a mountpoint."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise AppError(f"refusing to remove non-directory mountpoint {path}")
    if expected is not None and {"dev": int(st.st_dev), "ino": int(st.st_ino)} != expected:
        raise AppError(f"refusing to remove replaced directory {path}")
    if is_mount_point(path):
        raise AppError(f"refusing to remove still-mounted path {path}")
    if not directory_is_empty(path):
        raise AppError(f"refusing to remove non-empty directory {path}")
    try:
        os.rmdir(path)
    except OSError as exc:
        raise AppError(f"rmdir {path} failed: {exc}") from exc


def rmtree_readonly(path: str) -> None:
    """Remove a real directory tree without following symlinks or crossing mounts."""
    if not os.path.lexists(path):
        return
    target_norm = norm_abs(path)
    prefix = target_norm.rstrip("/") + "/"
    for mountpoint in parse_mountinfo():
        if mountpoint == target_norm or mountpoint.startswith(prefix):
            raise AppError(f"refusing to remove directory tree containing mountpoint {mountpoint}")

    def remove(target: str) -> None:
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            return
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            os.unlink(target)
            return
        mode = stat.S_IMODE(st.st_mode)
        if mode & 0o700 != 0o700:
            try:
                os.chmod(target, mode | 0o700)
            except OSError:
                pass
        with os.scandir(target) as entries:
            children = [entry.path for entry in entries]
        for child in children:
            remove(child)
        os.rmdir(target)

    remove(target_norm)


def rmtree_readonly_quiet(path: str) -> None:
    try:
        rmtree_readonly(path)
    except Exception:
        pass


def mount_fs_error(path: str) -> str | None:
    """Probe stat, .git lstat, and scandir to detect dead FUSE/NFS mounts."""
    try:
        os.stat(path)
        os.lstat(os.path.join(path, ".git"))
        with os.scandir(path) as entries:
            next(entries, None)
    except OSError as exc:
        return str(exc)
    return None


def unmount_stale_mount(path: str) -> None:
    """Detach a stale mount without lazy unmount."""
    if is_linux():
        cmd = ["fusermount3", "-u", path]
    elif is_macos():
        cmd = ["/sbin/umount", "-f", path]
    else:
        raise AppError(f"automatic stale mount unmount is not implemented on {sys.platform}; unmount {path} manually")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, env=clean_env(), timeout=15.0)
    except FileNotFoundError as exc:
        raise AppError(f"cannot unmount stale mount {path}: {cmd[0]} not found") from exc
    except subprocess.TimeoutExpired as exc:
        raise AppError(f"cannot unmount stale mount {path}: {' '.join(cmd)} timed out") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise AppError(f"cannot unmount stale mount {path}: {' '.join(cmd)} exited {proc.returncode}: {detail}")


def layout_item_repo(item: dict[str, Any]) -> str:
    for key in ("repositoryPath", "repoRoot"):
        value = item.get(key)
        if isinstance(value, str) and value:
            return norm_abs(value)
    return "<unknown repository>"


def nested_mount_reason() -> str:
    if is_macos():
        return "the inner workspace would be a nested loopback NFS mount, and LayerFS host NFS mounts cannot be nested reliably"
    return "the inner mount is refused by fusermount3"


def reject_nested_layout_items(items: list[dict[str, Any]], *, context: str) -> None:
    """Reject multi-repository layouts whose checkout paths nest inside each other."""
    normalized = [
        (norm_abs(path), item)
        for item in items
        if isinstance((path := item.get("worktreePath") or item.get("root")), str) and path
    ]
    normalized.sort(key=lambda pair: len(Path(pair[0]).parts))
    for parent_path, parent in normalized:
        for child_path, child in normalized:
            if parent is child or path_compare_key(parent_path) == path_compare_key(child_path):
                continue
            if path_is_within(parent_path, child_path):
                raise AppError(
                    f"nested multi-repository layout is not supported ({context}): "
                    f"repository {layout_item_repo(parent)} checkout {parent_path} contains repository "
                    f"{layout_item_repo(child)} checkout {child_path} ({nested_mount_reason()})"
                )
