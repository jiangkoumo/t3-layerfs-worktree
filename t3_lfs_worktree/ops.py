"""Operations layer: status, doctor, gc, atomic runtime upgrade, and service install."""

from __future__ import annotations

import contextlib, fcntl, inspect, json, os, platform, plistlib, re, resource, shutil, stat, sys, tempfile, time
from pathlib import Path
from typing import Any, Callable

from .automation import AUTO_ONBOARD_CONFIG_FILE, auto_baseline_status, auto_onboard_status
from .baseline import baseline_status
from .config import (
    INSTALL_COMMAND_NAME, LAUNCHD_LABEL, LAUNCH_AGENT_NAME, SYSTEMD_UNIT_NAME, TMP_DIR_PREFIXES,
    Paths, all_configs, clear_maintenance, file_lock, forget_receipt, init_logging, is_linux,
    is_macos, load_receipt, log, maintenance_active, nfc_path, nonce, norm_abs, normalize_external_dirs,
    normalize_external_dirs_root, path_id, path_is_within, project_key, read_json, read_maintenance,
    real, require_no_maintenance, save_config, save_receipt, utc_now, validate_receipt,
    write_maintenance, write_text_atomic, writeback_enabled,
)
from .contracts import ExternalLinkCheck
from .errors import AppError, Refusal
from .external_dirs import cleanup_external_dirs, ensure_external_links, inspect_external_links
from .git_ops import (
    EXCLUDE_BLOCK_END, EXCLUDE_BLOCK_START, cleanup_stale_layout_admins, git_common_dir,
    refresh_worktree_index, sync_managed_excludes,
)
from .layerfs import (
    LayerFS, get_inventory, host_workspace_capacity, layerfs_home, live_daemon_stopped,
    receipt_is_healthy, systemd_scope_available, validate_workspace_identity,
)
from .lifecycle import snapshot_layout
from .mounts import (
    dir_identity, directory_is_empty, mount_is_layerfs, parse_mountinfo, rmtree_readonly,
    rmtree_readonly_quiet, safe_rmdir,
)
from .watch import remount_lost_workspace, watch_process_info

MountsProvider = Callable[[], dict[str, dict[str, str]]]
_RECEIPT_ID_RE = re.compile(r"^[0-9a-f]{16}$")
_JOURNALED_TMP_PREFIXES = ("tsync-", "bsync-")
_OWNED_TMP_PREFIXES = TMP_DIR_PREFIXES + ("baseline-export-", "baseline-idx-", ".t3-lfs-")
DEFAULT_TMP_MIN_AGE_SECONDS = 3600.0
DEFAULT_UPGRADE_STOP_TIMEOUT = 95.0
_EXCLUDE_META_MARKER = "# t3-lfs-worktree: no-trailing-newline"
_STORE_DIR_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _resolve_store_dir(home: str, store: str) -> str:
    """Resolve LayerFS store directory under <home>/store/<store> (with legacy <home>/stores/<store> fallback)."""
    if not isinstance(store, str) or store in (".", "..") or not _STORE_DIR_NAME_RE.fullmatch(store):
        raise AppError(f"invalid LayerFS store name for backup: {store!r}")
    real_home = real(home)
    for parent_name in ("store", "stores"):
        parent_dir = os.path.join(home, parent_name)
        candidate = os.path.join(parent_dir, store)
        if os.path.lexists(candidate):
            if os.path.islink(parent_dir) or os.path.islink(candidate) or not os.path.isdir(candidate):
                raise AppError(f"store directory is not a real directory for backup: {candidate}")
            if not path_is_within(home, candidate) or not path_is_within(real_home, real(candidate)):
                raise AppError(f"store directory escapes LayerFS home: {candidate}")
            return candidate
    raise AppError(f"store directory does not exist for backup: {os.path.join(home, 'store', store)}")


def _mounts(provider: MountsProvider | None) -> dict[str, dict[str, str]]: return provider() if provider is not None else parse_mountinfo()
def _bundle_arch() -> str: return "x86_64" if (m := platform.machine().lower()) in ("x86_64", "amd64") else ("aarch64" if m in ("aarch64", "arm64") else m)
def _store_of(cfg: dict[str, Any]) -> str: return str(cfg.get("store") or str(cfg.get("lfsProject") or "").split("/", 1)[0])

def _host_machine_info(lfs: Any, *, store: str | None = None, sandbox: dict[str, Any] | None = None) -> tuple[str | None, int | None]:
    preferred, machines = ("macos-host" if is_macos() else "linux-host"), lfs.machine_list()
    chosen = next((m for m in machines if m.get("machine") == preferred or m.get("platform") == preferred), None) or next((m for m in machines if isinstance(m.get("machine"), str) and m["machine"].endswith("-host")), None)
    if chosen is None: return None, None
    name = str(chosen.get("machine") or "")
    return name, host_workspace_capacity(lfs, name, store=store, machines=machines, sandbox=sandbox)

def _serialize_link(c: ExternalLinkCheck) -> dict[str, Any]:
    return {"relPath": c.rel_path, "linkPath": c.link_path, "targetPath": c.target_path, "status": c.status, **({"actualTarget": c.actual_target} if c.actual_target is not None else {}), **({"detail": c.detail} if c.detail is not None else {})}

def _recovery_has_conflict(rec: Any) -> bool:
    return isinstance(rec, dict) and bool(rec.get("synced") is False or rec.get("headConflict") is True or (rec.get("headComparison") == "diverged" and not rec.get("syncedToHead")))

def _load_all_receipts(paths: Paths) -> list[tuple[Path, dict[str, Any] | None, str | None]]:
    out: list[tuple[Path, dict[str, Any] | None, str | None]] = []
    for f in sorted(paths.receipts.glob("*.json")):
        try: data = read_json(f); out.append((f, data, None) if isinstance(data, dict) else (f, None, "receipt is not a JSON object"))
        except Exception as exc: out.append((f, None, str(exc)))
    return out

def _load_repo_maps(paths: Paths, lfs_factory: Callable[[dict[str, Any]], Any]) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, Any]]:
    configs, _ = all_configs(paths=paths)
    by_repo = {real(c["repoRoot"]): c for c in configs if c.get("repoRoot")}
    return configs, by_repo, {repo: lfs_factory(cfg) for repo, cfg in by_repo.items()}

def _managed_excludes_status(repo_root: str, external_dirs: list[str]) -> tuple[bool, str | None]:
    normalized = normalize_external_dirs(external_dirs)
    try: exclude_path = Path(git_common_dir(repo_root)) / "info" / "exclude"
    except AppError as exc: return False, str(exc)
    try: raw = exclude_path.read_bytes().decode("utf-8", "replace") if exclude_path.exists() else ""
    except OSError as exc: return False, f"cannot read {exclude_path}: {exc}"
    lines = raw.splitlines()
    starts, ends = [i for i, ln in enumerate(lines) if ln.strip() == EXCLUDE_BLOCK_START], [i for i, ln in enumerate(lines) if ln.strip() == EXCLUDE_BLOCK_END]
    if len(starts) != len(ends) or len(starts) > 1 or (starts and ends[0] < starts[0]): return False, f"malformed managed exclude block in {exclude_path}"
    if not normalized: return (not starts), (None if not starts else f"stale managed exclude block in {exclude_path}")
    if not starts: return False, f"missing managed exclude block in {exclude_path}"
    entries, expected = [ln.strip() for ln in lines[starts[0] + 1 : ends[0]] if ln.strip() and ln.strip() != _EXCLUDE_META_MARKER], [f"/{rel}" for rel in normalized]
    return (entries == expected), (None if entries == expected else f"managed excludes differ in {exclude_path}: expected {expected}, found {entries}")

