"""Minimal v2 watch daemon: crash remount, HEAD anchor recovery, and external link patrol."""

from __future__ import annotations

import contextlib, fcntl, os, re, shlex, signal, stat, subprocess, threading, time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

from .config import (
    ADMIN_LOCK_CREATE, Paths, all_configs, clean_env, file_lock, forget_receipt, init_logging,
    is_macos, load_receipt, log, maintenance_active, nfc_path, nonce, norm_abs, project_key,
    read_json, read_maintenance, real, save_receipt, utc_now, validate_receipt,
    write_text_atomic, writeback_enabled,
)
from .errors import AppError, Refusal
from .external_dirs import cleanup_external_dirs, ensure_external_links, inspect_external_links
from .git_ops import (
    ensure_git_admin, find_worktree_admin, inspect_worktree_head_state, read_admin_head_branch,
    read_admin_lock_reason, refresh_worktree_index, run_git, sync_worktree_to_head_if_clean_index,
    unlock_admin, validate_admin,
)
from .layerfs import LayerFS, daemon_stopped_evidence, get_inventory, layerfs_home, validate_workspace_identity
from .mounts import (
    dir_identity, directory_is_empty, mount_fs_error, mount_is_layerfs,
    parse_mountinfo, safe_rmdir, unmount_stale_mount,
)

__all__ = ["WatchState", "remount_lost_workspace", "watch_once", "watch_loop", "watch_process_info"]

_MAX_BACKOFF_SECONDS = 30.0
_CONFLICT_WARN_COOLDOWN = 60.0
_BIND_ATTEMPTS = 10
_BIND_DELAY_STEP = 0.02
_RECEIPT_ID_RE = re.compile(r"^[0-9a-f]{16}$")
MountsProvider = Callable[[], dict[str, dict[str, str]]]
FsProbe = Callable[[str], str | None]


@dataclass
class WatchState:
    """Single-threaded watch loop backoff and warning state."""

    remount_backoff: dict[str, float] = field(default_factory=dict)
    remount_attempts: dict[str, int] = field(default_factory=dict)
    removal_backoff: dict[str, float] = field(default_factory=dict)
    removal_attempts: dict[str, int] = field(default_factory=dict)
    removal_error_logged: dict[str, tuple[float, str]] = field(default_factory=dict)
    conflict_warned: dict[str, float] = field(default_factory=dict)
    maintenance_paused: bool = False

    def clear(self, root: str, *, removal: bool = False) -> None:
        for table in ((self.removal_backoff, self.removal_attempts, self.removal_error_logged) if removal else (self.remount_backoff, self.remount_attempts)):
            table.pop(root, None)


def _mounts(provider: MountsProvider | None) -> dict[str, dict[str, str]]:
    return provider() if provider is not None else parse_mountinfo()

def _backoff_delay(interval: float, attempt: int) -> float:
    return min(_MAX_BACKOFF_SECONDS, max(2.0, float(interval)) * (2 ** min(max(attempt, 1) - 1, 5)))

def _cheap_healthy(receipt: dict[str, Any], mounts: dict[str, dict[str, str]], probe: FsProbe) -> bool:
    if receipt.get("phase") != "mounted" or receipt.get("rollbackPending") or not receipt.get("workspace") or not receipt.get("workspaceId"):
        return False
    root = norm_abs(receipt["root"])
    mount = mounts.get(root)
    return mount is not None and mount_is_layerfs(mount) and (not receipt.get("mountSource") or mount == receipt["mountSource"]) and probe(root) is None

def _clear_ws_fields(receipt: dict[str, Any]) -> None:
    receipt.pop("rollbackPending", None)
    receipt.update(workspace=None, workspaceName=None, workspaceId=None, mountSource=None, listedAt=None)

def _unmount_ws(lfs: Any, ws: str, *, discard: bool = False, label: str = "workspace") -> None:
    try:
        lfs.workspace_unmount(ws, discard=discard)
    except Refusal as exc:
        if exc.code != "NotFound":
            raise AppError(f"cannot unmount {label} {ws}: {exc}") from exc