def _fsync_dir(path: str) -> None:
    dfd = os.open(path, os.O_RDONLY)
    try: os.fsync(dfd)
    finally: os.close(dfd)

def _fsync_tree(root: str) -> None:
    for cur, _dirs, files in os.walk(root, followlinks=False):
        for fname in files:
            if stat.S_ISREG(os.lstat(fpath := os.path.join(cur, fname)).st_mode):
                with open(fpath, "rb") as fh: os.fsync(fh.fileno())
        _fsync_dir(cur)

def status_report(paths: Paths | None = None, *, lfs_factory: Callable[[dict[str, Any]], Any] = LayerFS, mounts_provider: MountsProvider | None = None) -> dict[str, Any]:
    """Read-only summary of maintenance, watch daemon, platform limits, repos, and receipts."""
    rpaths = paths or Paths()
    maint, watch_info = read_maintenance(rpaths), watch_process_info(rpaths)
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        nofile: dict[str, int] | None = {"soft": int(soft), "hard": int(hard)}
    except (OSError, ValueError):
        nofile = None
    plat_info = {"system": sys.platform, "platform": platform.system(), "nofile": nofile, "systemdScopeAvailable": systemd_scope_available()}
    configs, config_by_repo, lfs_by_repo = _load_repo_maps(rpaths, lfs_factory)
    try: mounts, mounts_err = _mounts(mounts_provider), None
    except Exception as exc: mounts, mounts_err = {}, str(exc)

    all_warnings: list[str] = []
    if maint is not None: all_warnings.append(f"maintenance active (plan {maint.get('planId')}, phase {maint.get('phase')})")
    if mounts_err: all_warnings.append(f"mount table probe failed: {mounts_err}")

    inv_by_repo: dict[str, Any] = {}
    repos_out: list[dict[str, Any]] = []
    for cfg in configs:
        lfs, store, rwarns = lfs_by_repo[real(cfg["repoRoot"])], _store_of(cfg), []
        host_machine, host_ws_actual, store_fmt, base_info = None, None, None, None
        try:
            host_machine, host_ws_actual = _host_machine_info(lfs, store=store)
            if host_ws_actual is not None and host_ws_actual < cfg["workspaceCapacity"]:
                rwarns.append(f"host machine {host_machine} workspaces capacity is {host_ws_actual} (< configured {cfg['workspaceCapacity']}); run `t3-lfs-worktree doctor --fix` and restart LayerFS daemon to take effect")
        except Exception as exc: rwarns.append(f"machine_list query failed: {exc}")
        try: store_fmt = lfs.store_get_format(store)
        except Exception as exc: rwarns.append(f"store_get_format({store}) failed: {exc}")
        try: base_info = baseline_status(cfg, lfs)
        except Exception as exc: rwarns.append(f"baseline_status failed: {exc}")
        all_warnings.extend(rwarns)
        repos_out.append({
            "repoRoot": cfg["repoRoot"], "lfsProject": cfg.get("lfsProject"), "layerfsBin": cfg.get("layerfsBin"),
            "layerfsRoot": cfg.get("layerfsRoot"), "layerfsRuntime": cfg.get("layerfsRuntime"), "writeback": writeback_enabled(cfg),
            "workspaceCapacity": cfg["workspaceCapacity"], "keepBranchOnRemove": cfg["keepBranchOnRemove"],
            "externalDirs": list(cfg["externalDirs"]), "externalDirsRoot": cfg["externalDirsRoot"],
            "hostMachine": host_machine, "hostWorkspacesActual": host_ws_actual, "storeFormat": store_fmt, "baseline": base_info, "warnings": rwarns,
        })

    receipts_out: list[dict[str, Any]] = []
    for rfile, rec, read_err in _load_all_receipts(rpaths):
        if rec is None:
            msg = f"malformed receipt {rfile}: {read_err}"; all_warnings.append(msg)
            receipts_out.append({"root": str(rfile), "phase": "corrupt", "healthy": False, "mounted": False, "warnings": [msg]})
            continue
        root = norm_abs(rec["root"]) if isinstance(rec.get("root"), str) and rec["root"] else str(rfile)
        repo_raw = rec.get("repoRoot")
        cfg = config_by_repo.get(real(repo_raw)) if isinstance(repo_raw, str) and repo_raw else None
        mounted = root in mounts and mount_is_layerfs(mounts.get(root))
        healthy, ext_links, rwarns = False, [], []
        if cfg is None:
            rwarns.append(f"orphan receipt {root}: no repository config for {repo_raw!r}")
        else:
            repo_real = real(cfg["repoRoot"])
            lfs = lfs_by_repo[repo_real]
            if repo_real not in inv_by_repo:
                with contextlib.suppress(Exception): inv_by_repo[repo_real] = get_inventory(lfs)
            healthy = receipt_is_healthy(cfg, lfs, rec, inv=inv_by_repo.get(repo_real), mounts=mounts)
            if mounted:
                try: ext_links = [_serialize_link(c) for c in inspect_external_links(cfg, rec)]
                except Exception as exc: rwarns.append(f"external links inspection failed: {exc}")
        phase = rec.get("phase")
        if phase == "mounted" and not healthy: rwarns.append(f"mounted worktree {root} is unhealthy or mount lost")
        elif phase != "mounted": rwarns.append(f"worktree {root} is in non-mounted phase {phase!r}")
        for lnk in ext_links:
            if lnk["status"] == "real_dir_conflict":
                rwarns.append(f"external dir {lnk['relPath']!r} at {root} is a real_dir_conflict; when idle run `t3-lfs-worktree doctor --fix` to migrate to APFS")
            elif lnk["status"] in ("missing", "wrong_target", "file_conflict"):
                rwarns.append(f"external dir {lnk['relPath']!r} at {root} status={lnk['status']}: {lnk.get('detail')}")
        last_rec = rec.get("lastRecovery")
        if _recovery_has_conflict(last_rec):
            rwarns.append(f"worktree {root} has unsynced HEAD recovery conflict: {last_rec.get('message') or last_rec.get('conflictReason') or 'manual review required'}")
        orphans = list(rec.get("orphanBranches") or [])
        if orphans: rwarns.append(f"worktree {root} has uncleaned orphanBranches: {orphans}")
        if rec.get("lastError"): rwarns.append(f"worktree {root} lastError: {rec['lastError']}")
        all_warnings.extend(rwarns)
        receipts_out.append({
            "id": rec.get("id"), "root": root, "phase": phase, "lfsProject": rec.get("lfsProject"), "lfsBranch": rec.get("lfsBranch"),
            "workspace": rec.get("workspace"), "healthy": healthy, "mounted": mounted, "lastSnapshotCommit": rec.get("lastSnapshotCommit"),
            "lastSnapshotAt": rec.get("lastSnapshotAt"), "lastSnapshotGitHead": rec.get("lastSnapshotGitHead"), "lastRecovery": last_rec,
            "externalLinks": ext_links, "orphanBranches": orphans, "lastError": rec.get("lastError"), "warnings": rwarns,
        })
    return {"maintenance": maint, "watch": watch_info, "platform": plat_info, "autoOnboard": auto_onboard_status(rpaths), "autoBaseline": auto_baseline_status(rpaths), "repositories": repos_out, "receipts": receipts_out, "warnings": all_warnings}


def _check_apfs_chain(ext_root: str, rel_parts: list[str], *, require_exist_until: int = 0) -> str | None:
    """Return an error reason if ext_root or any existing segment in rel_parts is a symlink or escapes ext_root."""
    if os.path.lexists(ext_root):
        try: st = os.lstat(ext_root)
        except OSError as exc: return f"cannot stat externalDirsRoot {ext_root}: {exc}"
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return f"refusing migration: externalDirsRoot {ext_root} is a symlink or non-directory"
    elif require_exist_until > 0:
        return f"refusing migration: externalDirsRoot {ext_root} does not exist"
    ext_real, cur = real(ext_root), ext_root
    for idx, part in enumerate(rel_parts):
        cur = os.path.join(cur, part)
        if not os.path.lexists(cur):
            return f"expected APFS parent missing: {cur}" if idx < require_exist_until else None
        try: st = os.lstat(cur)
        except OSError as exc: return f"cannot stat APFS path {cur}: {exc}"
        if stat.S_ISLNK(st.st_mode): return f"refusing migration through symlink in APFS target hierarchy: {cur}"
        if idx < len(rel_parts) - 1 and not stat.S_ISDIR(st.st_mode): return f"non-directory component in APFS target hierarchy: {cur}"
        if not path_is_within(ext_real, real(cur)): return f"refusing migration: APFS path {cur} escapes externalDirsRoot {ext_root}"
    return None

def _migrate_real_dir_conflict(cfg: dict[str, Any], check: ExternalLinkCheck, *, rec: dict[str, Any] | None = None) -> tuple[bool, str]:
    """Safely migrate a real mount dir into an absent/empty APFS target before deleting source."""
    link_path, target_path, ext_root = norm_abs(check.link_path), norm_abs(check.target_path), normalize_external_dirs_root(cfg.get("externalDirsRoot"))
    if not path_is_within(ext_root, target_path) or target_path == ext_root:
        return False, f"refusing migration: APFS target {target_path} escapes externalDirsRoot {ext_root}"
    try: src_st = os.lstat(link_path)
    except FileNotFoundError: return False, f"worktree path {link_path} no longer exists"
    if stat.S_ISLNK(src_st.st_mode) or not stat.S_ISDIR(src_st.st_mode):
        return False, f"worktree path {link_path} is no longer a real directory"
    chains = [os.path.relpath(target_path, ext_root).split(os.sep)]
    if rec is not None and isinstance(rec.get("id"), str):
        rkey = cfg.get("repoKey") or (path_id(real(cfg["repoRoot"])) if cfg.get("repoRoot") else None)
        if isinstance(rkey, str) and rkey: chains.insert(0, [rkey, rec["id"], *check.rel_path.split("/")])
    for parts in chains:
        if err := _check_apfs_chain(ext_root, parts): return False, err
    if os.path.lexists(target_path):
        dst_st = os.lstat(target_path)
        if stat.S_ISLNK(dst_st.st_mode) or not stat.S_ISDIR(dst_st.st_mode) or not directory_is_empty(target_path):
            return False, f"APFS target {target_path} already exists and is non-empty or non-directory; refusing to delete {link_path}"
    parent = os.path.dirname(target_path)
    os.makedirs(parent, exist_ok=True)
    for parts in chains:
        if err := _check_apfs_chain(ext_root, parts, require_exist_until=max(0, len(parts) - 1)): return False, err
    tmp_dir = tempfile.mkdtemp(prefix=".t3-lfs-migrate-", dir=parent)
    try:
        src_names = sorted(os.listdir(link_path))
        shutil.copytree(link_path, tmp_dir, symlinks=True, dirs_exist_ok=True)
        _fsync_tree(tmp_dir)
        os.replace(tmp_dir, target_path)
        _fsync_dir(parent)
        if not os.path.isdir(target_path) or os.path.islink(target_path) or sorted(os.listdir(target_path)) != src_names:
            raise AppError(f"APFS target verification failed at {target_path}")
    except BaseException as exc:
        if os.path.lexists(tmp_dir): rmtree_readonly_quiet(tmp_dir)
        return False, f"migration to APFS failed before removing worktree dir (worktree dir preserved): {exc}"
    backup_path = os.path.join(os.path.dirname(link_path), f".t3-lfs-src-backup-{nonce(4)}")
    try: os.rename(link_path, backup_path)
    except BaseException as exc: return False, f"APFS copy succeeded at {target_path} but staging {link_path} failed (source preserved): {exc}"
    try: os.symlink(target_path, link_path)
    except BaseException as exc:
        try: os.rename(backup_path, link_path)
        except BaseException as rexc: return False, f"APFS copy succeeded at {target_path}, symlink failed ({exc}), and restoring {link_path} from {backup_path} failed: {rexc}"
        return False, f"APFS copy succeeded at {target_path} but replacing {link_path} with symlink failed (source dir restored): {exc}"
    try:
        rmtree_readonly(backup_path)
    except Exception as exc:
        log("warn", f"doctor migration symlink active at {link_path} -> {target_path}, but cleaning staging backup {backup_path} failed: {exc}")
        return True, f"migrated {link_path} -> {target_path} (warning: leftover staging backup {backup_path} could not be removed: {exc})"
    return True, f"migrated {link_path} -> {target_path}"

def _check_linux_fuse_device(fuse_path: str = "/dev/fuse") -> dict[str, Any] | None:
    """Verify Linux /dev/fuse exists as a char device and is readable+writable by the current user."""
    try:
        st = os.stat(fuse_path)
    except FileNotFoundError:
        return {"scope": "global", "code": "fuse_device_missing", "path": fuse_path, "message": f"{fuse_path} does not exist; Linux FUSE mounts require FUSE kernel support"}
    except OSError as exc:
        return {"scope": "global", "code": "fuse_device_inaccessible", "path": fuse_path, "message": f"cannot stat {fuse_path}: {exc}"}
    if not stat.S_ISCHR(st.st_mode):
        mode_str = f"{stat.S_IMODE(st.st_mode):04o}"
        return {"scope": "global", "code": "fuse_device_invalid", "path": fuse_path, "mode": mode_str, "message": f"{fuse_path} is not a character device (mode {mode_str})"}
    if not os.access(fuse_path, os.R_OK | os.W_OK):
        mode_str = f"{stat.S_IMODE(st.st_mode):04o}"
        return {
            "scope": "global",
            "code": "fuse_device_inaccessible",
            "path": fuse_path,
            "mode": mode_str,
            "uid": st.st_uid,
            "gid": st.st_gid,
            "fixCommand": f"sudo chmod 0666 {fuse_path}",
            "message": f"{fuse_path} is not readable/writable by uid {os.geteuid()} (mode {mode_str}, owner {st.st_uid}:{st.st_gid}); host FUSE mounts will fail with Permission denied (fix: `sudo chmod 0666 {fuse_path}` or `sudo udevadm trigger --name-match=fuse`)",
        }
    return None