def _cleanup_pending_rollback(config: dict[str, Any], lfs: Any, receipt: dict[str, Any], root: str, mounts_provider: MountsProvider | None) -> None:
    if not receipt.get("rollbackPending"):
        return
    mount = _mounts(mounts_provider).get(root)
    if mount is not None and not mount_is_layerfs(mount):
        raise AppError(f"cannot clean up incomplete remount at {root}: non-LayerFS OS mount present: {mount}")
    if ws := receipt.get("workspace"):
        inv = get_inventory(lfs)
        if inv.rows_for(workspace=ws) or inv.instances_for(workspace=ws):
            validate_workspace_identity(inv, workspace=ws, workspace_id=receipt.get("workspaceId"), path=root, branch=receipt["lfsBranch"], project=receipt["lfsProject"], require_live=False)
            _unmount_ws(lfs, ws, discard=True, label="incomplete rollback workspace")
            inv2 = get_inventory(lfs)
            if inv2.row_for(ws) or inv2.instance_for(ws):
                raise AppError(f"incomplete rollback workspace {ws} remains after unmount")
    if root not in _mounts(mounts_provider):
        _clear_ws_fields(receipt)
        save_receipt(config, receipt)
        log("repair", f"cleaned up incomplete remount rollback at {root}")

def _handle_stale_os_mount(lfs: Any, receipt: dict[str, Any], root: str, mount: dict[str, str], mounts_provider: MountsProvider | None, probe: FsProbe) -> None:
    if not mount_is_layerfs(mount):
        raise AppError(f"cannot remount {root}: non-LayerFS OS mount present: {mount}")
    if (fs_err := probe(root)) is None:
        raise AppError(f"cannot remount {root}: an OS mount is already present")
    if receipt.get("mountSource") and mount != receipt["mountSource"]:
        raise AppError(f"refusing to unmount changed mount at {root}: expected {receipt['mountSource']}, found {mount}")
    store, sandbox = str(receipt["lfsProject"]).split("/", 1)[0], lfs.sandbox_get()
    stopped, detail = daemon_stopped_evidence(sandbox, store)
    inv, ws = get_inventory(lfs), receipt.get("workspace")
    ws_live = (ws is not None and inv.instance_for(ws) is not None) or bool(inv.instances_for(path=root))
    if not (stopped or sandbox is None or not ws_live):
        raise AppError(f"refusing to unmount stale mount {root}: {detail}")
    unmount_stale_mount(root)
    if root in _mounts(mounts_provider):
        raise AppError(f"stale mount remains at {root} after unmount")
    log("repair", f"unmounted stale OS mount at {root} ({fs_err})")

def _clear_stale_workspace_no_mount(lfs: Any, receipt: dict[str, Any], root: str) -> None:
    workspace, inv = receipt.get("workspace"), get_inventory(lfs)
    if workspace:
        if inv.rows_for(workspace=workspace) or inv.instances_for(workspace=workspace):
            validate_workspace_identity(inv, workspace=workspace, workspace_id=receipt.get("workspaceId"), path=root, branch=receipt["lfsBranch"], project=receipt["lfsProject"], require_live=False)
            _unmount_ws(lfs, workspace, label="stale workspace")
            inv = get_inventory(lfs)
            if inv.row_for(workspace) or inv.instance_for(workspace):
                raise AppError(f"stale workspace {workspace} remains after unmount attempt")
        _clear_ws_fields(receipt)
    for other in inv.rows:
        if other.get("path") == root or (other.get("project") == receipt["lfsProject"] and other.get("branch") == receipt["lfsBranch"]):
            raise AppError(f"another workspace occupies {root} or {receipt['lfsProject']}/{receipt['lfsBranch']}: {other.get('workspace')}")