def doctor_report(*, fix: bool = False, paths: Paths | None = None, lfs_factory: Callable[[dict[str, Any]], Any] = LayerFS, mounts_provider: MountsProvider | None = None, fuse_device_path: str | None = None) -> dict[str, Any]:
    """Audit (and optionally repair) all configured repositories and worktree receipts."""
    rpaths = paths or Paths()
    init_logging(rpaths)
    if fix: require_no_maintenance(rpaths, "doctor --fix")
    issues, fixes, warnings = [], [], []
    if is_linux() or fuse_device_path is not None:
        if fuse_issue := _check_linux_fuse_device(fuse_device_path or "/dev/fuse"):
            issues.append(fuse_issue)
    if not fix and maintenance_active(rpaths):
        warnings.append({"scope": "global", "code": "maintenance_active", "message": f"maintenance active (plan {(read_maintenance(rpaths) or {}).get('planId')})"})
    configs, config_by_repo, lfs_by_repo = _load_repo_maps(rpaths, lfs_factory)
    mounts = _mounts(mounts_provider)

    for cfg in configs:
        repo_root, lfs = cfg["repoRoot"], lfs_by_repo[real(cfg["repoRoot"])]
        try:
            host_machine, actual = _host_machine_info(lfs, store=_store_of(cfg))
            desired = cfg["workspaceCapacity"]
            if host_machine and actual is not None and actual < desired:
                if fix:
                    try: lfs.machine_update_workspaces(host_machine, desired)
                    except Refusal as exc:
                        if exc.code != "InUse": raise
                        msg = f"deferred updating {host_machine} workspaces ({actual} -> {desired}): host sandbox in use ({exc}); rerun `t3-lfs-worktree doctor --fix` after all mounts are idle/unmounted or restarted"
                        warnings.append({"scope": "repo", "repoRoot": repo_root, "code": "workspace_capacity_deferred", "machine": host_machine, "from": actual, "to": desired, "message": msg}); log("warn", msg)
                    else:
                        fixes.append({"scope": "repo", "repoRoot": repo_root, "code": "workspace_capacity_updated", "machine": host_machine, "from": actual, "to": desired})
                        warnings.append({"scope": "repo", "repoRoot": repo_root, "code": "daemon_restart_required", "message": f"updated {host_machine} workspaces to {desired}; restart LayerFS daemon to take effect"})
                else:
                    issues.append({"scope": "repo", "repoRoot": repo_root, "code": "workspace_capacity_low", "machine": host_machine, "actual": actual, "expected": desired, "message": f"host workspaces {actual} < configured {desired}"})
        except Exception as exc:
            issues.append({"scope": "repo", "repoRoot": repo_root, "code": "machine_check_failed", "message": str(exc)})
        ok_excl, excl_reason = _managed_excludes_status(repo_root, list(cfg["externalDirs"]))
        if not ok_excl:
            if fix:
                try: sync_managed_excludes(repo_root, list(cfg["externalDirs"])); fixes.append({"scope": "repo", "repoRoot": repo_root, "code": "managed_excludes_synced"})
                except Exception as exc: issues.append({"scope": "repo", "repoRoot": repo_root, "code": "managed_excludes_fix_failed", "message": str(exc)})
            else:
                issues.append({"scope": "repo", "repoRoot": repo_root, "code": "managed_excludes_out_of_sync", "message": excl_reason or "managed excludes out of sync"})
        if fix:
            with file_lock(rpaths.locks / f"project-{project_key(cfg)}.lock", timeout=60.0):
                require_no_maintenance(rpaths, "doctor --fix")
                for admin in cleanup_stale_layout_admins(cfg, repo_root, rpaths):
                    fixes.append({"scope": "repo", "repoRoot": repo_root, "code": "stale_admin_cleaned", "admin": admin})

    for rfile, rec, read_err in _load_all_receipts(rpaths):
        if rec is None:
            issues.append({"scope": "receipt", "root": str(rfile), "code": "corrupt_receipt", "message": read_err or "unreadable receipt"}); continue
        root, repo_raw = (norm_abs(rec["root"]) if isinstance(rec.get("root"), str) and rec["root"] else str(rfile)), rec.get("repoRoot")
        cfg = config_by_repo.get(real(repo_raw)) if isinstance(repo_raw, str) and repo_raw else None
        if cfg is None:
            issues.append({"scope": "receipt", "root": root, "code": "orphan_receipt", "message": f"no config for repoRoot {repo_raw!r}"}); continue
        lfs, phase = lfs_by_repo[real(cfg["repoRoot"])], rec.get("phase")
        if phase != "mounted":
            issues.append({"scope": "receipt", "root": root, "code": "abnormal_phase", "phase": phase, "message": f"receipt phase is {phase!r}"})
        else:
            healthy = receipt_is_healthy(cfg, lfs, rec, mounts=mounts)
            if not healthy:
                if fix:
                    try:
                        with file_lock(rpaths.locks / f"project-{project_key(cfg)}.lock", timeout=60.0), file_lock(rpaths.locks / f"worktree-{rec['id']}.lock", timeout=30.0):
                            require_no_maintenance(rpaths, "doctor --fix")
                            fresh = load_receipt(cfg, root)
                            if fresh is not None and fresh.get("phase") == "mounted":
                                res = remount_lost_workspace(cfg, lfs, fresh, reason="doctor", mounts_provider=mounts_provider)
                                fixes.append({"scope": "receipt", "root": root, "code": "remounted_lost_workspace", "workspace": res.get("workspace")})
                                rec, mounts, healthy = (load_receipt(cfg, root) or rec), _mounts(mounts_provider), True
                    except Exception as exc:
                        issues.append({"scope": "receipt", "root": root, "code": "remount_failed", "message": str(exc)})
                else:
                    issues.append({"scope": "receipt", "root": root, "code": "mount_unhealthy", "message": f"mounted receipt at {root} failed health check"})
            if healthy:
                try: checks = inspect_external_links(cfg, rec)
                except (AppError, OSError) as exc:
                    issues.append({"scope": "receipt", "root": root, "code": "external_link_inspect_failed", "message": str(exc)}); checks = []
                if need_ensure := [c for c in checks if c.status in ("missing", "wrong_target")]:
                    if fix:
                        with file_lock(rpaths.locks / f"worktree-{rec['id']}.lock", timeout=30.0):
                            require_no_maintenance(rpaths, "doctor --fix")
                            try:
                                for rep in ensure_external_links(cfg, rec):
                                    if rep.status in ("created", "relinked"):
                                        fixes.append({"scope": "receipt", "root": root, "code": "external_link_repaired", "relPath": rep.rel_path, "status": rep.status})
                            except (AppError, OSError) as exc:
                                issues.append({"scope": "receipt", "root": root, "code": "external_link_fix_failed", "message": str(exc)})
                    else:
                        for c in need_ensure:
                            issues.append({"scope": "receipt", "root": root, "code": f"external_link_{c.status}", "relPath": c.rel_path, "message": c.detail or c.status})
                for c in checks:
                    if c.status == "real_dir_conflict":
                        if not fix:
                            warnings.append({"scope": "receipt", "root": root, "code": "real_dir_conflict", "relPath": c.rel_path, "linkPath": c.link_path, "targetPath": c.target_path, "fixCommand": "t3-lfs-worktree doctor --fix", "message": f"real directory at {c.link_path}; when idle run `t3-lfs-worktree doctor --fix`"})
                        else:
                            with file_lock(rpaths.locks / f"worktree-{rec['id']}.lock", timeout=30.0):
                                require_no_maintenance(rpaths, "doctor --fix")
                                ok_mig, msg = _migrate_real_dir_conflict(cfg, c, rec=rec)
                            (fixes if ok_mig else issues).append({"scope": "receipt", "root": root, "code": "real_dir_conflict_migrated" if ok_mig else "real_dir_conflict_refused", "relPath": c.rel_path, "linkPath": c.link_path, "targetPath": c.target_path, "message": msg})
                            if ok_mig and "leftover staging backup" in msg: warnings.append({"scope": "receipt", "root": root, "code": "migration_backup_leftover", "relPath": c.rel_path, "message": msg})
                    elif c.status == "file_conflict":
                        issues.append({"scope": "receipt", "root": root, "code": "external_link_file_conflict", "relPath": c.rel_path, "message": c.detail or "file conflict"})
        if _recovery_has_conflict(last_rec := rec.get("lastRecovery")):
            issues.append({"scope": "receipt", "root": root, "code": "head_recovery_conflict", "message": str(last_rec.get("message") or last_rec.get("conflictReason") or "HEAD recovery conflict")})
        if rec.get("orphanBranches"): warnings.append({"scope": "receipt", "root": root, "code": "orphan_branches", "branches": list(rec["orphanBranches"])})
        if rec.get("lastError"): warnings.append({"scope": "receipt", "root": root, "code": "receipt_last_error", "message": str(rec["lastError"])})
    return {"ok": len(issues) == 0, "fix": bool(fix), "issues": issues, "fixes": fixes, "warnings": warnings}