def _ensure_admin(config: dict[str, Any], receipt: dict[str, Any], root: str) -> tuple[str, bool, str | None]:
    repo, admin = config["repoRoot"], receipt.get("gitAdmin")
    if admin:
        try:
            validate_admin(repo, admin)
            admin = admin if os.path.isdir(admin) else None
        except AppError:
            admin = None
    if admin is None and (found := find_worktree_admin(repo, root)) is not None:
        validate_admin(repo, found)
        admin = found
    created = False
    if admin is None:
        branch_name = receipt.get("gitBranch")
        if not isinstance(branch_name, str) or not branch_name:
            raise AppError(f"cannot remount {root}: receipt has no git branch")
        if run_git(repo, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"], check=False).returncode != 0:
            raise AppError(f"cannot remount {root}: git branch {branch_name} is missing")
        admin, created = ensure_git_admin(config, root, branch_name, None)
    receipt["gitAdmin"] = admin
    return admin, created, (None if created else read_admin_lock_reason(admin))

def _ensure_git_pointer(lfs: Any, receipt: dict[str, Any], admin: str) -> None:
    desired, existing = f"gitdir: {admin}\n", lfs.file_read(receipt["lfsProject"], receipt["lfsBranch"], "/.git")
    text = (existing.get("text") if isinstance(existing.get("text"), str) else existing.get("content")) if isinstance(existing, dict) else None
    if text != desired:
        lfs.file_write(receipt["lfsProject"], receipt["lfsBranch"], "/.git", desired, "t3 worktree pointer repair")

def _wait_for_workspace_bind(lfs: Any, *, workspace: str, workspace_id: str, root: str, branch: str, project: str, mounts_provider: MountsProvider | None) -> tuple[dict[str, Any], dict[str, str]]:
    last_error: Exception | None = None
    for attempt in range(_BIND_ATTEMPTS):
        try:
            row, inst = validate_workspace_identity(get_inventory(lfs), workspace=workspace, workspace_id=workspace_id, path=root, branch=branch, project=project, require_live=True)
            mount = _mounts(mounts_provider).get(root)
            if row is None or inst is None or mount is None or not mount_is_layerfs(mount):
                raise AppError(f"workspace {workspace} or OS mount not live at {root}: {mount}")
            return row, mount
        except (AppError, OSError) as exc:
            last_error = exc
            if attempt + 1 < _BIND_ATTEMPTS:
                time.sleep(_BIND_DELAY_STEP * (attempt + 1))
    raise AppError(f"could not bind workspace {workspace} at {root}: {last_error}")

def _reconcile_head_after_remount(root: str, admin: str, receipt: dict[str, Any], *, reason: str, loss_window: dict[str, Any]) -> dict[str, Any]:
    head_sha = inspect_worktree_head_state(root, admin).head_sha
    snapshot_head, changes_since = receipt.get("lastSnapshotGitHead"), loss_window.get("changesSince")
    loss_note = f"unsnapshotted changes made after {changes_since} were discarded" if changes_since else "unsnapshotted changes (snapshot time unknown) were discarded"
    rec: dict[str, Any] = {"at": utc_now(), "reason": reason, **loss_window, "currentHead": head_sha, "headConsistent": None, "syncedToHead": False, "headConflict": False}
    if not snapshot_head or snapshot_head == head_sha:
        refresh_worktree_index(root)
        rec.update(headComparison="unknown_legacy", message=f"recovered without lastSnapshotGitHead (legacy receipt); {loss_note}") if not snapshot_head else rec.update(headComparison="matched", headConsistent=True, message=f"recovered from snapshot matching HEAD; {loss_note}")
        return rec
    res = sync_worktree_to_head_if_clean_index(root, admin)
    if res.synced:
        refresh_worktree_index(root)
        proc = run_git(root, ["status", "--porcelain"], env={"GIT_DIR": admin, "GIT_WORK_TREE": root}, check=False)
        residual = [ln for ln in proc.stdout.decode("utf-8", "replace").splitlines() if ln] if proc.returncode == 0 else []
        rec.update(headComparison="diverged", headConsistent=True, syncedToHead=True, previousSnapshotHead=snapshot_head, restoredHead=head_sha, residualStatus=residual, message=f"recovered from older snapshot {snapshot_head} and synced tracked files to HEAD {head_sha}; {loss_note}")
        if proc.returncode != 0:
            rec["residualStatusError"] = proc.stderr.decode("utf-8", "replace").strip()
            log("warn", f"git status --porcelain failed after HEAD sync for {root}: {rec['residualStatusError']}")
        return rec
    rec.update(headComparison="diverged", headConsistent=False, headConflict=True, conflictReason=res.reason, previousSnapshotHead=snapshot_head, restoredHead=None, message=f"HEAD {head_sha} differs from snapshot {snapshot_head}, refused to reset ({res.reason}); {loss_note}")
    log("warn", f"remounted {root} with HEAD conflict ({res.reason}): snapshot={snapshot_head}, HEAD={head_sha}; refusing to reset")
    return rec

def remount_lost_workspace(config: dict[str, Any], lfs: Any, receipt: dict[str, Any], *, reason: str, mounts_provider: MountsProvider | None = None, fs_probe: FsProbe | None = None) -> dict[str, Any]:
    """Remount a lost/stale workspace, reconcile HEAD safely, and repair external symlinks."""
    probe = fs_probe or mount_fs_error
    loss_window = {"changesSince": (receipt.get("lastSnapshotAt") or receipt.get("mountedAt") or receipt.get("createdAt")) or None, "lastSnapshotAt": receipt.get("lastSnapshotAt") or None, "lastSnapshotCommit": receipt.get("lastSnapshotCommit"), "mountedAt": receipt.get("mountedAt") or None}
    home = layerfs_home(lfs)
    if config.get("home") and real(config["home"]) != home:
        raise AppError(f"config LayerFS home {config['home']} does not match current home {home}")
    validate_receipt(receipt, config, home)
    root = norm_abs(receipt["root"])
    _cleanup_pending_rollback(config, lfs, receipt, root, mounts_provider)
    if (mount := _mounts(mounts_provider).get(root)) is not None:
        _handle_stale_os_mount(lfs, receipt, root, mount, mounts_provider, probe)
        if receipt.get("rollbackPending"):
            _clear_ws_fields(receipt)
            save_receipt(config, receipt)
    if not os.path.lexists(root):
        raise AppError(f"cannot remount {root}: mountpoint directory is missing")
    st = os.lstat(root)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or not directory_is_empty(root):
        raise AppError(f"cannot remount {root}: mountpoint must be an empty real directory")
    ident = dir_identity(root)
    if receipt.get("directory") and receipt["directory"] != ident:
        log("warn", f"adopting recreated empty mountpoint {root} during remount")
    receipt["directory"] = ident
    br = lfs.branch_get(receipt["lfsProject"], receipt["lfsBranch"])
    if br is None:
        raise AppError(f"LayerFS branch {receipt['lfsProject']}/{receipt['lfsBranch']} is missing")
    if receipt.get("lfsBranchId") and br.get("id") != receipt["lfsBranchId"]:
        raise AppError(f"LayerFS branch instance changed for {receipt['lfsProject']}/{receipt['lfsBranch']}: expected {receipt['lfsBranchId']}, found {br.get('id')}")
    _clear_stale_workspace_no_mount(lfs, receipt, root)
    admin, had_external_lock, ws_name, ws_handle, ws_id = None, False, None, None, None
    try:
        admin, admin_created, orig_lock = _ensure_admin(config, receipt, root)
        had_external_lock = (not admin_created) and (orig_lock not in (None, ADMIN_LOCK_CREATE))
        _ensure_git_pointer(lfs, receipt, admin)
        ws_name = f"wt-{receipt['id']}-{nonce(3)}"
        _clear_ws_fields(receipt)
        receipt.update(phase="mounting", workspaceName=ws_name, workspace=f"host:{ws_name}", adminLocked=True)
        save_receipt(config, receipt)
        out = lfs.workspace_mount(receipt["lfsProject"], receipt["lfsBranch"], root, ws_name, writeback=writeback_enabled(config))
        ws_handle = out.get("workspace") if out.get("workspace") == f"host:{ws_name}" else None
        ws_id = out.get("id") if isinstance(out.get("id"), str) and out.get("id") else None
        if ws_handle is None or nfc_path(str(out.get("path") or "")) != root or out.get("branch") != receipt["lfsBranch"] or not ws_id:
            raise AppError(f"unexpected remount response: {out}")
        receipt["workspaceId"] = ws_id
        save_receipt(config, receipt)
        row, mount_source = _wait_for_workspace_bind(lfs, workspace=ws_handle, workspace_id=ws_id, root=root, branch=receipt["lfsBranch"], project=receipt["lfsProject"], mounts_provider=mounts_provider)
        receipt.update(phase="mounted", mountSource=mount_source, listedAt=row.get("mounted_at"), mountedAt=utc_now(), lastError=None)
        save_receipt(config, receipt)
        recovery = _reconcile_head_after_remount(root, admin, receipt, reason=reason, loss_window=loss_window)
        checks = ensure_external_links(config, receipt)
        if checks:
            recovery["externalLinks"] = [{"relPath": c.rel_path, "status": c.status, "targetPath": c.target_path} for c in checks]
            if conflicts := [c for c in checks if c.status in ("real_dir_conflict", "file_conflict")]:
                recovery["externalLinkConflicts"] = [{"relPath": c.rel_path, "status": c.status, "linkPath": c.link_path, "detail": c.detail} for c in conflicts]
                for c in conflicts:
                    log("warn", f"external dir conflict after remount at {c.link_path} ({c.status}): {c.detail}")
        if current_branch := read_admin_head_branch(admin):
            receipt["gitBranch"] = current_branch
        if not had_external_lock:
            unlock_admin(admin)
        receipt.pop("rollbackPending", None)
        receipt.update(adminLocked=False, lastRecovery=recovery)
        save_receipt(config, receipt)
        log("repair", f"remounted {ws_handle} at {root} ({reason})")
        return {"status": "remounted", "workspace": ws_handle, "root": root, "changesSince": recovery.get("changesSince"), "lastRecovery": recovery, "externalLinks": [{"relPath": c.rel_path, "status": c.status, "targetPath": c.target_path, "detail": c.detail} for c in checks]}
    except BaseException as exc:
        with contextlib.suppress(Exception):
            cleaned, rollback_ws = True, (ws_handle or (f"host:{ws_name}" if ws_name else None))
            if rollback_ws:
                try:
                    inv2 = get_inventory(lfs)
                    if inv2.row_for(rollback_ws) or inv2.instance_for(rollback_ws):
                        _unmount_ws(lfs, rollback_ws, discard=True, label="rollback workspace")
                    inv3 = get_inventory(lfs)
                    inst3 = inv3.instance_for(rollback_ws)
                    if ws_id is None and inst3 is not None and isinstance(inst3.get("id"), str):
                        ws_id = inst3["id"]
                    cleaned = inv3.row_for(rollback_ws) is None and inst3 is None and root not in _mounts(mounts_provider)
                except Exception as cleanup_exc:
                    cleaned = False
                    log("error", f"remount rollback cleanup failed for {root}: {cleanup_exc}")
            if admin and not had_external_lock:
                with contextlib.suppress(Exception):
                    unlock_admin(admin)
            if cleaned:
                _clear_ws_fields(receipt)
                receipt.update(phase="mounted", adminLocked=False, lastError=str(exc))
            else:
                receipt.update(phase="mounted", workspace=rollback_ws, workspaceName=ws_name, workspaceId=ws_id, mountSource=None, listedAt=None, adminLocked=False, rollbackPending=True, lastError=str(exc))
            save_receipt(config, receipt)
        raise


def _patrol_external_links(
    paths: Paths, config: dict[str, Any], receipt: dict[str, Any], state: WatchState,
    *, now: float, interval: float, mounts_provider: MountsProvider | None, probe: FsProbe, summary: dict[str, Any],
) -> None:
    raw = receipt.get("externalDirs")
    if not (config.get("externalDirs") if raw is None else raw):
        return
    root, checks = norm_abs(receipt["root"]), inspect_external_links(config, receipt)
    if any(c.status in ("missing", "wrong_target") for c in checks):
        with file_lock(paths.locks / f"worktree-{receipt['id']}.lock", timeout=30.0):
            if maintenance_active(paths) or (fresh := load_receipt(config, root)) is None or not _cheap_healthy(fresh, _mounts(mounts_provider), probe):
                return
            checks = ensure_external_links(config, fresh)
        for c in checks:
            if c.status in ("created", "relinked"):
                summary["linksRepaired"].append({"root": root, "relPath": c.rel_path, "status": c.status, "targetPath": c.target_path})
                log("repair", f"repaired external link {c.link_path} -> {c.target_path} ({c.status})")
    cooldown = max(_CONFLICT_WARN_COOLDOWN, float(interval) * 30.0)
    for c in checks:
        key = f"{root}|{c.rel_path}"
        if c.status in ("real_dir_conflict", "file_conflict"):
            warned = now >= state.conflict_warned.get(key, 0.0)
            if warned:
                log("warn", f"external dir conflict at {c.link_path} ({c.status}): {c.detail}; refusing to delete")
                state.conflict_warned[key] = now + cooldown
            summary["linkConflicts"].append({"root": root, "relPath": c.rel_path, "status": c.status, "warned": warned})
        else:
            state.conflict_warned.pop(key, None)


def _check_maintenance_pause(paths: Paths, st: WatchState, summary: dict[str, Any]) -> bool:
    if not maintenance_active(paths):
        return False
    if not st.maintenance_paused:
        marker = read_maintenance(paths) or {}
        log("watch", f"paused for LayerFS maintenance (plan {marker.get('planId')}, phase {marker.get('phase')})")
        st.maintenance_paused = True
    summary["paused"] = True
    return True


def watch_once(
    paths: Paths, *, interval: float = 1.0, state: WatchState | None = None,
    lfs_factory: Callable[[dict[str, Any]], Any] = LayerFS,
    mounts_provider: MountsProvider | None = None, fs_probe: FsProbe | None = None,
) -> dict[str, Any]:
    """Run one watch patrol cycle across all configs and receipts."""
    st, probe = (state if state is not None else WatchState()), (fs_probe or mount_fs_error)
    summary: dict[str, Any] = {"paused": False, "remounted": [], "linksRepaired": [], "linkConflicts": [], "removed": [], "errors": [], "skipped": []}
    if _check_maintenance_pause(paths, st, summary):
        return summary
    if st.maintenance_paused:
        log("watch", "resumed after LayerFS maintenance")
        st.maintenance_paused = False
    configs, _ = all_configs(paths=paths)
    config_by_repo = {real(c["repoRoot"]): c for c in configs if isinstance(c.get("repoRoot"), str) and c["repoRoot"]}
    mounts = _mounts(mounts_provider)

    for receipt_file in sorted(paths.receipts.glob("*.json")):
        if _check_maintenance_pause(paths, st, summary):
            break
        try:
            receipt = read_json(receipt_file)
        except (ValueError, OSError) as exc:
            log("warn", f"watch skipped unreadable receipt {receipt_file}: {exc}")
            summary["skipped"].append(str(receipt_file))
            continue
        rid, raw_root, raw_repo = (receipt.get("id"), receipt.get("root"), receipt.get("repoRoot")) if isinstance(receipt, dict) else (None, None, None)
        if not isinstance(receipt, dict) or not isinstance(raw_root, str) or not raw_root or "\x00" in raw_root or not isinstance(raw_repo, str) or not raw_repo or "\x00" in raw_repo or not isinstance(rid, str) or not _RECEIPT_ID_RE.fullmatch(rid):
            log("warn", f"watch skipped malformed/orphan receipt {receipt_file}")
            summary["skipped"].append(str(receipt_file))
            continue
        root, config = norm_abs(raw_root), config_by_repo.get(real(raw_repo))
        if config is None:
            log("warn", f"watch skipped orphan receipt {receipt_file}: no config for {raw_repo}")
            summary["skipped"].append(root)
            continue
        if rid != receipt_file.stem:
            log("warn", f"watch skipped receipt {receipt_file}: id {rid!r} does not match filename stem {receipt_file.stem!r}")
            summary["skipped"].append(str(receipt_file))
            continue
        phase, now = receipt.get("phase"), time.monotonic()
        if phase == "removing_root":
            if now < st.removal_backoff.get(root, 0.0):
                continue
            try:
                with file_lock(paths.locks / f"project-{project_key(config)}.lock", timeout=60.0), file_lock(paths.locks / f"worktree-{rid}.lock", timeout=30.0):
                    if maintenance_active(paths) or (fresh := load_receipt(config, root)) is None or fresh.get("phase") != "removing_root":
                        continue
                    if root in _mounts(mounts_provider):
                        raise AppError(f"cannot finalize removing_root {root}: OS mount is still present")
                    if os.path.lexists(root):
                        safe_rmdir(root, expected=fresh.get("directory"))
                    cleanup_external_dirs(config, fresh)
                    forget_receipt(config, fresh)
                st.clear(root, removal=True)
                summary["removed"].append(root)
                log("watch", f"finished interrupted removal for {root}")
            except Exception as exc:
                attempts = st.removal_attempts.get(root, 0) + 1
                st.removal_attempts[root] = attempts
                delay, now_err, err_msg = _backoff_delay(interval, attempts), time.monotonic(), str(exc)
                st.removal_backoff[root] = now_err + delay
                prev_until, prev_msg = st.removal_error_logged.get(root, (0.0, ""))
                logged = now_err >= prev_until or err_msg != prev_msg
                if logged:
                    st.removal_error_logged[root] = (now_err + max(_CONFLICT_WARN_COOLDOWN, float(interval) * 30.0), err_msg)
                    log("error", f"watch removal recovery failed for {root} (attempt {attempts}, retry in {delay:.1f}s): {err_msg}")
                summary["errors"].append({"root": root, "action": "finalize_removal", "error": err_msg, "attempts": attempts, "retryIn": delay, "logged": logged})
            continue
        if phase != "mounted":
            continue
        if _cheap_healthy(receipt, mounts, probe):
            st.clear(root)
            try:
                _patrol_external_links(paths, config, receipt, st, now=now, interval=interval, mounts_provider=mounts_provider, probe=probe, summary=summary)
            except Exception as exc:
                summary["errors"].append({"root": root, "action": "external_links", "error": str(exc)})
                log("error", f"watch external link patrol failed for {root}: {exc}")
            continue
        if now < st.remount_backoff.get(root, 0.0):
            continue
        try:
            with file_lock(paths.locks / f"project-{project_key(config)}.lock", timeout=60.0), file_lock(paths.locks / f"worktree-{rid}.lock", timeout=30.0):
                if maintenance_active(paths) or (fresh := load_receipt(config, root)) is None or fresh.get("phase") != "mounted":
                    continue
                mounts2 = _mounts(mounts_provider)
                if _cheap_healthy(fresh, mounts2, probe):
                    st.clear(root)
                    continue
                mount2 = mounts2.get(root)
                reason = "watcher retrying incomplete remount rollback" if fresh.get("rollbackPending") else ("watcher detected lost mount" if mount2 is None else ("watcher detected stale mount" if probe(root) is not None else "watcher detected mount source mismatch"))
                res = remount_lost_workspace(config, lfs_factory(config), fresh, reason=reason, mounts_provider=mounts_provider, fs_probe=fs_probe)
            st.clear(root)
            summary["remounted"].append(res)
        except Exception as exc:
            attempts = st.remount_attempts.get(root, 0) + 1
            st.remount_attempts[root], delay = attempts, _backoff_delay(interval, attempts)
            st.remount_backoff[root] = time.monotonic() + delay
            summary["errors"].append({"root": root, "action": "remount", "error": str(exc), "attempts": attempts, "retryIn": delay})
            log("error", f"watch repair failed for {root} (attempt {attempts}, retry in {delay:.1f}s): {exc}")
    return summary


@contextlib.contextmanager
def _acquire_watch_lock(paths: Paths) -> Iterator[bool]:
    lock_path = paths.root / "watch.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        yield False
        return
    except BaseException:
        os.close(fd)
        raise
    try:
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        yield True
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

def _watch_lock_is_held(lock_path: Path) -> bool:
    try:
        fd = os.open(str(lock_path), os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)

def _read_process_uid_and_cmd(pid: int) -> tuple[int, list[str]] | None:
    if is_macos():
        try:
            proc = subprocess.run(["ps", "-p", str(pid), "-o", "uid=,args="], capture_output=True, text=True, env=clean_env(), timeout=5.0)
            parts = proc.stdout.strip().split(None, 1)
            if proc.returncode != 0 or not parts:
                return None
            uid, raw = int(parts[0]), (parts[1] if len(parts) > 1 else "")
            try:
                return uid, shlex.split(raw)
            except ValueError:
                return uid, raw.split()
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None
    try:
        return os.stat(f"/proc/{pid}").st_uid, [p.decode("utf-8", "replace") for p in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\x00") if p]
    except OSError:
        return None

def watch_process_info(paths: Paths) -> dict[str, Any] | None:
    """Inspect whether a watch daemon for `paths` is currently running."""
    pid_file, lock_file = paths.root / "watch.pid", paths.root / "watch.lock"
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
        if pid <= 1:
            return None
        os.kill(pid, 0)
    except (OSError, ValueError):
        return None
    if not _watch_lock_is_held(lock_file) or (info := _read_process_uid_and_cmd(pid)) is None or info[0] != os.getuid():
        return None
    cmd, interval = info[1], 1.0
    if "--interval" in cmd:
        with contextlib.suppress(ValueError, IndexError):
            interval = max(0.05, float(cmd[cmd.index("--interval") + 1]))
    return {"pid": pid, "cmdline": cmd, "interval": interval, "pidFile": str(pid_file), "lockFile": str(lock_file), "running": True}

def watch_loop(interval: float = 1.0, *, paths: Paths | None = None, lfs_factory: Callable[[dict[str, Any]], Any] = LayerFS, mounts_provider: MountsProvider | None = None, fs_probe: FsProbe | None = None, max_iterations: int | None = None, enable_automation: bool = True, automation_scheduler: Any | None = None) -> int:
    """Run the single-instance watch loop with graceful SIGTERM/SIGINT shutdown."""
    resolved_paths = paths or Paths()
    init_logging(resolved_paths)
    step, stop, pid_file, state = max(0.05, float(interval)), False, resolved_paths.root / "watch.pid", WatchState()
    if automation_scheduler is not None:
        scheduler = automation_scheduler
    elif enable_automation:
        from .automation import AutomationScheduler
        scheduler = AutomationScheduler(resolved_paths)
    else:
        scheduler = None
    def _handle_stop(_signum: int, _frame: Any) -> None:
        nonlocal stop
        stop = True
    install = threading.current_thread() is threading.main_thread()
    prev_term = signal.signal(signal.SIGTERM, _handle_stop) if install else None
    prev_int = signal.signal(signal.SIGINT, _handle_stop) if install else None
    try:
        with _acquire_watch_lock(resolved_paths) as acquired:
            if not acquired:
                log("watch", "another watch process already holds watch.lock; exiting")
                return 0
            write_text_atomic(pid_file, f"{os.getpid()}\n")
            log("watch", f"started pid={os.getpid()} interval={step}s")
            iterations = 0
            try:
                while not stop and (max_iterations is None or iterations < max_iterations):
                    try:
                        watch_once(resolved_paths, interval=step, state=state, lfs_factory=lfs_factory, mounts_provider=mounts_provider, fs_probe=fs_probe)
                    except Exception as exc:
                        log("error", f"watch iteration failed: {exc}")
                    if scheduler is not None and not stop:
                        try:
                            scheduler.tick()
                        except Exception as exc:
                            log("error", f"watch automation tick failed: {exc}")
                    iterations += 1
                    if stop or (max_iterations is not None and iterations >= max_iterations):
                        break
                    deadline = time.monotonic() + step
                    while not stop and time.monotonic() < deadline:
                        time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
            finally:
                if scheduler is not None:
                    with contextlib.suppress(Exception):
                        scheduler.shutdown()
                with contextlib.suppress(OSError):
                    if pid_file.exists() and pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
                        pid_file.unlink(missing_ok=True)
                log("watch", f"stopped pid={os.getpid()}")
        return 0
    finally:
        if install:
            for sig, prev in ((signal.SIGTERM, prev_term), (signal.SIGINT, prev_int)):
                if prev is not None:
                    signal.signal(sig, prev)