def _project_lock_active(paths: Paths) -> bool:
    for lock_path in paths.locks.glob("project-*.lock"):
        try: fd = os.open(str(lock_path), os.O_RDWR)
        except OSError: continue
        try:
            try: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError: return True
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally: os.close(fd)
    return False

def _tmp_entry_is_recent(path: str, min_age: float, now: float) -> bool:
    if min_age <= 0: return False
    try: st = os.lstat(path)
    except OSError: return True
    if now - st.st_mtime < min_age: return True
    if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
        for cur, _dirs, files in os.walk(path, followlinks=False):
            try:
                if now - os.lstat(cur).st_mtime < min_age: return True
            except OSError: return True
            for fname in files:
                try:
                    if now - os.lstat(os.path.join(cur, fname)).st_mtime < min_age: return True
                except OSError: return True
    return False

def gc_state(*, compact: bool = False, paths: Paths | None = None, lfs_factory: Callable[[dict[str, Any]], Any] = LayerFS, mounts_provider: MountsProvider | None = None, tmp_min_age_seconds: float = DEFAULT_TMP_MIN_AGE_SECONDS) -> dict[str, Any]:
    """Safely garbage-collect provably owned dead receipts, tmp dirs, orphan APFS dirs, and stale admins."""
    rpaths = paths or Paths()
    init_logging(rpaths)
    require_no_maintenance(rpaths, "gc")
    configs, config_by_repo, lfs_by_repo = _load_repo_maps(rpaths, lfs_factory)
    removed_receipts, removed_tmp, removed_ext, cleaned_admins, compacted_stores, skipped = [], [], [], [], [], []

    for rfile, rec, _err in _load_all_receipts(rpaths):
        if rec is None or rec.get("phase") not in ("create_failed", "removing_root"): continue
        root = norm_abs(rec["root"]) if isinstance(rec.get("root"), str) and rec["root"] else None
        rid, cfg = rec.get("id"), (config_by_repo.get(real(rec["repoRoot"])) if isinstance(rec.get("repoRoot"), str) and rec["repoRoot"] else None)
        if not root or not isinstance(rid, str) or not _RECEIPT_ID_RE.fullmatch(rid) or cfg is None:
            skipped.append({"path": str(rfile), "reason": "unmatched or invalid dead receipt"}); continue
        lfs = lfs_by_repo[real(cfg["repoRoot"])]
        with file_lock(rpaths.locks / f"project-{project_key(cfg)}.lock", timeout=60.0), file_lock(rpaths.locks / f"worktree-{rid}.lock", timeout=30.0):
            require_no_maintenance(rpaths, "gc")
            fresh = load_receipt(cfg, root)
            if fresh is None or fresh.get("phase") not in ("create_failed", "removing_root"): continue
            if root in _mounts(mounts_provider): skipped.append({"path": root, "reason": "active OS mount present"}); continue
            if lfs.branch_get(fresh["lfsProject"], fresh["lfsBranch"]) is not None: skipped.append({"path": root, "reason": f"LayerFS branch {fresh['lfsBranch']} still exists"}); continue
            orphan_live = None
            for entry in fresh.get("orphanBranches") or []:
                bname = entry.get("branch") if isinstance(entry, dict) else (entry if isinstance(entry, str) else None)
                if not bname: orphan_live = f"invalid orphanBranch entry {entry!r}"; break
                try:
                    if lfs.branch_get(fresh["lfsProject"], bname) is not None: orphan_live = f"orphan LayerFS branch {bname} still exists"; break
                except Exception as exc: orphan_live = f"orphan LayerFS branch {bname} query failed: {exc}"; break
            if orphan_live: skipped.append({"path": root, "reason": orphan_live}); continue
            inv, ws = get_inventory(lfs), fresh.get("workspace")
            if ws and (inv.row_for(ws) or inv.instance_for(ws)): skipped.append({"path": root, "reason": f"workspace {ws} still present"}); continue
            if os.path.lexists(root):
                st = os.lstat(root)
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or not directory_is_empty(root):
                    skipped.append({"path": root, "reason": "mountpoint path is non-empty or not a real directory"}); continue
                if fresh.get("directory") and dir_identity(root) != fresh["directory"]:
                    skipped.append({"path": root, "reason": "mountpoint directory identity changed"}); continue
                safe_rmdir(root, fresh.get("directory"))
            cleanup_external_dirs(cfg, fresh); forget_receipt(cfg, fresh); removed_receipts.append(root)

    all_receipt_rows = _load_all_receipts(rpaths)
    live_receipts = [rec for _f, rec, _e in all_receipt_rows if isinstance(rec, dict)]
    live_ids_all = {rfile.stem for rfile, _r, _e in all_receipt_rows} | {r["id"] for r in live_receipts if isinstance(r.get("id"), str)}
    referenced_tmp = {norm_abs(r["branchSync"]["mountPath"]) for r in live_receipts if isinstance(r.get("branchSync"), dict) and isinstance(r["branchSync"].get("mountPath"), str)}
    journal_corrupt = False
    for jf in sorted(rpaths.journals.glob("sync-*.json")):
        try:
            j = read_json(jf)
            if isinstance(j, dict) and isinstance(j.get("tempPath"), str): referenced_tmp.add(norm_abs(j["tempPath"]))
            elif j is not None: journal_corrupt = True
        except Exception: journal_corrupt = True
    tmp_root, cur_mounts, lock_active, now = str(rpaths.tmp), _mounts(mounts_provider), _project_lock_active(rpaths), time.time()
    for entry in sorted(rpaths.tmp.iterdir()):
        if not entry.name.startswith(_OWNED_TMP_PREFIXES): continue
        epath = norm_abs(str(entry))
        if not path_is_within(tmp_root, epath) or epath == tmp_root or epath in referenced_tmp: continue
        if any(mp == epath or mp.startswith(epath.rstrip("/") + "/") for mp in cur_mounts):
            skipped.append({"path": epath, "reason": "contains active mountpoint"}); continue
        if entry.name.startswith(_JOURNALED_TMP_PREFIXES):
            if lock_active or journal_corrupt:
                skipped.append({"path": epath, "reason": "active project lock or unreadable sync journal"}); continue
        elif _tmp_entry_is_recent(epath, tmp_min_age_seconds, now):
            skipped.append({"path": epath, "reason": f"staging tmp dir newer than {tmp_min_age_seconds}s"}); continue
        entry.unlink(missing_ok=True) if (entry.is_symlink() or not entry.is_dir()) else rmtree_readonly(epath)
        removed_tmp.append(epath)

    ext_roots_seen: set[tuple[str, str]] = set()
    for cfg in configs:
        ext_root, rkey = normalize_external_dirs_root(cfg.get("externalDirsRoot")), (cfg.get("repoKey") or path_id(real(cfg["repoRoot"])))
        if (ext_root, rkey) in ext_roots_seen: continue
        ext_roots_seen.add((ext_root, rkey))
        repo_ext_dir = norm_abs(os.path.join(ext_root, rkey))
        if not os.path.isdir(repo_ext_dir) or os.path.islink(ext_root) or os.path.islink(repo_ext_dir) or not path_is_within(ext_root, repo_ext_dir) or repo_ext_dir == ext_root: continue
        for child in sorted(Path(repo_ext_dir).iterdir()):
            if not _RECEIPT_ID_RE.fullmatch(child.name) or child.name in live_ids_all: continue
            cpath = norm_abs(str(child))
            if child.is_symlink() or not child.is_dir() or not path_is_within(repo_ext_dir, cpath) or not path_is_within(real(ext_root), real(cpath)): continue
            rmtree_readonly(cpath); removed_ext.append(cpath)
        with contextlib.suppress(OSError):
            if os.path.isdir(repo_ext_dir) and directory_is_empty(repo_ext_dir): os.rmdir(repo_ext_dir)

    for cfg in configs:
        with file_lock(rpaths.locks / f"project-{project_key(cfg)}.lock", timeout=60.0):
            require_no_maintenance(rpaths, "gc")
            cleaned_admins.extend(cleanup_stale_layout_admins(cfg, cfg["repoRoot"], rpaths))

    if compact:
        seen_stores: set[tuple[str, str]] = set()
        for cfg in configs:
            lfs, store = lfs_by_repo[real(cfg["repoRoot"])], _store_of(cfg)
            key = (layerfs_home(lfs), store)
            if key in seen_stores: continue
            seen_stores.add(key); require_no_maintenance(rpaths, "gc --compact")
            lfs.store_compact(store); compacted_stores.append(store)

    return {"status": "ok", "removedTmp": removed_tmp, "removedReceipts": removed_receipts, "removedExternalDirs": removed_ext, "cleanedAdmins": cleaned_admins, "compactedStores": compacted_stores, "skipped": skipped}

def _call_pre_upgrade_snapshot(cfg: dict[str, Any], lfs: Any, root: str, mounts_provider: MountsProvider | None) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"message_prefix": "T3 pre-upgrade snapshot", "mounts_provider": mounts_provider}
    if "allow_maintenance" in inspect.signature(snapshot_layout).parameters: kwargs["allow_maintenance"] = True
    return snapshot_layout(cfg, lfs, root, **kwargs)

def _remount_receipt_atomic(cfg: dict[str, Any], lfs: Any, receipt: dict[str, Any], mounts_provider: MountsProvider | None, *, on_mounted: Callable[[str], None] | None = None) -> dict[str, Any]:
    validate_receipt(receipt, cfg, layerfs_home(lfs))
    root, project, branch = norm_abs(receipt["root"]), receipt["lfsProject"], receipt["lfsBranch"]
    if not os.path.isdir(root) or os.path.islink(root) or not directory_is_empty(root):
        raise AppError(f"mountpoint {root} is not an empty real directory for upgrade remount")
    br = lfs.branch_get(project, branch)
    if br is None or (receipt.get("lfsBranchId") and br.get("id") and br.get("id") != receipt["lfsBranchId"]):
        raise AppError(f"LayerFS branch {project}/{branch} missing or id mismatch during remount")
    ws_name = f"wt-{receipt['id']}-{nonce(3)}"
    out = lfs.workspace_mount(project, branch, root, ws_name, writeback=writeback_enabled(cfg))
    ws, ws_id = out.get("workspace"), out.get("id")
    mounted_ws = ws if isinstance(ws, str) and ws else f"host:{ws_name}"
    if on_mounted is not None: on_mounted(mounted_ws)
    try:
        if ws != f"host:{ws_name}" or nfc_path(str(out.get("path") or "")) != root or out.get("branch") != branch or not isinstance(ws_id, str) or not ws_id:
            raise AppError(f"unexpected remount response during upgrade: {out}")
        row, mount, last_err = None, None, None
        for attempt in range(10):
            try:
                row, _ = validate_workspace_identity(get_inventory(lfs), workspace=ws, workspace_id=ws_id, path=root, branch=branch, project=project, require_live=True)
                mount = _mounts(mounts_provider).get(root)
                if mount is None or not mount_is_layerfs(mount):
                    raise AppError(f"missing or non-LayerFS OS mount at {root} after remount")
                break
            except (AppError, OSError) as exc:
                last_err = exc; time.sleep(0.02 * (attempt + 1))
        else:
            raise AppError(f"could not verify remounted workspace {ws} at {root}: {last_err}") from last_err
        receipt.update({"phase": "mounted", "workspaceName": ws_name, "workspace": ws, "workspaceId": ws_id, "mountSource": mount, "listedAt": row.get("mounted_at") if row else None, "mountedAt": utc_now(), "lastError": None})
        save_receipt(cfg, receipt); ensure_external_links(cfg, receipt); refresh_worktree_index(root); save_receipt(cfg, receipt)
        return {"root": root, "workspace": ws, "lfsBranch": branch}
    except BaseException:
        with contextlib.suppress(Exception): lfs.workspace_unmount(mounted_ws, discard=False)
        raise

def _wait_stores_stopped(entries: list[tuple[str, Any]], *, allow_no_sandbox: bool, stop_timeout: float) -> list[str]:
    deadline, pending = time.monotonic() + max(0.0, float(stop_timeout)), list(entries)
    while pending:
        still, details = [], []
        for store, lfs in pending:
            stopped, detail = live_daemon_stopped(lfs, store)
            if not stopped and allow_no_sandbox and lfs.sandbox_get() is None: stopped = True
            if not stopped: still.append((store, lfs)); details.append(f"{store}: {detail}")
        if not still: return []
        if time.monotonic() >= deadline: return details
        pending = still; time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
    return []

def _restore_store_backups(backups: list[tuple[str, str]]) -> None:
    for src_store, backup_dir in backups:
        parent = os.path.dirname(src_store); os.makedirs(parent, exist_ok=True)
        tmp_restore, aside = tempfile.mkdtemp(prefix=".t3-lfs-restore-", dir=parent), f"{src_store}.failed-{nonce(4)}"
        try:
            shutil.copytree(backup_dir, tmp_restore, symlinks=True, dirs_exist_ok=True)
            if os.path.lexists(src_store): os.replace(src_store, aside)
            os.replace(tmp_restore, src_store)
            if os.path.lexists(aside): rmtree_readonly_quiet(aside)
        except BaseException:
            if os.path.lexists(tmp_restore): rmtree_readonly_quiet(tmp_restore)
            if not os.path.lexists(src_store) and os.path.lexists(aside):
                with contextlib.suppress(OSError): os.replace(aside, src_store)
            raise


def upgrade_runtime(target_runtime: str, *, paths: Paths | None = None, lfs_factory: Callable[[dict[str, Any]], Any] = LayerFS, mounts_provider: MountsProvider | None = None, stop_timeout: float = DEFAULT_UPGRADE_STOP_TIMEOUT) -> dict[str, Any]:
    """Atomically upgrade LayerFS runtime: snapshot -> unmount -> idle -> backup -> upgrade -> remount."""
    rpaths = paths or Paths(); init_logging(rpaths); require_no_maintenance(rpaths, "upgrade")
    if not isinstance(target_runtime, str) or not target_runtime.strip(): raise AppError("target_runtime must be a non-empty directory path")
    runtime_dir = real(target_runtime)
    if not os.path.isdir(runtime_dir): raise AppError(f"target runtime directory does not exist: {target_runtime}")
    raw_bin, new_bin = os.path.join(runtime_dir, "bin", "layerfs"), real(os.path.join(runtime_dir, "bin", "layerfs"))
    if not os.path.isfile(new_bin) or not os.access(new_bin, os.X_OK): raise AppError(f"target runtime binary is missing or not executable: {raw_bin}")

    configs, config_by_repo, old_lfs_map = _load_repo_maps(rpaths, lfs_factory)
    orig_configs = [(cfg, dict(cfg)) for cfg in configs]
    mounted_items = [(config_by_repo[real(rec["repoRoot"])], rec) for _f, rec, _e in _load_all_receipts(rpaths) if isinstance(rec, dict) and rec.get("phase") == "mounted" and real(rec.get("repoRoot") or "") in config_by_repo]
    plan_id = f"upgrade-{int(time.time())}-{nonce(4)}"
    plan_file, backup_root = rpaths.upgrades / f"{plan_id}.json", rpaths.root / "upgrade-backups" / plan_id
    def _set_phase(phase: str, status: str = "running") -> None:
        write_maintenance(rpaths, {"id": plan_id, "planFile": str(plan_file), "phase": phase, "status": status, "operation": "upgrade"})

    _set_phase("snapshotting")
    unmounted_items, backups, backup_store_entries, configs_switched, stores_touched = [], [], [], False, False
    new_lfs_map: dict[str, Any] = {}
    attempted_new: list[tuple[dict[str, Any], Any, dict[str, Any], list[str]]] = []

    def _rollback(reason: str, *, restore_stores: bool, restore_configs: bool) -> None:
        rb_errors, mounts_verified_clean = [], True
        for _cfg_r, new_lfs_r, rec_r, ws_box in reversed(attempted_new):
            root_r = norm_abs(rec_r["root"])
            try:
                inv = get_inventory(new_lfs_r)
                to_unmount: list[str] = []
                for w in ws_box:
                    if (inv.row_for(w) or inv.instance_for(w)) and w not in to_unmount: to_unmount.append(w)
                for item in inv.rows_for(path=root_r) + inv.instances_for(path=root_r):
                    if isinstance(wn := item.get("workspace"), str) and wn not in to_unmount: to_unmount.append(wn)
                for wn in to_unmount:
                    try: new_lfs_r.workspace_unmount(wn, discard=False)
                    except Exception as exc: rb_errors.append(f"unmount new {wn}: {exc}"); mounts_verified_clean = False
                inv2, m2 = get_inventory(new_lfs_r), _mounts(mounts_provider)
                still_inv = [w for w in ws_box if inv2.row_for(w) or inv2.instance_for(w)] or [i.get("workspace") for i in inv2.rows_for(path=root_r) + inv2.instances_for(path=root_r)]
                if still_inv or root_r in m2:
                    rb_errors.append(f"new mount at {root_r} still present after rollback unmount (inv={still_inv}, mounted={root_r in m2})"); mounts_verified_clean = False
            except Exception as exc:
                rb_errors.append(f"verify unmount new {root_r}: {exc}"); mounts_verified_clean = False
        stores_ok = True
        if restore_stores and backups:
            if not mounts_verified_clean:
                stores_ok = False; rb_errors.append("refusing to restore store backups: new mounts not verified unmounted")
            else:
                check_entries = [(st, new_lfs_map.get(real(c["repoRoot"])) or old_l) for st, c, old_l in backup_store_entries]
                if still := _wait_stores_stopped(check_entries, allow_no_sandbox=(not unmounted_items and not attempted_new), stop_timeout=stop_timeout):
                    stores_ok = False; rb_errors.append(f"refusing to restore store backups while daemon still running: {'; '.join(still)}")
                else:
                    try: _restore_store_backups(backups)
                    except Exception as exc: stores_ok = False; rb_errors.append(f"restore stores: {exc}")
        if restore_configs and stores_ok:
            for cfg_obj, snap in orig_configs:
                try: cfg_obj.clear(); cfg_obj.update(snap); save_config(cfg_obj, paths=rpaths)
                except Exception as exc: rb_errors.append(f"restore config {snap.get('repoRoot')}: {exc}")
        if stores_ok:
            for cfg_u, rec_u in unmounted_items:
                try: _remount_receipt_atomic(cfg_u, old_lfs_map[real(cfg_u["repoRoot"])], rec_u, mounts_provider)
                except Exception as exc: rb_errors.append(f"remount {rec_u['root']}: {exc}")
        if rb_errors:
            _set_phase("rollback_failed", "failed")
            raise AppError(f"upgrade failed ({reason}) and rollback failed (maintenance preserved, backups at {backup_root}): {'; '.join(rb_errors)}")
        clear_maintenance(rpaths, plan_id)
        raise AppError(f"upgrade failed and rolled back cleanly (backups at {backup_root}): {reason}")

    snapshotted = []
    try:
        for cfg, rec in mounted_items:
            _call_pre_upgrade_snapshot(cfg, old_lfs_map[real(cfg["repoRoot"])], rec["root"], mounts_provider)
            snapshotted.append((cfg, load_receipt(cfg, rec["root"]) or rec))
    except BaseException as exc:
        clear_maintenance(rpaths, plan_id); raise AppError(f"pre-upgrade snapshot failed (no mounts unmounted): {exc}") from exc

    _set_phase("unmounting")
    try:
        for cfg, rec in snapshotted:
            old_lfs = old_lfs_map[real(cfg["repoRoot"])]
            if ws := rec.get("workspace"): old_lfs.workspace_drain(ws); old_lfs.workspace_unmount(ws, discard=False)
            unmounted_items.append((cfg, rec))
    except BaseException as exc: _rollback(f"unmount failed: {exc}", restore_stores=False, restore_configs=False)

    _set_phase("waiting_daemon_stop")
    involved_stores, seen_keys = [], set()
    try:
        for cfg in configs:
            old_lfs = old_lfs_map[real(cfg["repoRoot"])]
            if (key := (layerfs_home(old_lfs), _store_of(cfg))) not in seen_keys:
                seen_keys.add(key); involved_stores.append((*key, cfg, old_lfs))
        if details := _wait_stores_stopped([(st, ol) for _h, st, _c, ol in involved_stores], allow_no_sandbox=not unmounted_items, stop_timeout=stop_timeout):
            raise AppError(f"timed out waiting for daemon stop: {'; '.join(details)}")
    except BaseException as exc: _rollback(str(exc), restore_stores=False, restore_configs=False)

    _set_phase("backing_up_stores")
    try:
        backup_root.mkdir(parents=True, exist_ok=True); used_names: set[str] = set()
        for home, store, cfg, old_lfs in involved_stores:
            src_store = _resolve_store_dir(home, store)
            bname = store if store not in used_names else f"{store}-{path_id(home)}"
            used_names.add(bname); dst_store = backup_root / bname
            shutil.copytree(src_store, dst_store, symlinks=True); backups.append((src_store, str(dst_store))); backup_store_entries.append((store, cfg, old_lfs))
    except BaseException as exc: _rollback(f"store backup failed: {exc}", restore_stores=False, restore_configs=False)

    _set_phase("upgrading_stores")
    upgraded_stores = []
    try:
        linux_bundle = os.path.join(runtime_dir, "bundle", f"linux-{_bundle_arch()}")
        for cfg in configs:
            configs_switched = True
            cfg["layerfsRuntime"], cfg["layerfsBin"] = runtime_dir, new_bin
            if not is_macos(): cfg["layerfsBundle"] = linux_bundle if os.path.isdir(linux_bundle) else None
            save_config(cfg, paths=rpaths); new_lfs_map[real(cfg["repoRoot"])] = lfs_factory(cfg)
        for _home, store, cfg, _old_lfs in involved_stores:
            stores_touched = True
            new_lfs_map[real(cfg["repoRoot"])].store_upgrade(store); upgraded_stores.append(store)
    except BaseException as exc: _rollback(f"store upgrade failed: {exc}", restore_stores=stores_touched, restore_configs=configs_switched)

    _set_phase("remounting")
    remounted_out = []
    try:
        for cfg, rec in unmounted_items:
            new_lfs, ws_box = new_lfs_map[real(cfg["repoRoot"])], []
            attempted_new.append((cfg, new_lfs, rec, ws_box))
            remounted_out.append(_remount_receipt_atomic(cfg, new_lfs, rec, mounts_provider, on_mounted=ws_box.append))
    except BaseException as exc: _rollback(f"remount with new runtime failed: {exc}", restore_stores=True, restore_configs=True)

    old_bins = {real(snap["layerfsBin"]) for _c, snap in orig_configs if isinstance(snap.get("layerfsBin"), str) and snap["layerfsBin"]}
    ao_path = rpaths.root / AUTO_ONBOARD_CONFIG_FILE
    if ao_path.is_file() and not ao_path.is_symlink():
        try:
            ao_raw = read_json(ao_path)
            if isinstance(ao_raw, dict) and isinstance(ao_bin := ao_raw.get("layerfsBin"), str) and ao_bin and real(ao_bin) in old_bins:
                ao_raw["layerfsBin"] = new_bin
                write_text_atomic(ao_path, json.dumps(ao_raw, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        except (OSError, ValueError) as exc:
            log("warn", f"failed to update {ao_path} layerfsBin after upgrade: {exc}")

    clear_maintenance(rpaths, plan_id)
    return {"status": "upgraded", "planId": plan_id, "targetRuntime": runtime_dir, "layerfsBin": new_bin, "upgradedStores": upgraded_stores, "backupRoot": str(backup_root), "backups": [{"storeDir": s, "backupDir": b} for s, b in backups], "remounted": remounted_out}

def render_launchd_plist() -> str:
    """Return canonical macOS LaunchAgent plist XML matching examples/t3-layerfs-worktree.plist."""
    return plistlib.dumps({"AbandonProcessGroup": True, "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"}, "KeepAlive": {"SuccessfulExit": False}, "Label": LAUNCHD_LABEL, "ProgramArguments": ["/bin/sh", "-c", 'exec "$HOME/.local/bin/t3-lfs-worktree" watch --interval 1'], "RunAtLoad": True, "SoftResourceLimits": {"NumberOfFiles": 65536}, "ThrottleInterval": 2}, fmt=plistlib.FMT_XML, sort_keys=True).decode("utf-8")

def render_systemd_unit() -> str:
    """Return Linux systemd user service unit matching examples/t3-layerfs-worktree.service."""
    return "[Unit]\nDescription=T3 LayerFS worktree mount watcher\nAfter=default.target\n\n[Service]\nType=simple\nExecStart=%h/.local/bin/t3-lfs-worktree watch --interval 1\nRestart=on-failure\nRestartSec=2\n\n[Install]\nWantedBy=default.target\n"

def install_tool(*, copy: bool = False, script_path: str | None = None, home_dir: str | None = None, macos: bool | None = None, linux: bool | None = None) -> dict[str, Any]:
    """Install CLI launcher into <home_dir>/.local/bin and platform watch service file."""
    home = Path(norm_abs(home_dir)) if home_dir is not None else Path(os.path.expanduser("~"))
    use_macos, use_linux = ((False if linux is True else is_macos()) if macos is None else macos), ((False if macos is True else is_linux()) if linux is None else linux)
    pkg_src = Path(real(__file__)).resolve().parent
    src_script = Path(real(script_path)) if script_path is not None else (pkg_src.parent / "bin" / INSTALL_COMMAND_NAME)
    if script_path is not None and (src_script.parent.parent / "t3_lfs_worktree").is_dir(): pkg_src = src_script.parent.parent / "t3_lfs_worktree"
    bin_dir, bin_path, pkg_dir = home / ".local" / "bin", home / ".local" / "bin" / INSTALL_COMMAND_NAME, None
    bin_dir.mkdir(parents=True, exist_ok=True)
    if not copy:
        if not src_script.is_file(): raise AppError(f"source script does not exist: {src_script}")
        if stat.S_IMODE(src_script.stat().st_mode) & 0o111 == 0: os.chmod(src_script, stat.S_IMODE(src_script.stat().st_mode) | 0o755)
        tmp_link = bin_dir / f".{INSTALL_COMMAND_NAME}.link-{nonce(4)}"
        os.symlink(str(src_script), tmp_link)
        try: os.replace(tmp_link, bin_path)
        except BaseException: tmp_link.unlink(missing_ok=True); raise
    else:
        if not pkg_src.is_dir(): raise AppError(f"source package directory does not exist: {pkg_src}")
        pkg_root = home / ".local" / "share" / "t3-layerfs-worktree" / "pkg"; pkg_dir = pkg_root / "t3_lfs_worktree"; pkg_root.mkdir(parents=True, exist_ok=True)
        stage_dir, old_dir = Path(tempfile.mkdtemp(prefix=".pkg-", dir=str(pkg_root))), pkg_root / f".pkg-old-{nonce(4)}"
        try:
            staged_pkg = stage_dir / "t3_lfs_worktree"
            shutil.copytree(pkg_src, staged_pkg, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"))
            if pkg_dir.exists() or pkg_dir.is_symlink(): os.replace(pkg_dir, old_dir)
            os.replace(staged_pkg, pkg_dir)
        except BaseException:
            if not pkg_dir.exists() and old_dir.exists():
                with contextlib.suppress(OSError): os.replace(old_dir, pkg_dir)
            raise
        finally:
            rmtree_readonly_quiet(str(stage_dir))
            if old_dir.exists(): rmtree_readonly_quiet(str(old_dir))
        write_text_atomic(bin_path, f"#!/usr/bin/env python3\nfrom __future__ import annotations\nimport sys\nsys.path.insert(0, {str(pkg_root)!r})\nfrom t3_lfs_worktree.cli import main\nraise SystemExit(main())\n")
        os.chmod(bin_path, 0o755)
    service_file: str | None = None
    if use_macos:
        plist_path = home / "Library" / "LaunchAgents" / LAUNCH_AGENT_NAME; write_text_atomic(plist_path, render_launchd_plist()); service_file = str(plist_path)
    elif use_linux:
        unit_path = home / ".config" / "systemd" / "user" / SYSTEMD_UNIT_NAME; write_text_atomic(unit_path, render_systemd_unit()); service_file = str(unit_path)
    return {"status": "installed", "mode": "copy" if copy else "symlink", "binPath": str(bin_path), "source": str(pkg_src if copy else src_script), "pkgDir": str(pkg_dir) if pkg_dir else None, "serviceFile": service_file, "inPath": str(bin_dir) in os.environ.get("PATH", "").split(os.pathsep)}
